"""Verify detached producer evidence. This confers no database write authority."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

from finrecover.artifact import MAX_ARCHIVE_BYTES, _verified_archive, strict_json
from finrecover.backup import private_directory, tool_environment
from finrecover.config import Config
from finrecover.observations import MAX_RECEIPT_BYTES, PROFILE, expected_schema, valid_source
from finrecover.process import OperationError, run_tool
from finrecover.profile import inspect_archive

NAMESPACE = "finrecover-backup-receipt-v1"


def _verify_receipt(
    work: Path,
    service: str,
    snapshot: str,
    source: dict,
    profile: str,
    receipt: bytes,
    signature: bytes,
    allowed_signers: bytes,
    revoked_keys: bytes,
) -> dict:
    # Policy bytes come from an independent authority, never from the archive.
    if not (
        isinstance(receipt, bytes)
        and 0 < len(receipt) <= MAX_RECEIPT_BYTES
        and isinstance(signature, bytes)
        and 0 < len(signature) <= 16384
        and isinstance(allowed_signers, bytes)
        and 0 < len(allowed_signers) <= 1048576
        and isinstance(revoked_keys, bytes)
        and len(revoked_keys) <= 1048576
        and re.fullmatch("[a-z][a-z0-9_-]{0,62}", service)
    ):
        raise OperationError("Missing or invalid producer evidence or policy.")
    obj = strict_json(receipt)
    try:
        canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise OperationError("Invalid producer receipt.") from None
    if not (
        canonical == receipt
        and isinstance(obj, dict)
        and obj.keys()
        == {"service", "snapshot_id", "run_id", "archive_sha256", "source", "profile", "expected"}
        and all(
            isinstance(obj[key], str) and re.fullmatch(f"[a-f0-9]{{{size}}}", obj[key])
            for key, size in (("snapshot_id", 64), ("run_id", 32), ("archive_sha256", 64))
        )
        and obj["service"] == service
        and obj["snapshot_id"] == snapshot
        and isinstance(profile, str)
        and re.fullmatch("[a-z][a-z0-9_-]{0,62}", profile)
        and obj["profile"] == profile
        and valid_source(obj["source"])
        and valid_source(source)
        and obj["source"] == source
        and isinstance(obj["expected"], dict)
        and obj["expected"]
    ):
        raise OperationError("Producer receipt does not match the requested source or policy.")
    try:
        for name, data in (
            ("message", receipt),
            ("signature", signature),
            ("allowed", allowed_signers),
            ("revoked", revoked_keys),
        ):
            path = work / name
            path.touch(mode=0o600, exist_ok=False)
            path.write_bytes(data)
        with (work / "message").open("rb") as message:
            run_tool(
                [
                    "ssh-keygen",
                    "-Y",
                    "verify",
                    "-I",
                    f"backup/{service}",
                    "-n",
                    NAMESPACE,
                    "-f",
                    "allowed",
                    "-r",
                    "revoked",
                    "-s",
                    "signature",
                ],
                tool_environment(work),
                work,
                10,
                "producer verification",
                stdin_file=message,
            )
    except (OSError, OperationError):
        raise OperationError("Producer signature or trust policy could not be verified.") from None
    return obj


@contextmanager
def producer_archive(
    config: Config,
    service: str,
    snapshot: str,
    state: Path,
    *,
    source: dict,
    profile: str,
    receipt: bytes,
    signature: bytes,
    allowed_signers: bytes,
    revoked_keys: bytes,
    timeout: float = 3600,
) -> Iterator[tuple[BinaryIO, dict]]:
    """Bind external producer policy to verified bytes. Expectations remain profile-specific."""
    private_directory(state)
    with TemporaryDirectory(dir=state, prefix="receipt-") as directory:
        signed = _verify_receipt(
            Path(directory).absolute(),
            service,
            snapshot,
            source,
            profile,
            receipt,
            signature,
            allowed_signers,
            revoked_keys,
        )
    with _verified_archive(config, service, snapshot, state, timeout, MAX_ARCHIVE_BYTES) as (
        archive,
        run,
        digest,
        _,
    ):
        if signed["run_id"] != run or signed["archive_sha256"] != digest:
            raise OperationError("Producer receipt does not match the verified archive.")
        if profile == PROFILE:
            with TemporaryDirectory(dir=state, prefix="coverage-") as directory:
                check_coverage(archive, signed["expected"], Path(directory).absolute(), timeout)
        yield archive, signed["expected"]


def check_coverage(archive, expected, work, timeout, lock_fd=None):
    tables = expected_schema(expected)
    counts = inspect_archive(
        tables, tool_environment(work), work, timeout, lock_fd, archive=archive
    )
    if counts != {name: table["row_count"] for name, table in expected.items()}:
        raise OperationError("Receipt coverage differs from the archive.")
    archive.seek(0)
