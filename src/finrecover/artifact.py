"""Phase 3.2. Verify bytes in a trusted Restic repository before any DB access."""

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import BinaryIO

from finrecover.backup import private_directory, restic_environment
from finrecover.config import Config, ConfigError
from finrecover.fingerprint import valid_fingerprint
from finrecover.process import OperationError, run_tool

MAX_ARCHIVE_BYTES = 32 * 1024**3
MAX_MANIFEST_BYTES = 1024 * 1024


def strict_json(raw: bytes):
    def unique(pairs):
        obj = dict(pairs)
        if len(pairs) != len(obj):
            raise ValueError
        return obj

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise OperationError("Invalid or ambiguous repository metadata.") from None


def read_manifest(raw: bytes, service: str, run: str, size: int) -> tuple[str, dict | None]:
    fields = {
        "format_version",
        "service",
        "run_id",
        "archive_bytes",
        "archive_sha256",
        "started_at",
        "dump_completed_at",
        "recovery_point",
    }
    obj = strict_json(raw)
    fingerprint = None
    try:
        if not isinstance(obj, dict) or type(obj.get("format_version")) is not int:
            raise ValueError
        # Version 2 adds the fingerprint. Version 1 backups remain readable.
        if obj["format_version"] == 2:
            fingerprint = obj.pop("fingerprint", None)
            if not valid_fingerprint(fingerprint):
                raise ValueError
        elif obj["format_version"] != 1:
            raise ValueError
        if (
            obj.keys() != fields
            or obj["service"] != service
            or obj["run_id"] != run
            or type(obj["archive_bytes"]) is not int
            or obj["archive_bytes"] != size
            or obj["recovery_point"] is not None
            or not isinstance(obj["archive_sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", obj["archive_sha256"])
        ):
            raise ValueError
        for key in ("started_at", "dump_completed_at"):
            if datetime.fromisoformat(obj[key]).utcoffset() != UTC.utcoffset(None):
                raise ValueError
    except (ValueError, TypeError):
        raise OperationError("Manifest is invalid or does not match this snapshot.") from None
    return obj["archive_sha256"], fingerprint


@contextmanager
def verified_archive(
    config: Config,
    service: str,
    snapshot: str,
    state: Path,
    timeout: float = 3600,
    *,
    max_bytes: int = MAX_ARCHIVE_BYTES,
) -> Iterator[BinaryIO]:
    """Yield a rewound private file descriptor only after confirmed size, format and digest."""
    with _verified_archive(config, service, snapshot, state, timeout, max_bytes) as (
        archive,
        *_,
    ):
        yield archive


@contextmanager
def _verified_archive(
    config: Config, service: str, snapshot: str, state: Path, timeout: float, max_bytes: int
) -> Iterator[tuple[BinaryIO, str, str, dict | None]]:
    if not re.fullmatch("[a-f0-9]{64}", snapshot):
        raise ConfigError(["A full lowercase 64-hex snapshot ID is required."])
    if not any(item.name == service for item in config.services):
        raise ConfigError(["Unknown service."])
    private_directory(state)
    with TemporaryDirectory(dir=state, prefix="artifact-") as directory:
        work = Path(directory).absolute()
        env = restic_environment(config, work)
        cmd = ["restic", "--no-cache"]
        records = strict_json(
            run_tool([*cmd, "--json", "snapshots", snapshot], env, work, timeout, "snapshot lookup")
        )
        if (
            not isinstance(records, list)
            or len(records) != 1
            or not isinstance(records[0], dict)
            or records[0].get("id") != snapshot
        ):
            raise OperationError("Exact snapshot identity could not be confirmed.")
        tags = records[0].get("tags")
        if (
            not isinstance(tags, list)
            or len(tags) != 3
            or "finrecover" not in tags
            or f"service:{service}" not in tags
        ):
            raise OperationError("Snapshot does not belong to the selected service.")
        runs = [t[4:] for t in tags if isinstance(t, str) and re.fullmatch("run:[0-9a-f]{32}", t)]
        if len(runs) != 1:
            raise OperationError("Snapshot run tag is missing or invalid.")

        listing = run_tool(
            [*cmd, "--json", "ls", snapshot], env, work, timeout, "snapshot inventory"
        )
        sizes = {}
        for index, line in enumerate(listing.splitlines()):
            node = strict_json(line)
            if not isinstance(node, dict):
                raise OperationError("Invalid snapshot inventory.")
            if index == 0:
                if node.get("struct_type") != "snapshot" or node.get("id") != snapshot:
                    raise OperationError("Snapshot inventory identity mismatch.")
                continue
            path = node.get("path")
            if (
                node.get("struct_type") != "node"
                or node.get("type") != "file"
                or path not in ("/manifest.json", "/database.dump")
                or path in sizes
                or type(node.get("size")) is not int
                or node["size"] <= 0
            ):
                raise OperationError("Unexpected snapshot entry.")
            sizes[path] = node["size"]
        size = sizes.get("/database.dump", 0)
        if not (
            0 < size <= min(max_bytes, MAX_ARCHIVE_BYTES)
            and 0 < sizes.get("/manifest.json", 0) <= MAX_MANIFEST_BYTES
        ):
            raise OperationError("Missing file or snapshot size exceeds policy.")
        raw = run_tool(
            [*cmd, "dump", snapshot, "/manifest.json"],
            env,
            work,
            timeout,
            "manifest download",
            output_limit=MAX_MANIFEST_BYTES,
        )
        if len(raw) != sizes["/manifest.json"]:
            raise OperationError("Manifest size mismatch.")
        expected, fingerprint = read_manifest(raw, service, runs[0], size)

        def download(write):
            run_tool(
                [*cmd, "dump", snapshot, "/database.dump"],
                env,
                work,
                timeout,
                "archive download",
                stdout_chunk=write,
            )

        with checked_copy(work, size, expected, download) as archive:
            yield archive, runs[0], expected, fingerprint


@contextmanager
def checked_copy(work, size, expected, download):
    """Keep only a read-only descriptor to the exact bytes checked."""
    with NamedTemporaryFile(dir=work, delete=False) as writer, open(writer.name, "rb") as archive:
        if not os.path.samestat(os.fstat(writer.fileno()), os.fstat(archive.fileno())):
            raise OperationError("Archive file identity changed.")
        os.unlink(writer.name)
        digest = hashlib.sha256()

        def write(chunk: bytes) -> None:
            if writer.tell() + len(chunk) > size:
                raise OperationError("Archive exceeds declared size.")
            writer.write(chunk)
            digest.update(chunk)

        download(write)
        if writer.tell() != size or digest.hexdigest() != expected:
            raise OperationError("Archive size or SHA-256 mismatch.")
        writer.close()
        # Positional read keeps both Python and child-process stdin at byte zero.
        if os.pread(archive.fileno(), 5, 0) != b"PGDMP":
            raise OperationError("Expected a PostgreSQL custom archive.")
        yield archive
