import hashlib
import json
import sys

import pytest

from finrecover.artifact import verified_archive
from finrecover.config import TEMPLATE, ConfigError, parse_config
from finrecover.process import OperationError, run_tool

IDENT = "a" * 64
RUN = "c" * 32
SERVICE = "example-postgres"


@pytest.mark.parametrize(
    "fault",
    [
        "short_id",
        "unknown_service",
        "wrong_id",
        "inventory_id",
        "ambiguous",
        "service",
        "duplicate_run",
        "manifest_run",
        "manifest_service",
        "manifest_version",
        "bool_size",
        "extra_field",
        "duplicate_key",
        "timestamp",
        "quota",
        "symlink",
        "extra_path",
        "repeated_path",
        "missing",
        "overrun",
        "truncated",
        "failed_exit",
        "magic",
    ],
)
def test_rejects_before_exposure(tmp_path, monkeypatch, fault):
    content = b"wrong" if fault == "magic" else b"PGDMP"
    manifest = dict(
        format_version=1,
        service="another" if fault == "manifest_service" else SERVICE,
        run_id="d" * 32 if fault == "manifest_run" else RUN,
        archive_bytes=True if fault == "bool_size" else len(content),
        archive_sha256=hashlib.sha256(content).hexdigest(),
        recovery_point=None,
        started_at="2026-01-01T00:00:00Z",
        dump_completed_at="2026-01-01T00:00:01Z",
    )
    if fault == "timestamp":
        manifest["started_at"] = "no timezone"
    if fault == "manifest_version":
        manifest["format_version"] = True
    if fault == "extra_field":
        manifest["extra"] = 0
    raw = json.dumps(manifest).encode()
    if fault == "duplicate_key":
        raw = b'{"format_version":1,' + raw[1:]
    entries = [
        dict(struct_type="node", type="file", path=name, size=size)
        for name, size in [("/manifest.json", len(raw)), ("/database.dump", len(content))]
    ]
    if fault == "symlink":
        entries[1]["type"] = "symlink"
    if fault == "extra_path":
        entries.append(dict(entries[0], path="/pgpass"))
    if fault == "repeated_path":
        entries.append(entries[0])
    if fault == "missing":
        entries.pop()
    tags = ["finrecover", "service:" + ("other" if fault == "service" else SERVICE), "run:" + RUN]
    if fault == "duplicate_run":
        tags.append("run:" + RUN)
    stages = []

    def tool(cmd, env, cwd, timeout, stage, **kwargs):
        stages.append(stage)
        if stage == "snapshot lookup":
            rows = [dict(id="b" * 64 if fault == "wrong_id" else IDENT, tags=tags)]
            return json.dumps(rows * 2 if fault == "ambiguous" else rows).encode()
        if stage == "snapshot inventory":
            return b"\n".join(
                json.dumps(x).encode()
                for x in [
                    dict(struct_type="snapshot", id="b" * 64 if fault == "inventory_id" else IDENT),
                    *entries,
                ]
            )
        if stage == "manifest download":
            return raw
        kwargs["stdout_chunk"](content[1:] if fault == "truncated" else content)
        if fault == "overrun":
            kwargs["stdout_chunk"](b"x")
        if fault == "failed_exit":
            raise OperationError("download failed")
        return b""

    monkeypatch.setattr("finrecover.artifact.run_tool", tool)
    monkeypatch.setenv("RESTIC_REPOSITORY", str(tmp_path / "repo"))
    monkeypatch.setenv("RESTIC_PASSWORD", "disposable-test-only")
    state = tmp_path / "state"
    with pytest.raises((ConfigError, OperationError)):
        with verified_archive(
            parse_config(TEMPLATE),
            "other" if fault == "unknown_service" else SERVICE,
            IDENT[:8] if fault == "short_id" else IDENT,
            state,
            max_bytes=3 if fault == "quota" else 100,
        ):
            pytest.fail("unverified bytes exposed")
    if fault not in {"overrun", "truncated", "failed_exit", "magic"}:
        assert "archive download" not in stages
    assert not state.exists() or not list(state.iterdir())


def test_streaming_keeps_stderr_limit(tmp_path):
    with pytest.raises(OperationError, match="output exceeded"):
        run_tool(
            [sys.executable, "-c", "import os; os.write(2,b'x'*(4*1024**2+1))"],
            {},
            tmp_path,
            10,
            "download",
            stdout_chunk=lambda chunk: None,
        )
