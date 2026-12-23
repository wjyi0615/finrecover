"""Issue only from the trusted producer's live, confirmed backup."""

import base64
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from finrecover.artifact import MAX_ARCHIVE_BYTES, _verified_archive, checked_copy, strict_json
from finrecover.backup import private_directory, tool_environment
from finrecover.observations import PROFILE, valid_source
from finrecover.process import OperationError, run_tool
from finrecover.provenance import NAMESPACE, _verify_receipt, check_coverage, producer_archive

POLICY_ERROR = "Current producer enrollment could not be confirmed."


def _require(condition):
    if not condition:
        raise OperationError(POLICY_ERROR)


def _public_key(value):
    _require(isinstance(value, str) and value.startswith("ssh-ed25519 "))
    encoded = value.removeprefix("ssh-ed25519 ")
    try:
        wire = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise OperationError(POLICY_ERROR) from None
    _require(len(wire) == 51 and wire.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20"))
    _require(base64.b64encode(wire).decode() == encoded)
    return value


def current_policy(raw, service):
    """Parse an independently provisioned, current public policy snapshot."""
    _require(isinstance(raw, bytes) and 0 < len(raw) <= 65536)
    policy = strict_json(raw)
    _require(
        isinstance(policy, dict)
        and policy.keys()
        == {
            "service",
            "profile",
            "source",
            "valid_from",
            "expires_at",
            "public_key",
            "revoked_keys",
        }
    )
    _require(re.fullmatch("[a-z][a-z0-9_-]{0,62}", service) and policy["service"] == service)
    _require(policy["profile"] == PROFILE and valid_source(policy["source"]))
    start, end = policy["valid_from"], policy["expires_at"]
    _require(
        type(start) is int and type(end) is int and start <= time.time() < end <= start + 86400
    )
    key = _public_key(policy["public_key"])
    _require(isinstance(policy["revoked_keys"], list))
    revoked = [_public_key(item) for item in policy["revoked_keys"]]
    _require(key not in revoked)
    return {
        "source": policy["source"],
        "profile": PROFILE,
        "allowed_signers": f"backup/{service} {key}\n".encode(),
        "revoked_keys": b"".join((item + "\n").encode() for item in revoked),
    }


def _private_file(info):
    _require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o077
        and info.st_nlink == 1
        and 0 < info.st_size <= 65536
    )


def check_directory_chain(path):
    _require(path.is_absolute())
    resolved = path.resolve(strict=True)
    for parent in {path, resolved, *path.parents, *resolved.parents}:
        info = parent.lstat()
        # Permit only system-owned path aliases such as macOS /tmp.
        if stat.S_ISLNK(info.st_mode):
            _require(info.st_uid == 0)
            continue
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, os.getuid()))
        _require(not info.st_mode & 0o022 or info.st_mode & stat.S_ISVTX)


def _read_policy(path, service):
    check_directory_chain(path.parent)
    _private_file(path.lstat())
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _private_file(info)
        _require(os.path.samestat(info, path.lstat()))
        raw = stream.read(65537)
    return raw, current_policy(raw, service)


def _enrollment(home, service):
    # Only the trusted producer account and system administrator may control
    # this path. No config, repository or state file can select a signer.
    _require(home.is_absolute() and re.fullmatch("[a-z][a-z0-9_-]{0,62}", service))
    root = home / ".finrecover-producer"
    directory = root / service
    for path in (home, root, directory):
        info = path.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid())
        _require(not info.st_mode & (0o022 if path == home else 0o077))
    _private_file((directory / "signing_key").lstat())
    return directory, *_read_policy(directory / "policy.json", service)


def _issue_live(config, work, message, timeout, lock_fd):
    """Return a private bundle only after readback, signing and independent verification."""
    obj = strict_json(message)
    service, snapshot = obj["service"], obj["snapshot_id"]
    home = Path.home()
    enrollment = _enrollment(home, service)
    directory, _, policy = enrollment
    _require(obj["source"] == policy["source"] and obj["profile"] == PROFILE)
    with _verified_archive(config, service, snapshot, work, timeout, MAX_ARCHIVE_BYTES) as (
        archive,
        run,
        digest,
        _,
    ):
        _require(run == obj["run_id"] and digest == obj["archive_sha256"])
        check_coverage(archive, obj["expected"], work, timeout, lock_fd)

    env = {**tool_environment(work), "SSH_ASKPASS_REQUIRE": "never"}
    public = run_tool(
        ["ssh-keygen", "-y", "-f", "signing_key"],
        env,
        directory,
        min(timeout, 10),
        "producer key",
        lock_fd,
        output_limit=16384,
    )
    _require(b" ".join(public.split()[:2]) == policy["allowed_signers"].split(b" ", 1)[1].strip())
    _require(_enrollment(home, service) == enrollment)
    with TemporaryFile(dir=work) as stream:
        stream.write(message)
        stream.seek(0)
        signature = run_tool(
            ["ssh-keygen", "-Y", "sign", "-f", "signing_key", "-n", NAMESPACE],
            env,
            directory,
            min(timeout, 10),
            "producer signature",
            lock_fd,
            output_limit=16384,
            stdin_file=stream,
        )
    _require(signature.isascii())
    _verify_receipt(work, service, snapshot, receipt=message, signature=signature, **policy)
    _require(_enrollment(home, service) == enrollment)
    return json.dumps(
        {"receipt": message.decode("ascii"), "signature": signature.decode("ascii")},
        separators=(",", ":"),
    ).encode()


def _bundle_bytes(bundle):
    _require(isinstance(bundle, bytes) and 0 < len(bundle) <= 256 * 1024)
    pair = strict_json(bundle)
    _require(isinstance(pair, dict) and pair.keys() == {"receipt", "signature"})
    _require(all(isinstance(value, str) and value.isascii() for value in pair.values()))
    return {key: value.encode("ascii") for key, value in pair.items()}


@contextmanager
def enrolled_archive(config, service, snapshot, state, bundle, policy_path, timeout=3600):
    """Internal read-only check. The caller supplies an independent protected policy path."""
    initial = _read_policy(policy_path, service)
    with producer_archive(
        config,
        service,
        snapshot,
        state,
        **_bundle_bytes(bundle),
        timeout=timeout,
        **initial[1],
    ) as verified:
        _require(_read_policy(policy_path, service) == initial)
        yield verified


@contextmanager
def staged_archive(service, snapshot, state, bundle, policy_path, incoming, timeout=3600):
    """Authenticate an offline copy without source, signer or repository credentials."""
    private_directory(state)
    initial = _read_policy(policy_path, service)
    with authenticated_copy(service, snapshot, state, bundle, initial[1], incoming) as (
        archive,
        signed,
        work,
    ):
        check_coverage(archive, signed["expected"], work, timeout)
        _require(_read_policy(policy_path, service) == initial)
        yield archive, signed


@contextmanager
def authenticated_copy(service, snapshot, state, bundle, policy, incoming):
    """Verify provenance and bytes before giving a separate account parser access."""
    with TemporaryDirectory(dir=state, prefix="stage-") as directory:
        work = Path(directory).absolute()
        signed = _verify_receipt(work, service, snapshot, **_bundle_bytes(bundle), **policy)
        info = os.fstat(incoming.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_ARCHIVE_BYTES:
            raise OperationError("Expected a bounded regular archive file.")

        def copy(write):
            while chunk := incoming.read(65536):
                write(chunk)

        with checked_copy(work, info.st_size, signed["archive_sha256"], copy) as archive:
            yield archive, signed, work
