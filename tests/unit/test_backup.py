"""Operation contracts without a database; subprocess boundary uses real processes."""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

from finrecover.backup import (
    backup_service,
    list_snapshots,
    postgres_environment,
    restic_environment,
    service_lock,
)
from finrecover.config import TEMPLATE, ConfigError, parse_config
from finrecover.history import History, HistoryError, open_history
from finrecover.process import OperationError, run_tool


@pytest.fixture(autouse=True)
def no_real_database(monkeypatch):
    """These tests replace every external tool, including the fingerprint session."""
    monkeypatch.setattr("finrecover.backup.capture", lambda *args: nullcontext())


@pytest.fixture
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "postgresql://test:synthetic-secret@localhost/test")
    monkeypatch.setenv("RESTIC_REPOSITORY", str(tmp_path / "repo"))
    monkeypatch.setenv("RESTIC_PASSWORD", "synthetic-repository-secret")
    monkeypatch.setenv("UNRELATED_SECRET", "must-not-inherit")
    return parse_config(TEMPLATE)


def test_minimal_environments_and_private_password(settings, tmp_path):
    pg = postgres_environment(os.environ["DATABASE_URL"], tmp_path)
    restic = restic_environment(settings, tmp_path)
    assert "PGPASSWORD" not in pg
    assert "RESTIC_PASSWORD" not in pg
    assert "PGPASSFILE" not in restic
    for env in (pg, restic):
        assert "DATABASE_URL" not in env
        assert "UNRELATED_SECRET" not in env
    path = Path(pg["PGPASSFILE"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text() == "localhost:5432:test:test:synthetic-secret\n"


@pytest.mark.parametrize(
    "uri",
    [
        "dbname=bad password=synthetic-secret",
        "postgresql://test:secret@localhost/db?options=bad",
        "postgresql://test:secret@localhost/db?sslmode=invalid",
        "postgresql://test:secret@localhost/db?sslmode=require&sslmode=disable",
        "postgresql://test:secret@localhost/db%00",
        "postgresql://test:secret@localhost/db=x",
        "postgresql://test:secret@localhost:bad/db",
    ],
)
def test_invalid_connection_safe(uri, tmp_path):
    with pytest.raises(ConfigError) as exc:
        postgres_environment(uri, tmp_path)
    assert "secret" not in str(exc.value)
    assert uri not in str(exc.value)


def test_lock_rejects_overlap_and_releases(tmp_path):
    state = tmp_path / "state"
    with service_lock(state, "example"):
        with pytest.raises(OperationError, match="still running"):
            with service_lock(state, "example"):
                pytest.fail("overlapping lock acquired")
    with service_lock(state, "example"):
        pass


def test_lock_survives_parent_close_while_child_runs(tmp_path):
    state = tmp_path / "state"
    with service_lock(state, "example") as (_, fd):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"], pass_fds=(fd,)
        )
    try:
        with pytest.raises(OperationError, match="still running"):
            with service_lock(state, "example"):
                pytest.fail("orphan process lost lock")
    finally:
        child.kill()
        child.wait()
    with service_lock(state, "example"):
        pass


def test_reject_state_symlink_and_public_permissions(tmp_path):
    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(OperationError):
        with service_lock(link, "example"):
            pass
    target.chmod(0o755)
    with pytest.raises(OperationError):
        with service_lock(target, "example"):
            pass


@pytest.mark.parametrize(
    "script,reason",
    [
        ("import time; time.sleep(10)", "timed out"),
        ("import os,signal; os.kill(os.getpid(),signal.SIGTERM)", "signal"),
        ('import sys; print("synthetic-secret", file=sys.stderr); sys.exit(3)', "code 3"),
        ('import sys; sys.stdout.write("x"*100000)', "safety limit"),
        ('import sys; sys.stderr.write("x"*100000)', "safety limit"),
    ],
)
def test_process_failure_boundaries(tmp_path, script, reason):
    with pytest.raises(OperationError, match=reason) as exc:
        run_tool([sys.executable, "-c", script], {}, tmp_path, 0.2, "test", output_limit=1000)
    assert "synthetic-secret" not in str(exc.value)


def test_process_success_and_missing_tool(tmp_path):
    assert run_tool([sys.executable, "-c", 'print("ok")'], {}, tmp_path, 2, "test") == b"ok\n"
    with pytest.raises(OperationError, match="cannot start"):
        run_tool(["/nonexistent/finrecover-test"], {}, tmp_path, 1, "test")


@pytest.mark.parametrize("failure_stage", ["pg_dump", "restic backup", "invalid summary"])
def test_backup_failure_cleanup_order(settings, tmp_path, monkeypatch, failure_stage):
    calls = []

    def tool(command, env, cwd, timeout, stage, lock_fd):
        calls.append(stage)
        assert "synthetic-secret" not in " ".join(command)
        assert stat.S_IMODE(cwd.stat().st_mode) == 0o700
        if stage == failure_stage:
            raise OperationError("synthetic failure")
        if stage == "pg_dump":
            (cwd / "database.dump").write_bytes(b"PGDMPsynthetic")
            return b""
        return b'{"message_type":"summary","snapshot_id":"not-an-id"}'

    monkeypatch.setattr("finrecover.backup.run_tool", tool)
    state = tmp_path / "state"
    with pytest.raises(OperationError):
        backup_service(settings, settings.services[0], state, 1)
    assert calls == (["pg_dump"] if failure_stage == "pg_dump" else ["pg_dump", "restic backup"])
    assert not (state / "example-postgres/work").exists()


@pytest.mark.parametrize("id_length", [8, 64])
def test_backup_success_curated_result(settings, tmp_path, monkeypatch, id_length):
    def tool(command, env, cwd, timeout, stage, lock_fd):
        if stage == "pg_dump":
            (cwd / "database.dump").write_bytes(b"PGDMPsynthetic")
            return b""
        if stage == "restic confirmation":
            return json.dumps([{"id": "a" * 64, "tags": command[-1].split(",")}]).encode()
        assert command[-2:] == ["database.dump", "manifest.json"]
        assert "init" not in command
        assert (cwd / "manifest.json").stat().st_mode & 0o077 == 0
        return json.dumps({"message_type": "summary", "snapshot_id": "a" * id_length}).encode()

    monkeypatch.setattr("finrecover.backup.run_tool", tool)
    result = backup_service(settings, settings.services[0], tmp_path / "state", 1)
    assert result["archive_bytes"] == 14
    assert result["snapshot_id"] == "a" * 64
    assert result["recovery_point"] is None
    assert result["duration_seconds"] >= 0
    assert "secret" not in json.dumps(result)


def test_snapshots_filter_and_hide_metadata(settings, tmp_path, monkeypatch):
    data = [
        {
            "id": "a" * 64,
            "time": "2026-01-01T00:00:00Z",
            "tags": ["finrecover", "service:example-postgres"],
            "hostname": "synthetic-secret",
        },
        {"tags": ["finrecover", "service:another-service"]},
    ]
    monkeypatch.setattr("finrecover.backup.run_tool", lambda *a: json.dumps(data).encode())
    result = list_snapshots(settings, settings.services[0], tmp_path / "state", 1)
    assert len(result) == 1
    assert result[0]["snapshot_id"] == "a" * 64
    assert "secret" not in json.dumps(result)


@pytest.mark.parametrize("stamp", ["synthetic-secret", "0001-01-01T00:00:00+23:00", None])
def test_invalid_snapshot_timestamps_are_safe(settings, tmp_path, monkeypatch, stamp):
    data = [{"id": "a" * 64, "time": stamp, "tags": ["finrecover", "service:example-postgres"]}]
    monkeypatch.setattr("finrecover.backup.run_tool", lambda *a: json.dumps(data).encode())
    with pytest.raises(OperationError, match="invalid snapshot timestamp") as error:
        list_snapshots(settings, settings.services[0], tmp_path / "state", 1)
    assert "synthetic-secret" not in str(error.value)


@pytest.mark.parametrize("failure", ["missing", "multiple", "wrong_tag", "wrong_id"])
def test_unconfirmed_snapshot_never_succeeds(settings, tmp_path, monkeypatch, failure):
    def tool(command, env, cwd, timeout, stage, lock_fd):
        if stage == "pg_dump":
            (cwd / "database.dump").write_bytes(b"PGDMPsynthetic")
            return b""
        if stage == "restic backup":
            return b'{"message_type":"summary","snapshot_id":"aaaaaaaa"}'
        record = {"id": "a" * 64, "tags": command[-1].split(",")}
        if failure == "wrong_tag":
            record["tags"] = ["finrecover", "service:other"]
        if failure == "wrong_id":
            record["id"] = "b" * 64
        records = [] if failure == "missing" else [record] * (2 if failure == "multiple" else 1)
        return json.dumps(records).encode()

    monkeypatch.setattr("finrecover.backup.run_tool", tool)
    with pytest.raises(OperationError, match="unconfirmed"):
        backup_service(settings, settings.services[0], tmp_path / "state", 1)
    assert not (tmp_path / "state/example-postgres/work").exists()
    with closing(sqlite3.connect(tmp_path / "state/history.sqlite3")) as db:
        assert db.execute("SELECT status,failure_code,snapshot_id FROM jobs").fetchall() == [
            ("failed", "outcome_unknown", None)
        ]


def test_preexisting_work_directory_is_preserved(settings, tmp_path):
    state = tmp_path / "state"
    service = settings.services[0]
    with service_lock(state, service.name) as (directory, _):
        work = directory / "work"
        work.mkdir(mode=0o700)
        existing = work / "operator-data"
        existing.write_bytes(b"preserve")
    with pytest.raises(OperationError, match="unrecognized"):
        backup_service(settings, service, state, 1)
    assert existing.read_bytes() == b"preserve"


def test_retry_reclaims_marked_workspace(settings, tmp_path, monkeypatch):
    state = tmp_path / "state"
    service = settings.services[0]
    work = state / service.name / "work"

    remove = shutil.rmtree

    def interrupted_cleanup(path, *args, **kwargs):
        if path == work:
            raise OSError("simulated cleanup interruption")
        return remove(path, *args, **kwargs)

    def failed_dump(*args):
        raise OperationError("dump failed")

    monkeypatch.setattr("finrecover.backup.run_tool", failed_dump)
    with monkeypatch.context() as patch:
        patch.setattr("finrecover.backup.shutil.rmtree", interrupted_cleanup)
        with pytest.raises(OSError, match="cleanup interruption"):
            backup_service(settings, service, state, 1)
    assert (work / "pgpass").exists()
    with pytest.raises(OperationError, match="dump failed"):
        backup_service(settings, service, state, 1)
    assert not work.exists()


def test_start_failure_prevents_external_work(settings, tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr("finrecover.history.TIMEOUT", 0.1)
    monkeypatch.setattr("finrecover.backup.run_tool", lambda *args: pytest.fail("tool started"))
    with open_history(state), closing(sqlite3.connect(state / "history.sqlite3")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(HistoryError, match="start"):
            backup_service(settings, settings.services[0], state, 1)
        assert writer.execute("SELECT count(*) FROM jobs").fetchone() == (0,)
    assert not (state / "example-postgres/work").exists()


@pytest.mark.parametrize("fault", ["cancel_upload", "lost_commit_ack", "cleanup"])
def test_uncertain_outcome_is_not_retried(settings, tmp_path, monkeypatch, fault):
    state = tmp_path / "state"
    calls = []

    def tool(command, env, cwd, timeout, stage, lock_fd):
        calls.append(stage)
        if stage == "pg_dump":
            (cwd / "database.dump").write_bytes(b"PGDMPsynthetic")
            return b""
        if stage == "restic backup":
            if fault == "cancel_upload":
                raise KeyboardInterrupt
            return json.dumps({"message_type": "summary", "snapshot_id": "a" * 64}).encode()
        return json.dumps([{"id": "a" * 64, "tags": command[-1].split(",")}]).encode()

    finish = History.finish

    def finish_then_fail(self, *args, **kwargs):
        with pytest.raises(OperationError, match="still running"):
            with service_lock(state, settings.services[0].name):
                pytest.fail("lock released before completion")
        finish(self, *args, **kwargs)
        if fault == "lost_commit_ack":
            raise HistoryError("private-canary")

    monkeypatch.setattr("finrecover.backup.run_tool", tool)
    monkeypatch.setattr(History, "finish", finish_then_fail)
    if fault == "cleanup":
        remove = shutil.rmtree

        def fail_workspace_cleanup(path, *args, **kwargs):
            if path == state / "example-postgres/work":
                raise OSError("private-canary")
            return remove(path, *args, **kwargs)

        monkeypatch.setattr(shutil, "rmtree", fail_workspace_cleanup)
    with pytest.raises(OperationError) as exc:
        backup_service(settings, settings.services[0], state, 1)
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        [(job, status, code)] = db.execute("SELECT job_id,status,failure_code FROM jobs")
    assert job in str(exc.value) and "private-canary" not in str(exc.value)
    assert calls.count("restic backup") == 1
    assert (status, code) == (
        ("interrupted", "outcome_unknown") if fault == "cancel_upload" else ("succeeded", None)
    )


def leave_pending(settings, state, monkeypatch, *, upload=False):
    """Simulate a lost terminal update with the real admission and lock records."""

    def tool(command, env, cwd, timeout, stage, lock_fd):
        if upload and stage == "pg_dump":
            (cwd / "database.dump").write_bytes(b"PGDMPsynthetic")
            return b""
        raise OperationError("tool stopped")

    def lost(*args, **kwargs):
        raise HistoryError("private-canary")

    with monkeypatch.context() as patch:
        patch.setattr("finrecover.backup.run_tool", tool)
        patch.setattr(History, "finish", lost)
        with pytest.raises(OperationError, match="completion is unconfirmed"):
            backup_service(settings, settings.services[0], state, 1)
    with open_history(state) as jobs:
        pending = jobs.pending_backup(settings.services[0].name)
        assert pending
        return pending


@pytest.mark.parametrize("fault", ["missing", "copied", "truncated", "wrong_job", "multiple"])
def test_ambiguous_lock_preserves_job_and_workspace(settings, tmp_path, monkeypatch, fault):
    state = tmp_path / "state"
    service = settings.services[0]
    pending = leave_pending(settings, state, monkeypatch, upload=True)
    lock = state / service.name / "backup.lock"
    work = lock.parent / "work"
    work.mkdir(mode=0o700)
    (work / ".finrecover-work-v1").touch()
    witness = work / "preserve"
    witness.touch()
    if fault == "missing":
        lock.unlink()
    elif fault == "copied":
        # The original lock may still be held on a renamed inode.
        old = lock.rename(lock.with_suffix(".old"))
        lock.touch(mode=0o600)
        lock.write_bytes(old.read_bytes())
    elif fault == "truncated":
        lock.write_bytes(lock.read_bytes()[:-1])
    elif fault == "wrong_job":
        lock.write_bytes(lock.read_bytes().replace(pending.encode(), b"0" * 32))
    else:
        with open_history(state) as jobs:
            jobs.start(service.name)
    monkeypatch.setattr("finrecover.backup.run_tool", lambda *args: pytest.fail("tool started"))
    with pytest.raises((OperationError, HistoryError), match="continuity|Ambiguous"):
        backup_service(settings, service, state, 1)
    assert witness.exists()
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        rows = db.execute("SELECT job_id,status FROM jobs").fetchall()
        assert (pending, "running") in rows
        assert len(rows) == (2 if fault == "multiple" else 1)
        assert all(status == "running" for _, status in rows)


def test_reconciliation_busy_then_uncertain_stops_before_new_job(settings, tmp_path, monkeypatch):
    state = tmp_path / "state"
    service = settings.services[0]
    pending = leave_pending(settings, state, monkeypatch, upload=True)
    monkeypatch.setattr("finrecover.history.TIMEOUT", 0.1)
    monkeypatch.setattr("finrecover.backup.run_tool", lambda *args: pytest.fail("tool started"))
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(OperationError, match="reconciliation is unconfirmed"):
            backup_service(settings, service, state, 1)
        db.rollback()
        assert db.execute("SELECT job_id,status FROM jobs").fetchall() == [(pending, "running")]
        with pytest.raises(OperationError, match="unknown upload outcome"):
            backup_service(settings, service, state, 1)
        assert db.execute(
            "SELECT job_id,status,failure_code,elapsed_ms,snapshot_id FROM jobs"
        ).fetchall() == [(pending, "interrupted", "outcome_unknown", None, None)]


def test_racing_retries_reconcile_once_and_leave_other_service_alone(
    settings, tmp_path, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    state = tmp_path / "state"
    service = settings.services[0]
    pending = leave_pending(settings, state, monkeypatch)
    with open_history(state) as jobs:
        other = jobs.start("other")
    entered = Event()
    release = Event()

    def block_dump(*args):
        entered.set()
        assert release.wait(10)
        raise OperationError("synthetic dump stop")

    monkeypatch.setattr("finrecover.backup.run_tool", block_dump)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(backup_service, settings, service, state, 1)
        try:
            assert entered.wait(10)
            with pytest.raises(OperationError, match="still running"):
                backup_service(settings, service, state, 1)
        finally:
            release.set()
        with pytest.raises(OperationError, match="synthetic dump stop"):
            first.result(timeout=10)
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        rows = dict(db.execute("SELECT job_id,status FROM jobs"))
        assert rows.pop(pending) == "interrupted"
        assert rows.pop(other) == "running"
        assert list(rows.values()) == ["failed"]


@pytest.mark.parametrize("stage", ["admission", "upload"])
def test_evidence_sync_failure_stops_before_external_step(settings, tmp_path, monkeypatch, stage):
    state = tmp_path / "state"
    service = settings.services[0]
    with open_history(state):
        pass
    calls = []

    def tool(command, env, cwd, timeout, label, lock_fd):
        calls.append(label)
        assert label == "pg_dump"
        (cwd / "database.dump").write_bytes(b"PGDMPsynthetic")
        return b""

    sync = os.fsync

    def fail_sync(fd):
        if stage == "admission" or calls:
            raise OSError("synthetic sync failure")
        sync(fd)

    monkeypatch.setattr("finrecover.backup.run_tool", tool)
    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(OSError, match="sync failure"):
        backup_service(settings, service, state, 1)
    assert calls == ([] if stage == "admission" else ["pg_dump"])
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        assert db.execute("SELECT status,failure_code FROM jobs").fetchall() == (
            [] if stage == "admission" else [("failed", "io_error")]
        )


def test_uncertain_cleanup_failure_preserves_evidence(settings, tmp_path, monkeypatch):
    state = tmp_path / "state"
    service = settings.services[0]
    pending = leave_pending(settings, state, monkeypatch, upload=True)
    work = state / service.name / "work"
    work.mkdir(mode=0o700)
    (work / "private-canary").touch()
    with pytest.raises(OperationError, match="upload outcome unknown") as failure:
        backup_service(settings, service, state, 1)
    assert pending in str(failure.value) and "private-canary" not in str(failure.value)
    assert (work / "private-canary").exists()
    with open_history(state) as jobs:
        assert jobs.pending_backup(service.name) == pending


@pytest.mark.parametrize("persistent", [False, True])
def test_stream_rejection_during_child_exit(tmp_path, monkeypatch, persistent):
    signal_group = os.killpg
    calls = []

    def exiting(pid, sig):
        calls.append(pid)
        if len(calls) == 1 or persistent:
            raise PermissionError
        signal_group(pid, sig)

    def reject(_chunk):
        raise OperationError("rejected")

    monkeypatch.setattr(os, "killpg", exiting)
    script = "import time; print(1, flush=True); time.sleep(0.05)"
    with pytest.raises(PermissionError if persistent else OperationError):
        run_tool([sys.executable, "-c", script], {}, tmp_path, 2, "test", stdout_chunk=reject)
    assert len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("failure", ["missing", "oversize", "upload", "publication"])
def test_evidence_failure_boundaries(settings, tmp_path, monkeypatch, failure):
    state = tmp_path / "state"
    service = settings.services[0]
    uploads = []

    def capture(command, env, work, *args, **kwargs):
        (work / "database.dump").write_bytes(b"PGDMPsynthetic")
        if failure == "missing":
            return None
        return {"source": {}, "expected": {"items": "x" * (65536 if failure == "oversize" else 1)}}

    def upload(name, run, *args):
        uploads.append(run)
        if failure == "upload":
            raise OperationError("unconfirmed upload")
        return "a" * 64

    def deny(*args):
        raise OSError("private-canary")

    monkeypatch.setattr("finrecover.backup.checked_dump", capture)
    monkeypatch.setattr("finrecover.backup._upload", upload)
    monkeypatch.setattr("finrecover.backup.os.link", deny)
    with pytest.raises(OperationError) as error:
        backup_service(settings, service, state, 5, capture_evidence=True)
    assert "private-canary" not in str(error.value)
    assert bool(uploads) == (failure in {"upload", "publication"})
    assert not list((state / service.name).glob("*.observations.json"))
    assert not (state / service.name / "work").exists()
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        status, snapshot = db.execute("SELECT status,snapshot_id FROM jobs").fetchone()
    if failure == "publication":
        assert "succeeded" in str(error.value)
        assert (status, snapshot) == ("succeeded", "a" * 64)
    else:
        assert (status, snapshot) == ("failed", None)


def test_evidence_never_replaces_existing_link(tmp_path):
    from finrecover.backup import _publish_evidence

    work = tmp_path / "work"
    work.mkdir()
    original = tmp_path / "original"
    original.write_bytes(b"unchanged")
    (tmp_path / "run.observations.json").symlink_to(original)
    with pytest.raises(FileExistsError):
        _publish_evidence(work, "run", b"new")
    assert original.read_bytes() == b"unchanged"


@pytest.mark.parametrize("failure", ["upload", "readback", "publish"])
def test_signed_capture_never_retries_or_relabels_confirmed_upload(
    settings, tmp_path, monkeypatch, failure
):
    calls = []
    state = tmp_path / "state"
    service = settings.services[0]

    def capture(command, env, work, *args, **kwargs):
        assert kwargs["capture_evidence"]
        (work / "database.dump").write_bytes(b"PGDMPsynthetic")
        return {"source": {}, "expected": {}}

    def upload(*args):
        calls.append("upload")
        if failure == "upload":
            raise OperationError("unconfirmed upload")
        return "a" * 64

    def issue(*args):
        calls.append("issue")
        if failure == "readback":
            raise OperationError("readback failed")
        return b"synthetic"

    def deny(*args, **kwargs):
        calls.append("publish")
        raise OSError("private-canary")

    monkeypatch.setattr("finrecover.backup.checked_dump", capture)
    monkeypatch.setattr("finrecover.backup._upload", upload)
    monkeypatch.setattr("finrecover.issuance._issue_live", issue)
    monkeypatch.setattr("finrecover.backup._publish_evidence", deny)
    if failure == "upload":
        with pytest.raises(OperationError):
            backup_service(settings, service, state, 5, sign_receipt=True)
        assert calls == ["upload"]
    else:
        result = backup_service(settings, service, state, 5, sign_receipt=True)
        assert calls == (
            ["upload", "issue"] if failure == "readback" else ["upload", "issue", "publish"]
        )
        assert result["backup"] == "succeeded" and result["evidence"] == "unconfirmed"
        assert result["recovery_authorized"] is False and "private-canary" not in str(result)
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        assert db.execute("SELECT status FROM jobs").fetchall() == [
            ("failed" if failure == "upload" else "succeeded",)
        ]
