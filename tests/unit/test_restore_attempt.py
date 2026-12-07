import json
import os
import socket
import stat
import subprocess
from unittest.mock import Mock

import pytest

from finrecover.allocation import (
    RestoreInterrupted,
    check_attempt,
    exclusive_epoch,
    interrupted_result,
    receive_duration,
    reserve_attempt,
    restore_attempt,
    restore_duration,
    sealed_result,
)
from finrecover.process import OperationError, ToolTimeout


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


@pytest.mark.parametrize(
    "suffix", [b"", b" 0", b" -1", b" 3.2", b" 1\n", b" 1 2", b" 1" * 50, b" " + b"9" * 20]
)
def test_reject_incomplete_or_invalid_ack(suffix):
    with pytest.raises(OperationError):
        restore_duration(b"a" * 64 + suffix, "a" * 64)


def test_reject_ack_for_different_archive():
    with pytest.raises(OperationError):
        restore_duration(b"a" * 64 + b" 123", "b" * 64)


def test_pending_result_preserves_reference_and_separate_intervals(tmp_path, monkeypatch):
    with exclusive_epoch(tmp_path) as run:
        args = evidence(run)
        ticket = reserve_attempt(run, *args)
        database = restore_duration(b"b" * 64 + b" 123", args[2]["archive_sha256"])
        monkeypatch.setattr("finrecover.allocation.time.monotonic_ns", lambda: 1500)
        assert sealed_result(ticket, run, *args, 1000, database) == {
            **json.loads(ticket),
            "status": "restored_pending_verification",
            "database_restore_ns": 123,
            "restore_total_ns": 500,
        }
        for invalid in (0, -1, True, 501):
            with pytest.raises(OperationError):
                sealed_result(ticket, run, *args, 1000, invalid)
        (run / "attempt.json").unlink()
        with pytest.raises(OperationError):
            sealed_result(ticket, run, *args, 1000, database)


def test_interrupted_result_has_no_verifier_reference_or_inferred_duration():
    assert interrupted_result("a" * 32) == {
        "restore_id": "a" * 32,
        "status": "indeterminate",
        "database_restore_ns": None,
        "restore_total_ns": None,
    }
    with pytest.raises(OperationError):
        interrupted_result("invalid")


@pytest.mark.parametrize("admission", [False, True])
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (KeyboardInterrupt(), "cancelled"),
        (TimeoutError("private diagnostic"), "timeout"),
        (ToolTimeout("private diagnostic"), "timeout"),
        (subprocess.TimeoutExpired(["private diagnostic"], 1), "timeout"),
    ],
)
def test_interruption_depends_on_live_admission_boundary(tmp_path, admission, error, code):
    with pytest.raises(RestoreInterrupted) as caught, restore_attempt(tmp_path) as (run, begin):
        reserve_attempt(run, *evidence(run))
        if admission:
            # Interruption can land before the first grant returns.
            begin()
        raise error
    assert caught.value.result == {
        "restore_id": run.name,
        "status": "indeterminate" if admission else "failed",
        "failure_code": code,
        "database_restore_ns": None,
        "restore_total_ns": None,
    }
    assert "private diagnostic" not in str(caught.value)
    assert (tmp_path / "active").read_text() == run.name
    assert (run / "QUARANTINED").exists()
    assert interrupted_result(run.name)["status"] == "indeterminate"
    with pytest.raises(OperationError), restore_attempt(tmp_path):
        pytest.fail("interruption permitted retry")


def test_admission_cannot_restart_or_hide_program_errors(tmp_path):
    with pytest.raises(ValueError, match="unexpected"), restore_attempt(tmp_path) as (_, begin):
        begin()
        with pytest.raises(OperationError):
            begin()
        raise ValueError("unexpected")


@pytest.mark.parametrize(
    "packet", [b"", b"private diagnostic", b"b" * 64 + b" 1", b"a" * 64 + b" " + b"1" * 19 + b"x"]
)
def test_unconfirmed_worker_quarantines_after_admission(tmp_path, packet):
    reader, writer = socket.socketpair()
    with (
        reader,
        writer,
        pytest.raises(RestoreInterrupted) as caught,
        restore_attempt(tmp_path) as (run, begin),
    ):
        reserve_attempt(run, *evidence(run))
        begin()
        writer.sendall(packet)
        writer.shutdown(socket.SHUT_WR)
        receive_duration(reader, "a" * 64)
    assert caught.value.result == {
        "restore_id": run.name,
        "status": "indeterminate",
        "failure_code": "worker_unconfirmed",
        "database_restore_ns": None,
        "restore_total_ns": None,
    }
    assert "private diagnostic" not in str(caught.value)
    assert (run / "QUARANTINED").exists()
    assert (tmp_path / "active").read_text() == run.name
    with pytest.raises(OperationError), restore_attempt(tmp_path):
        pytest.fail("unconfirmed completion permitted reuse")


@pytest.mark.parametrize(
    ("error", "code"), [(ConnectionResetError, "worker_unconfirmed"), (TimeoutError, "timeout")]
)
def test_worker_disconnect_preserves_timeout_classification(tmp_path, error, code):
    channel = Mock()
    channel.recv.side_effect = error("private diagnostic")
    with pytest.raises(RestoreInterrupted) as caught, restore_attempt(tmp_path) as (_, begin):
        begin()
        receive_duration(channel, "a" * 64)
    assert caught.value.result["failure_code"] == code
    assert caught.value.result["status"] == "indeterminate"
    assert "private diagnostic" not in str(caught.value)
