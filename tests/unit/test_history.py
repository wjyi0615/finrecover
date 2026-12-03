import concurrent.futures
import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from finrecover import history
from finrecover.history import HistoryError, open_history

RESULT = dict(snapshot_id="1" * 64, archive_sha256="a" * 64, archive_bytes=12, elapsed_ms=0)


@pytest.fixture
def state(tmp_path):
    return tmp_path.resolve() / "state"


def query(state, stmt, params=()):
    with closing(sqlite3.connect(state / "history.sqlite3")) as db, db:
        return db.execute(stmt, params).fetchall()


def test_lifecycle(state):
    with open_history(state) as store:
        jobs = [store.start("example") for _ in range(3)]
        store.finish(jobs[0], "succeeded", **RESULT)
        store.finish(jobs[1], "failed", elapsed_ms=24, failure_code="timeout")
        store.finish(jobs[2], "interrupted", failure_code="outcome_unknown")
        for jid in jobs + ["f" * 32]:
            with pytest.raises(HistoryError):
                store.finish(jid, "succeeded", **RESULT)
    assert query(state, "PRAGMA user_version") == [(1,)]
    assert query(
        state,
        "SELECT status,elapsed_ms,snapshot_id,archive_bytes,archive_sha256,"
        "failure_code FROM jobs ORDER BY rowid",
    ) == [
        ("succeeded", 0, "1" * 64, 12, "a" * 64, None),
        ("failed", 24, None, None, None, "timeout"),
        ("interrupted", None, None, None, None, "outcome_unknown"),
    ]
    for start, finish in query(state, "SELECT started_at,finished_at FROM jobs"):
        assert all(datetime.fromisoformat(t).utcoffset() == timedelta(0) for t in (start, finish))


def test_process_restart(state):
    script = (
        "from finrecover.history import open_history; from pathlib import Path; import sys\n"
        "with open_history(Path(sys.argv[1])) as store: print(store.start('example'))"
    )
    jid = subprocess.check_output(
        [sys.executable, "-c", script, str(state)], text=True, timeout=10
    ).strip()
    with open_history(state) as store:
        store.finish(jid, "interrupted", failure_code="interrupted")


@pytest.mark.parametrize(
    ("status", "result"),
    [
        ("running", {}),
        ("invalid", {}),
        ("succeeded", {}),
        ("succeeded", {**RESULT, "archive_bytes": True}),
        ("succeeded", {**RESULT, "snapshot_id": "short"}),
        ("succeeded", {**RESULT, "archive_sha256": "bad"}),
        ("failed", {**RESULT, "failure_code": "timeout"}),
        ("failed", {"elapsed_ms": -1}),
        ("interrupted", {"failure_code": "postgres://secret-canary"}),
    ],
)
def test_invalid_and_no_secrets(state, status, result):
    with open_history(state) as store:
        jid = store.start("example")
        with pytest.raises(HistoryError) as failure:
            store.finish(jid, status, **result)
        for args in [("postgres://secret-canary",), ("example", "postgres://secret-canary")]:
            with pytest.raises(HistoryError) as start:
                store.start(*args)
            assert "secret-canary" not in str(start.value)
        assert "secret-canary" not in str(failure.value)
    assert query(state, "SELECT status FROM jobs") == [("running",)]
    assert all(b"secret-canary" not in p.read_bytes() for p in state.iterdir())


def test_schema_and_corruption(state):
    with open_history(state) as store:
        store.start("demo")
    query(state, "PRAGMA user_version=2")
    with pytest.raises(HistoryError):
        with open_history(state):
            pytest.fail()
    assert query(state, "PRAGMA user_version") == [(2,)]
    query(state, "PRAGMA user_version=1")
    query(state, "DROP INDEX jobs_service_time")
    with pytest.raises(HistoryError):
        with open_history(state):
            pytest.fail()
    path = state / "history.sqlite3"
    path.write_bytes(b"not a database")
    with pytest.raises(HistoryError):
        with open_history(state):
            pytest.fail()
    assert path.read_bytes() == b"not a database"


def test_concurrent_creation_and_finish(state):
    def begin(_):
        with open_history(state) as store:
            return store.start("example")

    def finish(jid):
        with open_history(state) as store:
            try:
                store.finish(jid, "succeeded", **RESULT)
            except HistoryError as exc:
                assert "already finished" in str(exc)
                return False
            return True

    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        jobs = list(pool.map(begin, range(4)))
        assert len(set(jobs)) == 4
        assert sum(pool.map(finish, [jobs[0]] * 4)) == 1


def test_rollback_on_busy_commit(state, monkeypatch):
    monkeypatch.setattr(history, "TIMEOUT", 0.1)
    with open_history(state) as store:
        jid = store.start("example")
        with closing(sqlite3.connect(state / "history.sqlite3")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM jobs").fetchall()
            with pytest.raises(HistoryError):
                store.finish(jid, "succeeded", **RESULT)
        assert query(state, "SELECT status,finished_at FROM jobs") == [("running", None)]
        store.finish(jid, "succeeded", **RESULT)


def test_private_journal(state):
    previous = os.umask(0)
    try:
        with open_history(state) as store:
            jid = store.start("example")
        dbpath = state / "history.sqlite3"
        with closing(sqlite3.connect(dbpath)) as db:
            db.execute("UPDATE jobs SET service='updated' WHERE job_id=?", (jid,))
            for path, mode in [
                (state, 0o700),
                (dbpath, 0o600),
                (state / "history.sqlite3-journal", 0o600),
            ]:
                assert stat.S_IMODE(path.stat().st_mode) == mode
    finally:
        os.umask(previous)


@pytest.mark.parametrize(
    "fault",
    [
        "dir_link",
        "ancestor_link",
        "loose_dir",
        "loose_parent",
        "file_link",
        "hardlink",
        "fifo",
        "loose_db",
        "journal_link",
        "wal",
    ],
)
def test_unsafe_paths(state, fault):
    state.mkdir(mode=0o700)
    outside = state.parent / "unrelated"
    outside.write_bytes(b"preserve")
    path = state / "history.sqlite3"
    if fault == "dir_link":
        state.rmdir()
        state.symlink_to(state.parent)
    elif fault == "ancestor_link":
        (state / "alias").symlink_to(state.parent)
        state = state / "alias" / "new"
    elif fault == "loose_dir":
        state.chmod(0o755)
    elif fault == "loose_parent":
        state.chmod(0o777)
        state = state / "child"
    elif fault == "file_link":
        path.symlink_to(outside)
    elif fault == "hardlink":
        outside.chmod(0o600)
        os.link(outside, path)
    elif fault == "fifo":
        os.mkfifo(path, 0o600)
    elif fault == "loose_db":
        path.touch(mode=0o644)
        path.chmod(0o644)
    elif fault == "journal_link":
        (state / "history.sqlite3-journal").symlink_to(outside)
    else:
        (state / "history.sqlite3-wal").touch(mode=0o600)
    with pytest.raises(HistoryError):
        with open_history(state):
            pytest.fail()
    assert outside.read_bytes() == b"preserve"


def test_init_rollback_and_unversioned_file(state, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(history, "INDEX", "INVALID SQL")
        with pytest.raises(HistoryError):
            with open_history(state):
                pytest.fail()
    assert not list(state.iterdir())
    path = state / "history.sqlite3"
    path.touch(mode=0o600)
    query(state, "CREATE TABLE unrelated(value TEXT)")
    with pytest.raises(HistoryError):
        with open_history(state):
            pytest.fail()
    assert query(state, "PRAGMA user_version") == [(0,)]
    assert query(state, "SELECT name FROM sqlite_schema") == [("unrelated",)]


def test_duplicate_and_db_constraint(state, monkeypatch):
    with open_history(state) as store:
        job_id = store.start("example")
        monkeypatch.setattr(history.uuid, "uuid4", lambda: history.uuid.UUID(job_id))
        with pytest.raises(HistoryError):
            store.start("second")
    with pytest.raises(sqlite3.IntegrityError):
        query(state, "UPDATE jobs SET status='succeeded', finished_at=started_at, elapsed_ms=0")
    assert query(state, "SELECT job_id, service, status FROM jobs") == [
        (job_id, "example", "running")
    ]


def test_existing_reader_lock_survives_another_open(state):
    # On POSIX a raw open/close of the DB can invalidate process-owned SQLite locks.
    with open_history(state) as store:
        job = store.start("example")
    probe = (
        "import sqlite3,sys\n"
        "db=sqlite3.connect(sys.argv[1],timeout=0.1)\n"
        "try: db.execute('BEGIN EXCLUSIVE')\n"
        "except sqlite3.OperationalError as e: sys.exit(0 if e.sqlite_errorcode==5 else 2)\n"
        "sys.exit(1)"
    )
    with closing(sqlite3.connect(state / "history.sqlite3")) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT job_id FROM jobs").fetchone() == (job,)
        with open_history(state):
            subprocess.run(
                [sys.executable, "-c", probe, state / "history.sqlite3"], check=True, timeout=5
            )


def test_foreign_owned_file_is_refused(state, monkeypatch):
    with open_history(state):
        pass
    path = state / "history.sqlite3"
    original = type(path).lstat

    def foreign_owner(self):
        info = original(self)
        if self == path:
            fields = list(info)
            fields[stat.ST_UID] = info.st_uid + 1
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(type(path), "lstat", foreign_owner)
    with pytest.raises(HistoryError, match="Unsafe history file"):
        with open_history(state):
            pytest.fail()
