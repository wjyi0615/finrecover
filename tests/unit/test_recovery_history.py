"""Recovery records are observations only. Exercise real SQLite transactions."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from finrecover import history
from finrecover.history import History, HistoryError, open_history, read_jobs

BACKUP = "a" * 32
RESTORE = "b" * 32
SNAPSHOT = "c" * 64
DIGEST = "d" * 64
REF = "e" * 64
LINK = ("demo", RESTORE, BACKUP, SNAPSHOT, DIGEST, REF)
PENDING = "restored_pending_verification"


@pytest.fixture
def state(tmp_path):
    return tmp_path.resolve() / "history"


def seal(store, job=RESTORE):
    store.finish_recovery(job, PENDING, database_restore_ns=123, restore_total_ns=456)


def test_explicit_migration_preserves_every_backup_state_and_read_shape(state):
    with open_history(state) as store:
        store.start("demo", job_id=BACKUP)
        store.finish(
            BACKUP,
            "succeeded",
            elapsed_ms=5,
            snapshot_id=SNAPSHOT,
            archive_bytes=20,
            archive_sha256=DIGEST,
        )
        store.finish(store.start("demo"), "failed", elapsed_ms=1, failure_code="timeout")
        store.finish(store.start("demo"), "interrupted", failure_code="interrupted")
        unfinished = store.start("other")
        with pytest.raises(HistoryError):
            store.start_restore(*LINK)
    before = read_jobs(state, "demo", 10), read_jobs(state, None, 10)
    with open_history(state) as store:
        store.migrate_recovery()
        store.migrate_recovery()
    assert before == (read_jobs(state, "demo", 10), read_jobs(state, None, 10))
    with open_history(state) as store:
        assert store.pending_backup("other") == unfinished
        store.finish(unfinished, "interrupted", failure_code="interrupted")
        store.finish(store.start("new"), "failed", elapsed_ms=2, failure_code="timeout")
        with pytest.raises(HistoryError):
            store.start_restore(*LINK[:3], "0" * 64, DIGEST, REF)
        store.start_restore(*LINK)
        assert store.pending_backup("demo") is None
    assert read_jobs(state, "demo", 1)[0][0]["backup_id"] == BACKUP


def test_rollback_even_after_copy_and_old_table_removal(state):
    with open_history(state) as store:
        store.start("demo")
    before = read_jobs(state, "demo", 1)
    denied = []

    def deny_version(action, key, value, database, trigger):
        if action == sqlite3.SQLITE_PRAGMA and key == "user_version" and value == "2":
            denied.append(True)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with closing(sqlite3.connect(state / "history.sqlite3")) as db:
        db.set_authorizer(deny_version)
        with pytest.raises(HistoryError):
            History(db).migrate_recovery()
        assert denied and db.execute("PRAGMA user_version").fetchone() == (1,)
    assert read_jobs(state, "demo", 1) == before


def test_repeated_snapshot_distinct_attempts_and_one_use_verification(state):
    with open_history(state) as store:
        store.migrate_recovery()
        store.start_restore(*LINK)
        with pytest.raises(HistoryError):
            store.start_verify(RESTORE, REF)
        with pytest.raises(HistoryError):
            store.finish(RESTORE, "failed", elapsed_ms=1, failure_code="timeout")
        with pytest.raises(HistoryError):
            store.finish_recovery(RESTORE, "verified", verification_ns=1)
        seal(store)
        with pytest.raises(HistoryError):
            store.start_verify(RESTORE, "f" * 64)
        check = store.start_verify(RESTORE, REF)
        store.finish_recovery(check, "verified", verification_ns=78)
        with pytest.raises(HistoryError):
            store.start_verify(RESTORE, REF)
        with pytest.raises(HistoryError):
            store.finish_recovery(check, "failed", failure_code="mismatch")
        second = "1" * 32
        store.start_restore("demo", second, BACKUP, SNAPSHOT, DIGEST, "2" * 64)
        store.finish_recovery(second, "indeterminate", failure_code="worker_unconfirmed")
        with pytest.raises(HistoryError):
            store.start_verify(second, "2" * 64)
    rows, truncated = read_jobs(state, "demo", 5)
    assert not truncated and len(rows) == 3
    jobs = {row["job_id"]: row for row in rows}
    assert jobs[check]["restore_id"] == RESTORE != check
    assert jobs[check]["verification_ns"] == 78
    assert jobs[RESTORE]["status"] == PENDING
    assert jobs[second]["status"] == "indeterminate"
    assert jobs[second]["database_restore_ns"] is None


def test_serialized_migration_and_competing_verifiers(state):
    with open_history(state):
        pass
    barrier = Barrier(2)

    def migrate(_):
        with open_history(state) as store:
            barrier.wait(timeout=5)
            store.migrate_recovery()

    def verify(_):
        with open_history(state) as store:
            barrier.wait(timeout=5)
            try:
                return store.start_verify(RESTORE, REF)
            except HistoryError:
                return None

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(migrate, range(2)))
        with open_history(state) as store:
            store.start_restore(*LINK)
            seal(store)
        results = list(pool.map(verify, range(2)))
    assert results.count(None) == 1
    assert len(read_jobs(state, "demo", 5)[0]) == 2


def test_busy_finish_does_not_publish_success_or_retry(state, monkeypatch):
    monkeypatch.setattr(history, "TIMEOUT", 0.05)
    with open_history(state) as store:
        store.migrate_recovery()
        store.start_restore(*LINK)
        seal(store)
        check = store.start_verify(RESTORE, REF)
        with closing(sqlite3.connect(state / "history.sqlite3")) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM jobs").fetchall()
            with pytest.raises(HistoryError):
                store.finish_recovery(check, "verified", verification_ns=99)
    row = read_jobs(state, "demo", 1)[0][0]
    assert row["status"] == "running" and row["verification_ns"] is None
    with open_history(state) as store, pytest.raises(HistoryError):
        store.start_verify(RESTORE, REF)


def test_reject_untrusted_fields_and_invalid_durations(state):
    with open_history(state) as store:
        store.migrate_recovery()
        for index in range(len(LINK)):
            args = list(LINK)
            args[index] = "private-canary!"
            with pytest.raises(HistoryError, match="Invalid recovery reference"):
                store.start_restore(*args)
        store.start_restore(*LINK)
        for status, values in [
            ("failed", dict(failure_code="private-canary!")),
            (PENDING, dict(database_restore_ns=20, restore_total_ns=19)),
            (PENDING, dict(database_restore_ns=True, restore_total_ns=10)),
            ("indeterminate", dict(verification_ns=1, failure_code="timeout")),
            ("running", {}),
        ]:
            with pytest.raises(HistoryError):
                store.finish_recovery(RESTORE, status, **values)
    assert b"private-canary" not in (state / "history.sqlite3").read_bytes()
