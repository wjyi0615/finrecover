"""Exercise the Phase 2 repository layout and real Restic file transport."""

import hashlib
import json
import os
import stat
import subprocess

import pytest

from finrecover.artifact import verified_archive
from finrecover.config import TEMPLATE, parse_config
from finrecover.process import OperationError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not any(
            os.environ.get(key) == "1"
            for key in ("FINRECOVER_ARTIFACT_TEST", "FINRECOVER_INTEGRATION")
        ),
        reason="requires opt-in disposable Restic repository",
    ),
]


def test_real_stream_and_corrupt_manifest(tmp_path, monkeypatch):
    work = tmp_path / "inputs"
    work.mkdir()
    monkeypatch.setenv("RESTIC_REPOSITORY", str(tmp_path / "repo"))
    monkeypatch.setenv("RESTIC_PASSWORD", "disposable-artifact-test")

    def restic(*args):
        return subprocess.check_output(["restic", "--no-cache", *args], cwd=work, timeout=60)

    restic("init")
    # Synthetic payload exercises the archive byte channel independently of SQL semantics.
    payload = b"PGDMP" + os.urandom(5 * 1024**2)
    (work / "database.dump").write_bytes(payload)
    service = "example-postgres"
    state = tmp_path / "state"
    config = parse_config(TEMPLATE)
    for corrupt in (False, True):
        run = ("b" if corrupt else "a") * 32
        manifest = dict(
            format_version=1,
            service=service,
            run_id=run,
            archive_bytes=len(payload),
            archive_sha256="0" * 64 if corrupt else hashlib.sha256(payload).hexdigest(),
            started_at="2026-01-01T00:00:00Z",
            dump_completed_at="2026-01-01T00:00:01Z",
            recovery_point=None,
        )
        (work / "manifest.json").write_text(json.dumps(manifest))
        tags = f"finrecover,service:{service},run:{run}"
        restic("backup", "--tag", tags, "--", "database.dump", "manifest.json")
        ident = json.loads(restic("--json", "snapshots", "--tag", tags))[0]["id"]
        if corrupt:
            with pytest.raises(OperationError, match="SHA-256"):
                with verified_archive(config, service, ident, state):
                    pytest.fail("corrupt file exposed")
        else:
            with verified_archive(config, service, ident, state) as stream:
                assert os.lseek(stream.fileno(), 0, os.SEEK_CUR) == 0
                assert stat.S_IMODE(os.fstat(stream.fileno()).st_mode) == 0o600
                assert (
                    hashlib.file_digest(stream, "sha256").hexdigest() == manifest["archive_sha256"]
                )
            assert stream.closed
        assert not list(state.iterdir())
