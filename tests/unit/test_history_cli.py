"""Public read-only queries against a real private SQLite store."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from finrecover.history import open_history


@pytest.fixture
def state(tmp_path):
    return tmp_path.resolve() / ".local/state/finrecover"


def run(state, *args, code=0, default=False):
    options = [] if default else ["--state-dir", str(state)]
    result = subprocess.run(
        [Path(sys.executable).parent / "finrecover", *args, *options],
        env={**os.environ, "HOME": str(state.parents[2])},
        cwd=state.parents[2],
        capture_output=True,
        text=True,
        timeout=10,
    )
    output = result.stdout + result.stderr
    assert "private-canary" not in output and "Traceback" not in output
    assert str(state) not in output
    assert result.returncode == code, output
    if "--json" in args:
        assert not result.stderr
        body = json.loads(result.stdout)
        assert body["ok"] is (code == 0)
        if code:
            assert body["messages"]
            return
        assert body["command"] == args[0]
        return body["result"]
    assert not (result.stdout if code else result.stderr)
    return output


def test_history_and_latest_per_service(state):
    with open_history(state) as store:
        b = store.start("beta")
        store.finish(b, "interrupted", failure_code="outcome_unknown")
        ids = sorted([store.start("alpha") for _ in range(2)], reverse=True)
        store.finish(ids[1], "failed", elapsed_ms=0, failure_code="timeout")
    path = state / "history.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE jobs SET started_at='2026-01-01T00:00:00+00:00'")
    before = path.read_bytes(), path.stat().st_mtime_ns
    jobs = run(state, "history", "alpha", "--json", default=True)["jobs"]
    assert [j["job_id"] for j in jobs] == ids
    assert jobs[0]["status"] == "running" and jobs[0]["finished_at"] is None
    assert jobs[1]["failure_code"] == "timeout" and jobs[1]["elapsed_ms"] == 0
    assert run(state, "history", "alpha", "--limit", "1", "--json") == {
        "jobs": jobs[:1],
        "truncated": True,
    }
    status = run(state, "status", "--json")
    assert [j["job_id"] for j in status["jobs"]] == [ids[0], b]
    assert status["jobs"][1]["failure_code"] == "outcome_unknown"
    assert status["truncated"] is False
    assert run(state, "status", "--limit", "1", "--json") == {"jobs": jobs[:1], "truncated": True}
    assert "Worker activity is unknown" in run(state, "status")
    assert "failure_code=timeout" in run(state, "history", "alpha")
    assert before == (path.read_bytes(), path.stat().st_mtime_ns)
    assert list(state.iterdir()) == [path]


def test_empty_and_default_limit(state):
    with open_history(state) as store:
        assert run(state, "status", "--json") == {"jobs": [], "truncated": False}
        for _ in range(21):
            store.start("example")
    result = run(state, "history", "example", "--json")
    assert len(result["jobs"]) == 20 and result["truncated"]
    assert "No matching jobs" in run(state, "history", "absent")


@pytest.mark.parametrize(
    "args",
    [
        ["history", "private-canary!"],
        ["history", "example", "--limit", "0"],
        ["status", "--limit", "101"],
        ["status", "--limit", "private-canary"],
    ],
)
def test_usage_errors(state, args):
    run(state, *args, "--json", code=2)
    assert not state.exists()


def test_missing_store_never_initialized(state):
    run(state, "status", "--json", code=1)
    assert not state.exists()
    state.mkdir(parents=True, mode=0o700)
    assert "does not exist" in run(state, "history", "example", code=1)
    assert not list(state.iterdir())


@pytest.mark.parametrize(
    "problem",
    ["version", "timestamp", "failure", "oversized", "wal", "permissions", "symlink", "corrupt"],
)
def test_reject_unsafe_or_malformed_store_without_output_or_repair(state, problem):
    with open_history(state) as store:
        store.finish(store.start("example"), "failed", elapsed_ms=1, failure_code="timeout")
    path = state / "history.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        if problem == "version":
            db.execute("PRAGMA user_version=2")
        elif problem == "timestamp":
            db.execute("UPDATE jobs SET started_at='private-canary+00:00'")
        elif problem == "failure":
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE jobs SET failure_code='private-canary'")
        elif problem == "oversized":
            db.execute("UPDATE jobs SET finished_at=zeroblob(10000)")
        elif problem == "wal":
            assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    if problem == "permissions":
        path.chmod(0o644)
    elif problem == "symlink":
        path.symlink_to(path.rename(state / "private-canary"))
    elif problem == "corrupt":
        path.write_bytes(b"private-canary")
    before = path.read_bytes(), set(state.iterdir())
    run(state, "status", "--json", code=1)
    assert before == (path.read_bytes(), set(state.iterdir()))


def test_reader_observes_only_committed_jobs(state):
    with open_history(state) as store:
        job = store.start("example")
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        db.execute("DELETE FROM jobs")
        assert run(state, "status", "--json")["jobs"][0]["job_id"] == job
        db.rollback()


@pytest.mark.parametrize("command", ["history", "status"])
def test_query_help_without_store(state, command):
    assert "Usage" in run(state, command, "--help")
    assert not state.exists()


def test_latest_start_wins_over_id_and_previous_success(state):
    with open_history(state) as store:
        newer, older = sorted([store.start("example"), store.start("example")])
        store.finish(
            older,
            "succeeded",
            elapsed_ms=1,
            snapshot_id="1" * 64,
            archive_bytes=1,
            archive_sha256="2" * 64,
        )
        store.finish(newer, "failed", elapsed_ms=1, failure_code="timeout")
    with closing(sqlite3.connect(state / "history.sqlite3")) as db, db:
        db.execute(
            "UPDATE jobs SET started_at='2026-01-01T00:00:00+00:00' WHERE job_id=?", (older,)
        )
        db.execute(
            "UPDATE jobs SET started_at='2026-01-01T00:00:00.000001+00:00' WHERE job_id=?", (newer,)
        )
    jobs = run(state, "history", "example", "--limit", "100", "--json")["jobs"]
    assert [job["job_id"] for job in jobs] == [newer, older]
    assert run(state, "status", "--json")["jobs"] == jobs[:1]
    assert jobs[0]["status"] == "failed"


def test_exclusive_writer_returns_bounded_safe_error(state):
    with open_history(state):
        pass
    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        db.execute("BEGIN EXCLUSIVE")
        run(state, "status", "--json", code=1)
        db.rollback()


def test_recovery_queries_across_processes_and_safe_errors(state):
    restore, ref = "b" * 32, "e" * 64
    with open_history(state) as store:
        store.migrate_recovery()
        store.start_restore("demo", restore, "a" * 32, "c" * 64, "d" * 64, ref)
        store.finish_recovery(
            restore, "restored_pending_verification", database_restore_ns=11, restore_total_ns=25
        )
        verify = store.start_verify(restore, ref)
    assert "Worker activity is unknown" in run(state, "status")
    with open_history(state) as store:
        store.finish_recovery(verify, "verified", verification_ns=42)
    jobs = run(state, "history", "demo", "--json")["jobs"]
    assert [job["operation"] for job in jobs] == ["verify", "restore"]
    assert jobs[0]["job_id"] == verify and jobs[0]["restore_id"] == restore
    assert jobs[0]["allocation_ref"] == ref and jobs[0]["verification_ns"] == 42
    assert jobs[1]["database_restore_ns"] == 11 and jobs[1]["restore_total_ns"] == 25
    assert run(state, "status", "--json")["jobs"] == jobs[:1]
    assert "verification_ns=42" in run(state, "history", "demo")
    run(state, "history", "invalid!", "--json", code=2)
    with closing(sqlite3.connect(state / "history.sqlite3")) as db, db:
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.execute("UPDATE jobs SET allocation_ref='private-canary'")
    run(state, "status", "--json", code=1)
