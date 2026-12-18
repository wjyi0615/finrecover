"""Restore a stored backup into a disposable Docker container and verify it.

The container is the only write target. It is created by this process with a
random name and password, runs with no network, and is removed afterwards unless
the caller asks to keep it for inspection. Source databases are never contacted.
"""

import hashlib
import json
import os
import re
import secrets
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from finrecover.artifact import MAX_ARCHIVE_BYTES, _verified_archive, strict_json
from finrecover.backup import list_snapshots, private_directory, tool_environment
from finrecover.config import Config, ConfigError, Service
from finrecover.history import HistoryError, open_history
from finrecover.observations import TableDigest, copy_query, expected_schema
from finrecover.process import OperationError, ToolTimeout, run_tool

DATABASE = "finrecover_restore"
LABEL = "io.finrecover.disposable"
IMAGE = re.compile(r"[a-z0-9][a-z0-9._/:@-]{0,254}")
STEPS = (
    "Archive integrity",
    "Disposable target",
    "Database restore",
    "Schema verification",
    "Row count verification",
    "Data hash verification",
)
COPY_HEADER = re.compile(rb"COPY (.+?)(?: \(.*\))? FROM stdin;")


class VerificationMismatch(OperationError):
    """The restored database disagrees with what the backup contains."""


# ---------------------------------------------------------------- archive header


def _read_int(header: bytes, pos: int, size: int) -> tuple[int, int]:
    end = pos + 1 + size
    if end > len(header):
        raise ValueError
    value = int.from_bytes(header[pos + 1 : end], "little")
    return (-value if header[pos] else value), end


def _read_str(header: bytes, pos: int, size: int) -> tuple[str, int]:
    length, pos = _read_int(header, pos, size)
    if length < 0 or pos + length > len(header):
        raise ValueError
    return header[pos : pos + length].decode("utf-8", "replace"), pos + length


def dumped_server_version(header: bytes) -> str | None:
    """Return the source server version recorded in a custom-format archive header."""
    try:
        if header[:5] != b"PGDMP" or len(header) < 11:
            return None
        version = tuple(header[5:8])
        size, pos = header[8], 11
        if not 1 <= size <= 8 or version < (1, 10, 0):
            return None
        if version >= (1, 15, 0):
            pos += 1  # compression algorithm byte
        else:
            _, pos = _read_int(header, pos, size)
        for _ in range(7):  # creation time fields
            _, pos = _read_int(header, pos, size)
        _, pos = _read_str(header, pos, size)  # database name
        remote, _ = _read_str(header, pos, size)
    except ValueError:
        return None
    return remote or None


def default_image(server_version: str | None) -> str:
    match = re.match(r"(\d+)(?:\.(\d+))?", server_version or "")
    if not match:
        raise ConfigError(
            ["Cannot read the PostgreSQL version from the archive; choose one with --image."]
        )
    major = int(match.group(1))
    return f"postgres:{major}" if major >= 10 else f"postgres:{major}.{match.group(2)}"


# ---------------------------------------------------------------- docker target


def docker_environment(work: Path) -> dict[str, str]:
    env = tool_environment(work)
    # Keep the operator's Docker context (Docker Desktop, Colima, remote engines).
    env["DOCKER_CONFIG"] = os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")
    for name in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


class DockerTarget:
    """One container created and owned by this run."""

    def __init__(self, image: str, restore_id: str, work: Path, deadline: float):
        if not IMAGE.fullmatch(image):
            raise ConfigError(["Invalid Docker image reference."])
        self.image = image
        self.name = f"finrecover-{restore_id[:12]}"
        self.restore_id = restore_id
        self.work = work
        self.deadline = deadline
        self.env = docker_environment(work)
        self.container_id: str | None = None

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise ToolTimeout("Recovery drill exceeded its time limit.")
        return left

    def docker(self, args: list[str], stage: str, **kwargs) -> bytes:
        return run_tool(["docker", *args], self.env, self.work, self.remaining(), stage, **kwargs)

    def start(self) -> None:
        env = dict(self.env, POSTGRES_PASSWORD=secrets.token_hex(24), POSTGRES_DB=DATABASE)
        raw = run_tool(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                self.name,
                "--label",
                f"{LABEL}=true",
                "--label",
                f"io.finrecover.restore_id={self.restore_id}",
                "--network",
                "none",
                "--security-opt",
                "no-new-privileges",
                "--shm-size",
                "256m",
                # Values come from this process environment, never from argv.
                "--env",
                "POSTGRES_PASSWORD",
                "--env",
                "POSTGRES_DB",
                self.image,
            ],
            env,
            self.work,
            self.remaining(),
            "docker run (is Docker running and the image available?)",
        )
        container = raw.decode("ascii", "replace").strip()
        if not re.fullmatch("[0-9a-f]{64}", container):
            raise OperationError("Docker did not report a container ID.")
        self.container_id = container

    def wait_ready(self) -> None:
        while True:
            state = self.docker(
                ["inspect", "--format", "{{.State.Running}}", self.container_id], "docker inspect"
            )
            if state.strip() != b"true":
                raise OperationError("Disposable PostgreSQL container stopped during startup.")
            # The official image's init server has no TCP listener, so loopback
            # readiness means the final server is up.
            with suppress(OperationError):
                self.docker(
                    ["exec", self.container_id, "pg_isready", "-q", "-h", "127.0.0.1"],
                    "pg_isready",
                )
                return
            self.remaining()
            time.sleep(0.5)

    def exec(
        self,
        command: list[str],
        stage: str,
        stdin_file=None,
        stdout_chunk: Callable[[bytes], None] | None = None,
    ) -> bytes:
        return self.docker(
            ["exec", "-i", self.container_id, *command],
            stage,
            stdin_file=stdin_file,
            stdout_chunk=stdout_chunk,
            output_limit=64 * 1024 * 1024,
        )

    def sql(self, script: str, stage: str, stdout_chunk=None) -> bytes:
        with TemporaryFile(dir=self.work) as stream:
            stream.write(script.encode("utf-8"))
            stream.seek(0)
            return self.exec(
                ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", DATABASE],
                stage,
                stdin_file=stream,
                stdout_chunk=stdout_chunk,
            )

    def remove(self) -> bool:
        if self.container_id is None:
            return True
        try:
            run_tool(
                ["docker", "rm", "--force", "--volumes", self.container_id],
                self.env,
                self.work,
                60,
                "docker rm",
            )
        except OperationError:
            return False
        return True


# ---------------------------------------------------------------- verification


class ArchiveRowCounter:
    """Count COPY rows per table in `pg_restore --data-only -f -` output."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.table: str | None = None
        self.tail = b""

    def feed(self, chunk: bytes) -> None:
        lines = (self.tail + chunk).split(b"\n")
        self.tail = lines.pop()
        for line in lines:
            if self.table is not None:
                if line == b"\\.":
                    self.table = None
                else:
                    self.counts[self.table] += 1
                continue
            match = COPY_HEADER.fullmatch(line)
            if match:
                self.table = match.group(1).decode("utf-8")
                if self.table in self.counts:
                    raise OperationError("Archive contains duplicate table data.")
                self.counts[self.table] = 0

    def finish(self) -> dict[str, int]:
        if self.table is not None or self.tail:
            raise OperationError("Archive data stream ended inside a table.")
        return self.counts


def archive_tables(toc: bytes) -> list[str]:
    """TABLE entries from `pg_restore -l` as 'schema name owner' strings."""
    tables = []
    for line in toc.decode("utf-8", "replace").splitlines():
        # Table definitions are pg_class (1259) entries; TABLE DATA/ATTACH have no class.
        match = re.fullmatch(r"\d+; 1259 \d+ TABLE (.+)", line)
        if match:
            tables.append(match.group(1))
    return tables


def missing_tables(toc_tables: list[str], restored: set[str]) -> list[str]:
    return [
        entry
        for entry in toc_tables
        if not any(entry == name or entry.startswith(name + " ") for name in restored)
    ]


def _quote(literal: str) -> str:
    return "'" + literal.replace("'", "''") + "'"


def load_evidence(state: Path, service: str, backup_id: str, snapshot: str, archive_sha256: str):
    """Unsigned observations saved by `backup --capture-evidence`, if they match."""
    path = state / service / f"{backup_id}.observations.json"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    record = strict_json(raw)
    if (
        not isinstance(record, dict)
        or record.get("service") != service
        or record.get("run_id") != backup_id
        or record.get("snapshot_id") != snapshot
        or record.get("archive_sha256") != archive_sha256
    ):
        raise OperationError("Saved backup evidence does not match this snapshot.")
    expected = record.get("expected")
    expected_schema(expected)
    return expected


def _rewind(archive) -> None:
    os.lseek(archive.fileno(), 0, os.SEEK_SET)


def _verify(target: DockerTarget, archive, expected, report: dict) -> int:
    """Run all checks against the restored container. Returns elapsed ns."""
    started = time.monotonic_ns()

    _rewind(archive)
    toc = target.exec(["pg_restore", "--list"], "archive table of contents", stdin_file=archive)
    toc_tables = archive_tables(toc)
    restored = target.sql(
        "SELECT n.nspname || ' ' || c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') "
        "AND n.nspname NOT LIKE 'pg_toast%' ORDER BY 1;",
        "restored catalog",
    )
    names = set(restored.decode("utf-8", "replace").splitlines())
    missing = missing_tables(toc_tables, names)
    if missing:
        raise VerificationMismatch(f"{len(missing)} table(s) from the archive are missing.")
    _passed(report, tables=len(toc_tables))

    counter = ArchiveRowCounter()
    _rewind(archive)
    target.exec(
        ["pg_restore", "--data-only", "--file=-"],
        "archive row count",
        stdin_file=archive,
        stdout_chunk=counter.feed,
    )
    archived = counter.finish()
    tables = sorted(archived)
    observed: dict[str, int] = {}
    if tables:
        script = "".join(
            f"SELECT {_quote(name)} || E'\\t' || count(*) FROM ONLY {name};\n" for name in tables
        )
        output = target.sql(script, "restored row count")
        for line in output.decode("utf-8", "replace").splitlines():
            name, _, count = line.rpartition("\t")
            observed[name] = int(count)
    differing = [name for name in tables if observed.get(name) != archived[name]]
    if differing:
        raise VerificationMismatch(
            f"Row counts differ from the archive in {len(differing)} table(s)."
        )
    _passed(report, tables=len(tables), rows=sum(archived.values()), row_counts=archived)

    if expected is None:
        _skipped(
            report,
            reason="Backup ran without --capture-evidence; no backup-time hashes to compare.",
        )
    else:
        matched = {}
        for name, (_, key, fields) in expected_schema(expected).items():
            digest = TableDigest(fields, key)
            target.sql(
                "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
                + copy_query(name, key, fields)
                + "COMMIT;\n",
                "restored data hash",
                stdout_chunk=digest.feed,
            )
            result = digest.finish()
            signed = expected[f"public.{name}"]
            if result["row_count"] != signed["row_count"] or result["sha256"] != signed["sha256"]:
                raise VerificationMismatch(f"Restored rows in public.{name} differ from backup.")
            matched[f"public.{name}"] = result
        _passed(report, evidence="unsigned", tables=matched)
    return max(1, time.monotonic_ns() - started)


# ---------------------------------------------------------------- report helpers


def _next(report: dict) -> str:
    return next(name for name, check in report["checks"].items() if check["status"] == "not_run")


def _passed(report: dict, **evidence) -> None:
    report["checks"][_next(report)] = {"status": "passed", **evidence}


def _skipped(report: dict, **evidence) -> None:
    report["checks"][_next(report)] = {"status": "skipped", **evidence}


def new_report(service: str, steps=STEPS, target: str = "disposable-docker") -> dict:
    return {
        "report": "finrecover-recovery-v1",
        "service": service,
        "status": "failed",
        "target": target,
        "started_at": datetime.now(UTC).isoformat(),
        "checks": {name: {"status": "not_run"} for name in steps},
    }


def mark_failed(report: dict) -> None:
    """Mark the first step that did not run as the failed one."""
    if any(check["status"] == "failed" for check in report["checks"].values()):
        return
    for name, check in report["checks"].items():
        if check["status"] == "not_run":
            report["checks"][name] = {"status": "failed"}
            return


def parse_before(value: str | None) -> datetime | None:
    """ISO 8601 time; a time without an offset is the operator's local time."""
    if value is None:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ConfigError(["--before must be an ISO 8601 time like 2026-12-18T09:00."]) from None
    return (moment if moment.tzinfo else moment.astimezone()).astimezone(UTC)


def latest_snapshot(
    config: Config, service: Service, state: Path, timeout: float, before: datetime | None = None
) -> str:
    snapshots = list_snapshots(config, service, state, timeout)
    if before is not None:
        snapshots = [s for s in snapshots if datetime.fromisoformat(s["snapshot_time"]) < before]
        if not snapshots:
            raise OperationError("No snapshot of this service was taken before that time.")
    if not snapshots:
        raise OperationError("No snapshots exist for this service; run backup first.")
    return max(snapshots, key=lambda s: datetime.fromisoformat(s["snapshot_time"]))["snapshot_id"]


def resolve_snapshot(config, service, state, timeout, snapshot, before) -> str:
    if snapshot is not None and before is not None:
        raise ConfigError(["Use either --snapshot or --before, not both."])
    return snapshot or latest_snapshot(config, service, state, timeout, parse_before(before))


def failure_code(exc: BaseException, stage: str) -> str:
    if isinstance(exc, KeyboardInterrupt):
        return "cancelled"
    if isinstance(exc, ToolTimeout):
        return "timeout"
    if isinstance(exc, VerificationMismatch) and stage == "verify":
        return "mismatch"
    return "tool_failed"


# ---------------------------------------------------------------- entry point


def recover(
    config: Config,
    service: Service,
    state: Path,
    *,
    snapshot: str | None = None,
    before: str | None = None,
    image: str | None = None,
    keep: bool = False,
    timeout: float = 3600,
    report: dict | None = None,
) -> dict:
    """Restore one snapshot into a fresh container, verify it and return a report."""
    report = report if report is not None else new_report(service.name)
    deadline = time.monotonic() + timeout
    state = state.absolute()
    private_directory(state)
    snapshot = resolve_snapshot(config, service, state, timeout, snapshot, before)
    report["snapshot_id"] = snapshot
    restore_id = uuid.uuid4().hex
    with (
        _verified_archive(config, service.name, snapshot, state, timeout, MAX_ARCHIVE_BYTES) as (
            archive,
            backup_id,
            archive_sha256,
        ),
        TemporaryDirectory(dir=state, prefix="docker-") as scratch,
        open_history(state) as jobs,
    ):
        report["backup_id"] = backup_id
        _passed(
            report, archive_sha256=archive_sha256, archive_bytes=os.fstat(archive.fileno()).st_size
        )
        expected = load_evidence(state, service.name, backup_id, snapshot, archive_sha256)
        header = os.pread(archive.fileno(), 4096, 0)
        source_version = dumped_server_version(header)
        image = image or default_image(source_version)
        report["source_server_version"] = source_version
        report["image"] = image

        target = DockerTarget(image, restore_id, Path(scratch), deadline)
        allocation_ref = hashlib.sha256(f"docker:{target.name}:{image}".encode()).hexdigest()
        jobs.migrate_recovery()
        jobs.start_restore(
            service.name, restore_id, backup_id, snapshot, archive_sha256, allocation_ref
        )
        stage, job = "restore", restore_id
        total_start = time.monotonic_ns()
        try:
            target.start()
            target.wait_ready()
            _passed(report, container=target.name, network="none")
            _rewind(archive)
            load_start = time.monotonic_ns()
            target.exec(
                [
                    "pg_restore",
                    "--single-transaction",
                    "--exit-on-error",
                    "--no-owner",
                    "--no-privileges",
                    "-U",
                    "postgres",
                    "-d",
                    DATABASE,
                ],
                "pg_restore into disposable container",
                stdin_file=archive,
            )
            now = time.monotonic_ns()
            database_ns = max(1, now - load_start)
            total_ns = max(database_ns, now - total_start)
            jobs.finish_recovery(
                restore_id,
                "restored_pending_verification",
                database_restore_ns=database_ns,
                restore_total_ns=total_ns,
            )
            _passed(report, database_restore_seconds=round(database_ns / 1e9, 3))
            report["restore_total_seconds"] = round(total_ns / 1e9, 3)
            stage, job = "verify", jobs.start_verify(restore_id, allocation_ref)
            report["verification_id"] = job
            elapsed = _verify(target, archive, expected, report)
            jobs.finish_recovery(job, "verified", verification_ns=elapsed)
            report["verification_seconds"] = round(elapsed / 1e9, 3)
            report["status"] = "passed"
        except BaseException as exc:
            code = failure_code(exc, stage)
            with suppress(HistoryError):
                jobs.finish_recovery(job, "failed", failure_code=code)
            mark_failed(report)
            report["failure"] = str(exc) if isinstance(exc, OperationError) else code
            raise
        finally:
            report["finished_at"] = datetime.now(UTC).isoformat()
            if keep and target.container_id:
                report["container"] = {
                    "name": target.name,
                    "connect": f"docker exec -it {target.name} psql -U postgres -d {DATABASE}",
                    "remove": f"docker rm -f -v {target.name}",
                }
            else:
                report["container_removed"] = target.remove()
    return report


def write_report(report: dict, path: Path) -> None:
    data = json.dumps(report, indent=2) + "\n"
    with open(path, "w", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(data)
