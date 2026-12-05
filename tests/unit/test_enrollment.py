"""Closed recovery must reject ambiguous identity and archive handoffs."""

import hashlib
import json
import os
import socket
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from finrecover import enrollment
from finrecover.enrollment import _admin_file, _validate, inspected_archive
from finrecover.process import OperationError

MACHINE = "1" * 32
BOOT = "12345678-1234-1234-1234-123456789abc"
HOST = dict(
    environment="trial",
    machine_id=MACHINE,
    boot_id=BOOT,
    authority={"uid": 101, "gid": 101},
    worker={"uid": 102, "gid": 102},
    valid_from=100,
    expires_at=200,
    producer={},
)


@pytest.mark.parametrize(
    "change",
    [
        {"machine_id": "2" * 32},
        {"boot_id": "old"},
        {"environment": "postgresql://invalid"},
        {"valid_from": 151},
        {"expires_at": 150},
        {"expires_at": 86501},
        {"valid_from": True},
        {"authority": {"uid": 0, "gid": 101}},
        {"worker": {"uid": 101, "gid": 102}},
        {"worker": {"uid": 102, "gid": 101}},
        {"worker": {"uid": True, "gid": 102}},
        {"allow_restore": True},
    ],
)
def test_host_must_match_current_boot_and_distinct_accounts(change):
    _validate(HOST, MACHINE, BOOT, 150)
    with pytest.raises(OperationError):
        _validate({**HOST, **change}, MACHINE, BOOT, 150)


def test_private_self_enrollment_is_insufficient(tmp_path):
    path = tmp_path / "registration"
    path.write_text(json.dumps(HOST))
    path.chmod(0o400)
    with pytest.raises(OperationError):
        _admin_file(path, 4096)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credentials")
@pytest.mark.parametrize("fault", ["missing", "wrong_uid", "different_policy"])
def test_no_transfer_before_peer_and_policy_match(tmp_path, monkeypatch, fault):
    endpoint = tmp_path / "worker"
    monkeypatch.setattr(enrollment, "SOCKET", endpoint)
    worker = {"uid": os.getuid() + int(fault == "wrong_uid"), "gid": os.getgid()}
    signed = {"service": "example", "expected": {}, "archive_sha256": "0" * 64}

    def attempt():
        with (tmp_path / "fixture").open("w+b") as stream, pytest.raises(OperationError):
            enrollment.worker_check(stream, signed, "1" * 64, "trial", worker)

    if fault == "missing":
        attempt()
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(endpoint))
        listener.listen(1)
        listener.settimeout(5)
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(attempt)
            channel, _ = listener.accept()
            with channel:
                channel.settimeout(5)
                if fault == "different_policy":
                    channel.sendall(b"2" * 64)
                assert channel.recv(1) == b""
            result.result(timeout=5)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux descriptor handoff")
@pytest.mark.parametrize(
    "fault", ["named", "writable", "wrong_owner", "wrong_digest", "extra_fd", "oversize"]
)
def test_inspector_rejects_unbound_descriptors(tmp_path, fault):
    path = tmp_path / "archive"
    path.write_bytes(b"PGDMP")
    path.chmod(0o600)
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with left, right, path.open("r+b" if fault == "writable" else "rb") as stream:
        if fault != "named":
            path.unlink()
        digest = "0" * 64 if fault == "wrong_digest" else hashlib.sha256(b"PGDMP").hexdigest()
        packet = json.dumps({"sha256": digest, "expected": {}}).encode()
        if fault == "oversize":
            packet += b" " * 100000
        fds = [stream.fileno()] * (2 if fault == "extra_fd" else 1)
        assert socket.send_fds(left, [packet], fds) == len(packet)
        with (
            pytest.raises(OperationError, match="worker identity"),
            inspected_archive(right, os.getuid() + int(fault == "wrong_owner")),
        ):
            pytest.fail("Invalid descriptor admitted")
