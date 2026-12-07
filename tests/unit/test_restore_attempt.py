import json
import os
import stat

import pytest

from finrecover.allocation import check_attempt, exclusive_epoch, reserve_attempt
from finrecover.process import OperationError


def evidence(run):
    target = {
        "database_name": "drill_" + run.name,
        "loader": "loader_" + run.name,
        "route": [1, 2],
        "database_oid": 42,
    }
    signed = {
        "service": "ledger",
        "snapshot_id": "a" * 64,
        "archive_sha256": "b" * 64,
        "run_id": "c" * 32,
        "expected": {"private-observation": 1},
    }
    return target, "d" * 64, signed


def test_one_private_reference_per_attempt(tmp_path):
    tickets = []
    for _ in range(2):
        with exclusive_epoch(tmp_path) as run:
            target, binding, signed = evidence(run)
            ticket = reserve_attempt(run, target, binding, signed)
            path = run / "attempt.json"
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert path.read_bytes() == ticket
            record = json.loads(ticket)
            assert set(record) == {"service", "snapshot_id", "restore_id", "binding"}
            assert record["restore_id"] == run.name
            assert record["service"] == signed["service"]
            assert record["snapshot_id"] == signed["snapshot_id"]
            assert b"private-observation" not in ticket
            check_attempt(ticket, run, target, binding, signed)
            for stale in tickets:
                with pytest.raises(OperationError):
                    check_attempt(stale, run, target, binding, signed)
            tickets.append(ticket)
        with pytest.raises(OperationError):
            check_attempt(ticket, run, target, binding, signed)
    assert tickets[0] != tickets[1]


def test_duplicate_cannot_replace_or_retry(tmp_path):
    with pytest.raises(OperationError, match="Cannot reserve"), exclusive_epoch(tmp_path) as run:
        original = reserve_attempt(run, *evidence(run))
        reserve_attempt(run, *evidence(run))
    assert (run / "attempt.json").read_bytes() == original
    with pytest.raises(OperationError), exclusive_epoch(tmp_path):
        pytest.fail("duplicate attempt cleared quarantine")


def test_changed_evidence_never_matches(tmp_path):
    with exclusive_epoch(tmp_path) as run:
        target, binding, signed = evidence(run)
        ticket = reserve_attempt(run, target, binding, signed)
        for changed in (
            (dict(target, route=[2, 1]), binding, signed),
            (dict(target, database_oid=43), binding, signed),
            (target, "e" * 64, signed),
            (target, binding, dict(signed, archive_sha256="f" * 64)),
            (target, binding, dict(signed, run_id="f" * 32)),
            (target, binding, dict(signed, expected={})),
        ):
            with pytest.raises(OperationError):
                check_attempt(ticket, run, *changed)


@pytest.mark.parametrize("fault", ["changed", "missing", "symlink", "public", "stale", "unmarked"])
def test_changed_record_or_epoch_blocks_handoff(tmp_path, fault):
    with pytest.raises(OperationError), exclusive_epoch(tmp_path) as run:
        ticket = reserve_attempt(run, *evidence(run))
        path = run / "attempt.json"
        if fault == "changed":
            path.write_bytes(ticket + b" ")
        elif fault == "missing":
            path.unlink()
        elif fault == "symlink":
            path.rename(run / "copy")
            path.symlink_to(run / "copy")
        elif fault == "public":
            path.chmod(0o644)
        elif fault == "stale":
            (tmp_path / "active").write_text("0" * 32)
        else:
            (run / "QUARANTINED").unlink()
        check_attempt(ticket, run, *evidence(run))
    assert (tmp_path / "active").exists()


@pytest.mark.parametrize("directory", [False, True])
def test_sync_failure_keeps_epoch_closed(tmp_path, monkeypatch, directory):
    sync = os.fsync

    def fail(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == directory:
            raise OSError("private diagnostic")
        sync(fd)

    with (
        pytest.raises(OperationError, match="Cannot reserve") as error,
        exclusive_epoch(tmp_path) as run,
    ):
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", fail)
            reserve_attempt(run, *evidence(run))
    assert "private diagnostic" not in str(error.value)
    assert (tmp_path / "active").read_text() == run.name
    with pytest.raises(OperationError), exclusive_epoch(tmp_path):
        pytest.fail("failed persistence admitted another attempt")
