"""PostgreSQL custom archives and explicitly provisioned Restic repositories."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from finrecover.config import Config, ConfigError, Service
from finrecover.fingerprint import capture
from finrecover.history import History, HistoryError, open_history
from finrecover.observations import MAX_RECEIPT_BYTES, PROFILE
from finrecover.process import OperationError, ToolTimeout, run_tool
from finrecover.profile import checked_dump


def required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip() or "\0" in value:
        raise ConfigError(["Required operation environment reference is missing or invalid."])
    return value


def tool_environment(work: Path) -> dict[str, str]:
    return {
        "PATH": os.defpath if "PATH" not in os.environ else os.environ["PATH"],
        "LANG": "C",
        "LC_ALL": "C",
        "HOME": str(work),
        "TMPDIR": str(work),
    }


def postgres_environment(connection: str, work: Path) -> dict[str, str]:
    """Support explicit TCP PostgreSQL URIs; never pass a DSN through argv."""
    try:
        uri = urlsplit(connection)
        query = parse_qs(uri.query, strict_parsing=True, keep_blank_values=True)
        host, port = uri.hostname, uri.port or 5432
        user, password, database = (
            unquote(uri.username or ""),
            unquote(uri.password or ""),
            unquote(uri.path[1:]),
        )
        sslmode = query.get("sslmode", ["prefer"])
        if (
            uri.scheme not in {"postgresql", "postgres"}
            or not host
            or uri.fragment
            or set(query) - {"sslmode"}
            or len(sslmode) != 1
            or sslmode[0] not in {"disable", "prefer", "require", "verify-ca", "verify-full"}
            or not user
            or not password
            or not re.fullmatch(r"[A-Za-z0-9_.-]+", database)
            or any(c in host + user + password for c in "\r\n\0")
        ):
            raise ValueError
    except ValueError:
        raise ConfigError(
            ["Invalid PostgreSQL URI; use TCP host, user, password, database and optional sslmode."]
        ) from None

    def escape(value: str) -> str:
        return value.replace("\\", "\\\\").replace(":", "\\:")

    passfile = work / "pgpass"
    with open(passfile, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
        stream.write(
            ":".join(escape(v) for v in (host, str(port), database, user, password)) + "\n"
        )
    return {
        **tool_environment(work),
        "PGHOST": host,
        "PGPORT": str(port),
        "PGUSER": user,
        "PGDATABASE": database,
        "PGPASSFILE": str(passfile),
        "PGSSLMODE": sslmode[0],
        "PGCONNECT_TIMEOUT": "10",
        "PGSERVICEFILE": os.devnull,
    }


def restic_environment(config: Config, work: Path) -> dict[str, str]:
    repository = required_env(config.storage.repository_env)
    # No external ssh/backend commands or inherited cloud credential chain in Phase 2.
    if not (repository.startswith("/") or repository.startswith("rest:https://")):
        raise ConfigError(
            ["Restic repository must be an absolute local path or rest:https:// URL."]
        )
    return {
        **tool_environment(work),
        "RESTIC_REPOSITORY": repository,
        "RESTIC_PASSWORD": required_env(config.storage.password_env),
        "RESTIC_PROGRESS_FPS": "0",
    }


def private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise OperationError(
            "Unsafe state directory; require an owned private directory without symlinks."
        )


@contextmanager
def service_lock(state: Path, name: str, operation: str = "backup"):
    private_directory(state)
    directory = state / name
    private_directory(directory)
    path = directory / f"{operation}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise OperationError("Unsafe service lock file.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OperationError(
                f"Another {operation} for this service is still running."
            ) from None
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise OperationError("Service lock changed. Inspect local state.")
        yield directory, fd
    finally:
        # Never unlink the inode: concurrent processes must lock the same file.
        os.close(fd)


def decode_json(raw: bytes):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise OperationError(
            "Restic returned invalid structured output; success is unconfirmed."
        ) from None


def snapshot_id(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise OperationError(
            "Restic returned an invalid snapshot identifier; success is unconfirmed."
        )
    return value


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _remove_workspace(work: Path) -> None:
    # The inherited flock prevents reclamation while an orphan tool still runs.
    if work.is_symlink():
        raise OperationError("Unsafe temporary directory; manual inspection required.")
    marker = work / ".finrecover-work-v1"
    if work.exists():
        if marker.is_symlink() or not marker.is_file():
            raise OperationError("Refusing to remove an unrecognized work directory.")
        shutil.rmtree(work)


@contextmanager
def _workspace(directory: Path):
    work = directory / "work"
    _remove_workspace(work)
    work.mkdir(mode=0o700)
    try:
        (work / ".finrecover-work-v1").touch(mode=0o600, exist_ok=False)
        yield work
    finally:
        shutil.rmtree(work)


def _dump(
    service: str,
    run_id: str,
    pg_env: dict[str, str],
    work: Path,
    timeout: float,
    lock_fd: int,
    check_profile: bool,
    capture_evidence: bool,
    fingerprint: bool,
) -> tuple[dict, dict | None]:
    started = utc_now()
    archive = work / "database.dump"
    archive.touch(mode=0o600)
    command = ["pg_dump", "--format=custom", "--no-password", "--file=database.dump"]
    observations = None
    recorded = None
    if check_profile or capture_evidence:
        observations = checked_dump(
            command, pg_env, work, timeout, lock_fd, capture_evidence=capture_evidence
        )
    elif fingerprint:
        with capture(pg_env, work, timeout, lock_fd) as captured:
            if captured is not None:
                snapshot, recorded = captured
                command.append(f"--snapshot={snapshot}")
            run_tool(command, pg_env, work, timeout, "pg_dump", lock_fd)
    else:
        run_tool(command, pg_env, work, timeout, "pg_dump", lock_fd)
    with archive.open("rb") as stream:
        if stream.read(5) != b"PGDMP":
            raise OperationError("pg_dump did not produce a custom-format archive.")
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    size = archive.stat().st_size
    manifest = {
        "format_version": 1,
        "service": service,
        "run_id": run_id,
        "started_at": started,
        "dump_completed_at": utc_now(),
        "archive_bytes": size,
        "archive_sha256": digest,
        "recovery_point": None,
    }
    if recorded is not None:
        manifest |= {"format_version": 2, "fingerprint": recorded}
    with open(work / "manifest.json", "x", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        json.dump(manifest, stream)
    return manifest, observations


def _evidence_bytes(manifest, observations, snapshot):
    record = {
        "service": manifest["service"],
        "run_id": manifest["run_id"],
        "archive_sha256": manifest["archive_sha256"],
        "snapshot_id": snapshot,
        "profile": PROFILE,
        "source": observations["source"],
        "expected": observations["expected"],
    }
    data = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    if len(data) > MAX_RECEIPT_BYTES:
        raise OperationError("Unsigned observations exceed the 64 KiB receipt limit.")
    return data


def _publish_evidence(work, run_id, data, *, signed=False):
    # Publish a complete private file without replacing any existing entry.
    suffix = "receipt" if signed else "observations"
    staged = work / "evidence.tmp"
    with open(staged, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.link(staged, work.parent / f"{run_id}.{suffix}.json")
    directory = os.open(work.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _upload(
    service: str, run_id: str, restic_env: dict[str, str], work: Path, timeout: float, lock_fd: int
) -> str:
    raw = run_tool(
        [
            "restic",
            "--no-cache",
            "--json",
            "backup",
            "--host",
            "finrecover",
            "--tag",
            "finrecover",
            "--tag",
            f"service:{service}",
            "--tag",
            f"run:{run_id}",
            "--",
            "database.dump",
            "manifest.json",
        ],
        restic_env,
        work,
        timeout,
        "restic backup",
        lock_fd,
    )
    events = [decode_json(line) for line in raw.splitlines() if line.strip()]
    if (
        not events
        or not isinstance(events[-1], dict)
        or events[-1].get("message_type") != "summary"
        or any(not isinstance(e, dict) or e.get("message_type") == "error" for e in events)
    ):
        raise OperationError(
            "Restic backup summary missing or reports errors; success is unconfirmed."
        )
    reported = events[-1].get("snapshot_id")
    if not isinstance(reported, str) or not re.fullmatch(r"(?:[a-f0-9]{8}|[a-f0-9]{64})", reported):
        raise OperationError(
            "Restic returned an invalid snapshot identifier; success is unconfirmed."
        )
    # Restic 0.14 summaries use short IDs. Confirm full identity using this run's tags.
    tags = ["finrecover", f"service:{service}", f"run:{run_id}"]
    confirmed = decode_json(
        run_tool(
            ["restic", "--no-cache", "--json", "snapshots", "--tag", ",".join(tags)],
            restic_env,
            work,
            timeout,
            "restic confirmation",
            lock_fd,
        )
    )
    if (
        not isinstance(confirmed, list)
        or len(confirmed) != 1
        or not isinstance(confirmed[0], dict)
        or not isinstance(confirmed[0].get("tags"), list)
        or len(confirmed[0]["tags"]) != len(tags)
        or not all(tag in confirmed[0]["tags"] for tag in tags)
    ):
        raise OperationError("Restic snapshot confirmation failed; success is unconfirmed.")
    identifier = snapshot_id(confirmed[0].get("id"))
    if not identifier.startswith(reported):
        raise OperationError("Restic snapshot identity mismatch; success is unconfirmed.")
    return identifier


def _failure_code(exc: BaseException, upload_started: bool) -> str:
    # Once Restic may have written, a failed response cannot establish absence.
    if upload_started:
        return "outcome_unknown"
    if isinstance(exc, KeyboardInterrupt):
        return "cancelled"
    if isinstance(exc, ToolTimeout):
        return "timeout"
    if isinstance(exc, OSError):
        return "io_error"
    return "tool_failed"


def _finish(jobs: History, run_id: str, timer: float, status: str, **metadata) -> None:
    try:
        jobs.finish(run_id, status, elapsed_ms=int((time.monotonic() - timer) * 1000), **metadata)
    except (HistoryError, KeyboardInterrupt):
        # A commit may already have landed. Never attempt a second terminal update.
        raise OperationError(
            f"Job {run_id}: history completion is unconfirmed. "
            "Check local history and repository snapshots before retrying."
        ) from None


def _lock_record(fd: int, job_id: str) -> bytes:
    info = os.fstat(fd)
    return f"v1 {info.st_dev} {info.st_ino} {job_id}\n".encode("ascii")


def _write_record(fd: int, data: bytes) -> None:
    if os.pwrite(fd, data, 0) != len(data):
        raise OperationError("Cannot persist backup lock evidence.")
    os.fsync(fd)


def _reconcile(jobs: History, service: str, directory: Path, fd: int) -> None:
    # The caller holds the same flock that every supported worker inherits.
    # A recreated lock or a legacy row alone cannot establish worker exit.
    pending = jobs.pending_backup(service)
    if pending is None:
        return
    expected = _lock_record(fd, pending)
    evidence = os.pread(fd, len(expected) + 2, 0)
    if evidence not in (b"D" + expected, b"U" + expected):
        raise OperationError(
            f"Job {pending}: cannot establish lock continuity. "
            "Preserve local state and inspect workers and history."
        )
    uncertain = evidence.startswith(b"U")
    if uncertain:
        # Keep the warning pending if stale private files cannot be removed.
        try:
            _remove_workspace(directory / "work")
        except (OSError, OperationError):
            raise OperationError(
                f"Job {pending}: upload outcome unknown and workspace cleanup failed. "
                "Inspect private files and repository snapshots."
            ) from None
    try:
        jobs.finish(
            pending, "interrupted", failure_code="outcome_unknown" if uncertain else "interrupted"
        )
    except (HistoryError, KeyboardInterrupt):
        raise OperationError(
            f"Job {pending}: reconciliation is unconfirmed. "
            "Check history and repository snapshots before retrying."
        ) from None
    if uncertain:
        raise OperationError(
            f"Job {pending}: interrupted with unknown upload outcome. "
            "No new backup started. Check history and repository snapshots before retrying."
        )


def backup_service(
    config: Config,
    service: Service,
    state: Path,
    timeout: float,
    *,
    check_profile: bool = False,
    capture_evidence: bool = False,
    sign_receipt: bool = False,
    fingerprint: bool = True,
) -> dict:
    capture_evidence = capture_evidence or sign_receipt
    state = state.absolute()
    with open_history(state) as jobs, service_lock(state, service.name) as (directory, lock_fd):
        _reconcile(jobs, service.name, directory, lock_fd)
        upload_started = False
        confirmed = False
        try:
            with _workspace(directory) as work:
                pg_env = postgres_environment(required_env(service.connection_env), work)
                restic_env = restic_environment(config, work)
                # Publish evidence before committing running, retaining the locked inode.
                run_id = uuid.uuid4().hex
                os.ftruncate(lock_fd, 0)
                _write_record(lock_fd, b"D" + _lock_record(lock_fd, run_id))
                jobs.start(service.name, job_id=run_id)
                timer = time.monotonic()
                try:
                    manifest, observations = _dump(
                        service.name,
                        run_id,
                        pg_env,
                        work,
                        timeout,
                        lock_fd,
                        check_profile,
                        capture_evidence,
                        fingerprint,
                    )
                    if capture_evidence:
                        if not observations:
                            raise OperationError("Missing PostgreSQL observations.")
                        # Check the exact size before upload. Full snapshot IDs have fixed width.
                        _evidence_bytes(manifest, observations, "0" * 64)
                    # Change only the stage byte. A torn/truncated record cannot
                    # be mistaken for a shorter pre-upload record.
                    _write_record(lock_fd, b"U")
                    upload_started = True
                    identifier = _upload(service.name, run_id, restic_env, work, timeout, lock_fd)
                except (OperationError, OSError, KeyboardInterrupt) as exc:
                    cancelled = isinstance(exc, KeyboardInterrupt)
                    _finish(
                        jobs,
                        run_id,
                        timer,
                        "interrupted" if cancelled else "failed",
                        failure_code=_failure_code(exc, upload_started),
                    )
                    if upload_started:
                        reason = (
                            str(exc) if isinstance(exc, OperationError) else "Upload interrupted."
                        )
                        raise OperationError(
                            f"{reason} Job {run_id}: a snapshot may exist. Check before retrying."
                        ) from None
                    raise
                recorded = "fingerprint" in manifest
                result = {
                    # Table names stay in the encrypted manifest, not in CLI output.
                    **{key: manifest[key] for key in manifest if key != "fingerprint"},
                    "snapshot_id": identifier,
                    "completed_at": utc_now(),
                    "duration_seconds": round(time.monotonic() - timer, 6),
                }
                _finish(
                    jobs,
                    run_id,
                    timer,
                    "succeeded",
                    snapshot_id=identifier,
                    archive_bytes=manifest["archive_bytes"],
                    archive_sha256=manifest["archive_sha256"],
                )
                if fingerprint and not (check_profile or capture_evidence):
                    result["fingerprint"] = "recorded" if recorded else "unavailable"
                    if not recorded:
                        result["message"] = (
                            "Backup succeeded without a fingerprint. A later restore cannot be "
                            "compared with this backup. Check psql, server version 11 or newer, "
                            "a direct connection and the timeout."
                        )
                if check_profile or capture_evidence:
                    result["object_profile"] = PROFILE
                    result["recovery_authorized"] = False
                confirmed = True
                if sign_receipt:
                    # Only this live capture may enter issuance. Never load saved observations.
                    from finrecover.issuance import _issue_live

                    result["backup"] = "succeeded"
                    try:
                        message = _evidence_bytes(manifest, observations, identifier)
                        bundle = _issue_live(config, work, message, timeout, lock_fd)
                        _publish_evidence(work, run_id, bundle, signed=True)
                    except (OperationError, OSError, KeyboardInterrupt) as exc:
                        result["evidence"] = "unconfirmed"
                        result["message"] = (
                            "Backup succeeded. Treat it as backup-only. Check enrollment, "
                            "repository readback and private publication before retrying."
                        )
                        if isinstance(exc, OperationError):
                            result["message"] += " " + str(exc)
                    else:
                        result["evidence"] = "signed"
                elif capture_evidence:
                    try:
                        _publish_evidence(
                            work, run_id, _evidence_bytes(manifest, observations, identifier)
                        )
                    except (OSError, KeyboardInterrupt):
                        raise OperationError(
                            f"Backup {run_id} succeeded. Unsigned evidence publication "
                            "is unconfirmed. Inspect private state before retrying."
                        ) from None
                    result["evidence"] = "unsigned"
                return result
        except (OSError, KeyboardInterrupt):
            if confirmed:
                raise OperationError(
                    f"Job {run_id}: backup recorded, but private workspace cleanup was interrupted."
                ) from None
            if upload_started:
                raise OperationError(
                    f"Job {run_id}: completion or cleanup was interrupted. "
                    "Check local history, private files and repository snapshots before retrying."
                ) from None
            raise


def list_snapshots(config: Config, service: Service, state: Path, timeout: float) -> list[dict]:
    # Listing uses its own private temporary directory and does not block a backup.
    from tempfile import TemporaryDirectory

    private_directory(state)
    with TemporaryDirectory(prefix="snapshots-", dir=state) as temporary:
        work = Path(temporary)
        raw = run_tool(
            [
                "restic",
                "--no-cache",
                "--json",
                "snapshots",
                "--tag",
                f"finrecover,service:{service.name}",
            ],
            restic_environment(config, work),
            work,
            timeout,
            "restic snapshots",
        )
    records = decode_json(raw)
    if not isinstance(records, list):
        raise OperationError("Restic returned an invalid snapshot list.")
    result = []
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("tags"), list):
            raise OperationError("Restic returned invalid snapshot metadata.")
        if not all(tag in record["tags"] for tag in ("finrecover", f"service:{service.name}")):
            continue
        try:
            stamp = record["time"]
            if not isinstance(stamp, str) or len(stamp) > 64:
                raise ValueError
            timestamp = datetime.fromisoformat(stamp)
            if timestamp.tzinfo is None:
                raise ValueError
            normalized = timestamp.astimezone(UTC).isoformat()
        except (KeyError, ValueError, OverflowError):
            raise OperationError("Restic returned an invalid snapshot timestamp.") from None
        result.append(
            {
                "snapshot_id": snapshot_id(record.get("id")),
                "service": service.name,
                "snapshot_time": normalized,
            }
        )
    return result
