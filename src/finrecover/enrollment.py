"""Linux closed trial. Only the administrator supplies trust and account bindings."""

import fcntl
import hashlib
import json
import os
import pwd
import re
import socket
import stat
import struct
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from finrecover.artifact import MAX_ARCHIVE_BYTES, strict_json
from finrecover.issuance import current_policy
from finrecover.process import OperationError
from finrecover.provenance import check_coverage

STATE = Path("/var/lib/finrecover")
SOCKET = Path("/run/finrecover-worker/inspect")
REGISTRATION = Path("/etc/finrecover/recovery.json")
MAX_PACKET = 96 * 1024


def require(ok):
    if not ok:
        raise OperationError("Recovery enrollment or worker identity could not be confirmed.")


def _admin_file(path, limit):
    require(path.is_absolute())
    for parent in path.parents:
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1)
        require(not info.st_mode & 0o022 and 0 < info.st_size <= limit)
        raw = stream.read(limit + 1)
        require(len(raw) == info.st_size and os.path.samestat(info, path.lstat()))
        return raw


def _validate(host, machine, boot, now):
    require(
        isinstance(host, dict)
        and host.keys()
        == {
            "environment",
            "machine_id",
            "boot_id",
            "authority",
            "worker",
            "valid_from",
            "expires_at",
            "producer",
        }
    )
    require(
        isinstance(host["environment"], str)
        and re.fullmatch("[a-z][a-z0-9_-]{0,62}", host["environment"])
    )
    require(
        re.fullmatch("[0-9a-f]{32}", machine) and int(machine, 16) and host["machine_id"] == machine
    )
    require(
        re.fullmatch("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot) and host["boot_id"] == boot
    )
    start, end = host["valid_from"], host["expires_at"]
    require(type(start) is int and type(end) is int and start <= now < end <= start + 86400)
    for role in ("authority", "worker"):
        account = host[role]
        require(isinstance(account, dict) and account.keys() == {"uid", "gid"})
        require(all(type(n) is int and 0 < n < 2**31 for n in account.values()))
    require(all(host["authority"][k] != host["worker"][k] for k in ("uid", "gid")))
    require(isinstance(host["producer"], dict))


def _enrolled(role, service, selector):
    try:
        return _load(role, service, selector)
    except (OSError, UnicodeError):
        raise OperationError("Protected recovery registration is unavailable.") from None


def _load(role, service, selector):
    require(sys.platform == "linux" and {name for _, name in socket.if_nameindex()} == {"lo"})
    raw = _admin_file(REGISTRATION, 96 * 1024)
    host = strict_json(raw)
    machine = _admin_file(Path("/etc/machine-id"), 64).decode("ascii").strip()
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    _validate(host, machine, boot, time.time())
    require(host["environment"] == selector)
    for name in ("authority", "worker"):
        account = host[name]
        try:
            require(pwd.getpwuid(account["uid"]).pw_gid == account["gid"])
        except KeyError:
            raise OperationError("Unknown recovery account.") from None
    uid, gid = host[role]["uid"], host[role]["gid"]
    require(os.getresuid() == (uid,) * 3 and os.getresgid() == (gid,) * 3)
    require(set(os.getgroups()) <= {gid})
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    require(status.get("NoNewPrivs", "").strip() == "1")
    for key in ("CapInh", "CapPrm", "CapEff", "CapAmb", "CapBnd"):
        require(status.get(key, "").strip() == "0000000000000000")
    policy = current_policy(json.dumps(host["producer"]).encode(), service)
    return host, policy, hashlib.sha256(raw).hexdigest()


def authority_check(service, selector):
    return _enrolled("authority", service, selector)


def _peer(channel, account):
    # PID values can differ across namespaces. Linux supplies the connecting
    # process credentials on this particular socket, including its primary GID.
    _, uid, gid = struct.unpack("3i", channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    require(account == {"uid": uid, "gid": gid})


def worker_check(archive, signed, binding, selector, worker):
    message = json.dumps(
        {"expected": signed["expected"], "sha256": signed["archive_sha256"]}, separators=(",", ":")
    ).encode()
    require(len(message) <= MAX_PACKET)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
            channel.settimeout(60)
            channel.connect(str(SOCKET))
            _peer(channel, worker)
            require(channel.recv(65) == binding.encode())
            require(authority_check(signed["service"], selector)[2] == binding)
            require(socket.send_fds(channel, [message], [archive.fileno()]) == len(message))
            require(channel.recv(65) == signed["archive_sha256"].encode())
            archive.seek(0)
    except OSError:
        raise OperationError("Recovery worker unavailable or interrupted.") from None


@contextmanager
def inspected_archive(channel, owner):
    """Keep the inspected descriptor open only for the caller's bounded operation."""
    packet, fds, flags, _ = socket.recv_fds(channel, MAX_PACKET, 1)
    try:
        require(len(fds) == 1 and not flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC))
        fd = fds[0]
        os.set_inheritable(fd, False)
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 0)
        require(info.st_uid == owner and not info.st_mode & 0o077)
        require(0 < info.st_size <= MAX_ARCHIVE_BYTES)
        require(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY)
        request = strict_json(packet)
        require(isinstance(request, dict) and request.keys() == {"sha256", "expected"})
        with (
            os.fdopen(fd, "rb", closefd=False) as archive,
            tempfile.TemporaryDirectory(dir="/tmp") as tmp,
        ):
            archive.seek(0)
            digest = hashlib.file_digest(archive, "sha256").hexdigest()
            require(digest == request["sha256"])
            archive.seek(0)
            check_coverage(archive, request["expected"], Path(tmp), 30)
            archive.seek(0)
            yield archive, digest
    finally:
        for fd in fds:
            os.close(fd)


def inspect_once(service, selector):
    """Run under the independently launched worker UID. Never connect to a DB."""
    host, _, binding = _enrolled("worker", service, selector)
    info = SOCKET.parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.settimeout(60)
        listener.bind(str(SOCKET))
        try:
            # Different primary groups need connect permission. Authenticate
            # both peers before transferring the single read-only descriptor.
            SOCKET.chmod(0o622)
            listener.listen(1)
            channel, _ = listener.accept()
            with channel:
                channel.settimeout(60)
                _peer(channel, host["authority"])
                require(_enrolled("worker", service, selector)[2] == binding)
                channel.sendall(binding.encode())
                with inspected_archive(channel, host["authority"]["uid"]) as (_, digest):
                    require(_enrolled("worker", service, selector)[2] == binding)
                    channel.sendall(digest.encode())
        finally:
            SOCKET.unlink()
