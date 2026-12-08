"""One-use requests for the synthetic guest only. No caller SQL or database route."""

import json
import pwd
import socket
import sys
import time
from contextlib import contextmanager

from finrecover.artifact import strict_json
from finrecover.enrollment import _peer
from finrecover.process import OperationError

CASES = (
    "handoff",
    "sealed",
    "expired",
    "lost_owner",
    "substituted",
    "changed_attempt",
    "changed_rows",
    "busy_history",
)
LIMIT = 1024


def identity(name):
    entry = pwd.getpwnam(name)
    return {"uid": entry.pw_uid, "gid": entry.pw_gid}


@contextmanager
def verifier_request(root, cluster, channel, ticket, report):
    path = root / "check"
    deadline = min(cluster.deadline, time.monotonic() + (3 if root.name == "expired" else 45))
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(path))
        try:
            path.chmod(0o622)
            listener.listen(1)
            if time.monotonic() >= deadline:
                raise TimeoutError("Sealed request expired before handoff.")
            channel.sendall(json.dumps(report, sort_keys=True).encode())
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Sealed request expired.")
                listener.settimeout(remaining)
                try:
                    peer, _ = listener.accept()
                except TimeoutError:
                    if root.name == "expired":
                        sys.exit(74)
                    raise
                with peer:
                    peer.settimeout(min(3, remaining))
                    packet = peer.recv(LIMIT + 1)
                    try:
                        _peer(peer, identity("frreader"))
                    except OperationError:
                        peer.sendall(b"denied")
                        continue
                    if packet != ticket:
                        peer.sendall(b"denied")
                        continue
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Late verification request.")
                    path.unlink()
                    listener.close()
                    yield peer
                    return
        finally:
            path.unlink(missing_ok=True)


def request(root):
    packet = sys.stdin.buffer.read(LIMIT + 1)
    if not 0 < len(packet) <= LIMIT:
        raise ValueError("Invalid guest request.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as peer:
        peer.settimeout(300)
        try:
            peer.connect(str(root / "check"))
        except (FileNotFoundError, ConnectionRefusedError):
            sys.exit(76)
        _peer(peer, identity("postgres"))
        peer.sendall(packet)
        result = peer.recv(LIMIT + 1)
        if result == b"denied":
            sys.exit(75)
        if not result:
            sys.exit(77)  # Authority closed without confirming verification.
        if len(result) > LIMIT:
            raise RuntimeError("Oversized verification outcome.")
        report = strict_json(result)
        elapsed = report.get("verification_ns") if isinstance(report, dict) else None
        if (
            type(elapsed) is not int
            or elapsed <= 0
            or report != dict(strict_json(packet), status="verified", verification_ns=elapsed)
        ):
            raise RuntimeError("Verification outcome unknown.")
        print(f"FINRECOVER_VERIFY_NS {elapsed}", flush=True)
