"""Restore a backup into a disposable container and compare it with its fingerprint."""

import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from finrecover.artifact import MAX_ARCHIVE_BYTES, _verified_archive
from finrecover.backup import list_snapshots, service_lock, tool_environment
from finrecover.config import Config, ConfigError, Service
from finrecover.fingerprint import capture
from finrecover.history import History, open_history
from finrecover.process import OperationError, ToolTimeout, run_tool
from finrecover.sandbox import sandbox

VERIFIED = "VERIFIED"
FAILED = "FAILED"
RESTORED_ONLY = "RESTORED_ONLY"
UNSUPPORTED = "UNSUPPORTED"
MAX_DIFFERENCES = 20


def select_snapshot(config, service, state, timeout, requested: str | None) -> dict:
    if requested is not None and not re.fullmatch("[0-9a-f]{8,64}", requested):
        raise ConfigError(["Snapshot IDs have 8 to 64 lowercase hexadecimal characters."])
    snapshots = list_snapshots(config, service, state, timeout)
    if requested is not None:
        snapshots = [item for item in snapshots if item["snapshot_id"].startswith(requested)]
        if len(snapshots) > 1:
            raise OperationError("Ambiguous snapshot ID. Use more characters.")
    if not snapshots:
        raise OperationError("No matching snapshot for this service.")
    return max(snapshots, key=lambda item: item["snapshot_time"])


def read_contents(raw: bytes) -> tuple[int, set[str], bool]:
    """Read the major version, extensions and policies from pg_restore --list."""
    text = raw.decode("utf-8", "replace")
    # A newer pg_dump writes archives and settings that an older server rejects.
    versions = re.findall(r"^; +Dumped (?:from database|by pg_dump) version: (\d+)", text, re.M)
    if len(versions) != 2:
        raise OperationError("Cannot read the PostgreSQL version of this archive.")
    entries = re.findall(r"^\d+; \d+ \d+ (EXTENSION|POLICY) - (\S+)", text, re.M)
    extensions = {name for kind, name in entries if kind == "EXTENSION"}
    policies = re.search(r"^\d+; \d+ \d+ POLICY ", text, re.M) is not None
    return max(map(int, versions)), extensions, policies


def compare(expected: dict, observed: dict) -> list[str]:
    differences = []
    before = {(row[0], row[1]): row[2:] for row in expected["tables"]}
    after = {(row[0], row[1]): row[2:] for row in observed["tables"]}
    for key in sorted(before.keys() | after.keys()):
        name = ".".join(key)
        if key not in after:
            differences.append(f"table {name}: missing after restore")
        elif key not in before:
            differences.append(f"table {name}: not present in the backup record")
        elif before[key][0] != after[key][0]:
            differences.append(
                f"table {name}: {before[key][0]} rows expected, {after[key][0]} found"
            )
        elif before[key][1] != after[key][1]:
            differences.append(f"table {name}: row contents differ")
    for kind in sorted(expected["schema"].keys() | observed["schema"].keys()):
        if expected["schema"].get(kind) != observed["schema"].get(kind):
            differences.append(f"schema {kind}: differ")
    for field in ("encoding", "extensions", "large_objects"):
        if expected[field] != observed[field]:
            differences.append(f"{field.replace('_', ' ')}: differ")
    return differences


@contextmanager
def recorded(jobs: History, job_id: str):
    """Close an unfinished job honestly if the block raises."""
    try:
        yield
    except KeyboardInterrupt:
        jobs.finish_recovery(job_id, "failed", failure_code="cancelled")
        raise
    except ToolTimeout:
        jobs.finish_recovery(job_id, "failed", failure_code="timeout")
        raise
    except (OperationError, OSError):
        jobs.finish_recovery(job_id, "indeterminate", failure_code="outcome_unknown")
        raise


def verify_backup(
    config: Config, service: Service, state: Path, timeout: float, snapshot: str | None = None
) -> dict:
    """The restore target is always created here. Callers cannot supply one."""
    state = state.absolute()
    with (
        open_history(state) as jobs,
        # Separate from the backup lock: a long check must not block scheduled backups.
        service_lock(state, service.name, "recovery") as (directory, lock_fd),
    ):
        jobs.migrate_recovery()
        jobs.abandon_recovery(service.name)
        chosen = select_snapshot(config, service, state, timeout, snapshot)
        with _verified_archive(
            config, service.name, chosen["snapshot_id"], state, timeout, MAX_ARCHIVE_BYTES
        ) as (archive, run_id, digest, expected):
            return _restore_and_compare(
                jobs, directory, archive, expected, timeout, lock_fd, run_id, digest, chosen
            )


def _restore_and_compare(
    jobs, directory, archive, expected, timeout, lock_fd, run_id, digest, chosen
) -> dict:
    from tempfile import TemporaryDirectory

    restore_id = uuid.uuid4().hex
    result = {**chosen, "run_id": run_id, "differences": []}
    with TemporaryDirectory(dir=directory, prefix="verify-") as temporary:
        work = Path(temporary)
        listing = run_tool(
            ["pg_restore", "--list"],
            tool_environment(work),
            work,
            timeout,
            "archive listing",
            lock_fd,
            stdin_file=archive,
        )
        # The child shares this descriptor's offset.
        os.lseek(archive.fileno(), 0, os.SEEK_SET)
        major, extensions, policies = read_contents(listing)
        result["postgres_major"] = major
        with sandbox(major, directory, work, timeout, lock_fd) as target:
            result["image_id"] = target.image
            available = target.run(
                "extension check", "psql", "-XAtqc", "SELECT name FROM pg_available_extensions"
            )
            missing = sorted(extensions - set(available.decode("utf-8", "replace").split()))
            if missing:
                reason = f"The postgres:{major} image lacks extensions: {', '.join(missing)}."
                return {**result, "outcome": UNSUPPORTED, "message": reason}

            started = time.monotonic_ns()
            jobs.start_restore(
                chosen["service"],
                restore_id,
                run_id,
                chosen["snapshot_id"],
                digest,
                target.container,
            )
            result["restore_id"] = restore_id
            with recorded(jobs, restore_id):
                encoding = expected["encoding"] if expected else "UTF8"
                locale = "C.UTF-8" if encoding == "UTF8" else "C"
                options = ("-T", "template0", "-E", encoding, "--locale", locale, "restored")
                target.run("sandbox database", "createdb", *options)
                loading = time.monotonic_ns()
                try:
                    target.run(
                        "restore",
                        "pg_restore",
                        "--single-transaction",
                        "--exit-on-error",
                        "--no-owner",
                        "--no-privileges",
                        "--no-subscriptions",
                        "--dbname=restored",
                        stdin_file=archive,
                    )
                    loaded = True
                except ToolTimeout:
                    raise
                except OperationError:
                    if not target.alive():
                        raise OperationError(
                            "The disposable container stopped during restore. The backup was not "
                            "judged. Check Docker memory and disk space."
                        ) from None
                    loaded = False
                finished = time.monotonic_ns()
            if not loaded:
                jobs.finish_recovery(restore_id, "failed", failure_code="tool_failed")
                if policies:
                    reason = "Restore failed. Row security policies may name roles not in a backup."
                    return {**result, "outcome": UNSUPPORTED, "message": reason}
                reason = (
                    "PostgreSQL rejected the backup. Reproduce with pg_restore on a scratch server "
                    "for details. Missing roles or locales and a full disk can also cause this."
                )
                return {**result, "outcome": FAILED, "message": reason}
            jobs.finish_recovery(
                restore_id,
                "restored_pending_verification",
                database_restore_ns=finished - loading,
                restore_total_ns=finished - started,
            )
            result["restore_seconds"] = round((finished - loading) / 1e9, 3)
            if expected is None:
                reason = "This backup has no fingerprint, so its contents could not be compared."
                return {**result, "outcome": RESTORED_ONLY, "message": reason}

            check = jobs.start_verify(restore_id, target.container)
            with recorded(jobs, check):
                command = target.command("psql", "-d", "restored")
                with capture(target.env, work, timeout, lock_fd, command) as captured:
                    if captured is None:
                        raise OperationError("Cannot read the restored database.")
                    observed = captured[1]
            elapsed = time.monotonic_ns() - finished
            differences = compare(expected, observed)
            if differences:
                jobs.finish_recovery(check, "failed", failure_code="mismatch")
                result["differences"] = differences[:MAX_DIFFERENCES]
                reason = f"{len(differences)} differences from the backup record."
                return {**result, "outcome": FAILED, "message": reason}
            jobs.finish_recovery(check, "verified", verification_ns=elapsed)
            return {
                **result,
                "outcome": VERIFIED,
                "tables": len(observed["tables"]),
                "rows": sum(row[2] for row in observed["tables"]),
                "verification_seconds": round(elapsed / 1e9, 3),
            }
