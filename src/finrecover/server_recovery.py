"""Recover a stored backup into a NEW database on a PostgreSQL server.

This is the path for a real incident. It never writes into an existing database:
the target database is created by this run, and the run refuses to start if a
database with that name already exists. If the restore itself fails, only the
database created by this run is dropped. After a successful restore the same
schema and row-count checks as `verify` run against the new database.
"""

import hashlib
import os
import re
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from urllib.parse import urlsplit, urlunsplit

from finrecover.artifact import MAX_ARCHIVE_BYTES, _verified_archive
from finrecover.backup import (
    postgres_environment,
    private_directory,
    required_env,
    tool_environment,
)
from finrecover.config import Config, ConfigError, Service
from finrecover.docker_recovery import (
    _passed,
    _rewind,
    _verify,
    dumped_server_version,
    failure_code,
    load_evidence,
    mark_failed,
    new_report,
    resolve_snapshot,
)
from finrecover.history import HistoryError, open_history
from finrecover.process import OperationError, ToolTimeout, run_tool

STEPS = (
    "Archive integrity",
    "New database",
    "Database restore",
    "Schema verification",
    "Row count verification",
    "Data hash verification",
)
NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def default_database_name(service: str, now: datetime | None = None) -> str:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d%H%M%S")
    base = re.sub(r"[^a-z0-9_]", "_", service.lower())[:38].strip("_") or "db"
    if base[0].isdigit():
        base = "db_" + base
    return f"{base}_restored_{stamp}"


def _with_database(connection: str, database: str) -> str:
    uri = urlsplit(connection)
    return urlunsplit(uri._replace(path="/" + database))


class ServerTarget:
    """A database that this run creates on an operator-chosen server."""

    def __init__(self, admin_url: str, database: str, work: Path, deadline: float):
        if not NAME.fullmatch(database):
            raise ConfigError(
                ["Database name must be lowercase letters, digits and _, starting with a letter."]
            )
        self.database = database
        self.work = work
        self.deadline = deadline
        self.created = False
        admin, target = work / "admin", work / "target"
        for directory in (admin, target):
            directory.mkdir(mode=0o700)
        self.admin_env = postgres_environment(admin_url, admin)
        if self.admin_env["PGDATABASE"] == database:
            raise ConfigError(["The new database name must differ from the maintenance database."])
        self.db_env = postgres_environment(_with_database(admin_url, database), target)
        self.local_env = tool_environment(work)
        self.location = f"{self.admin_env['PGHOST']}:{self.admin_env['PGPORT']}/{database}"

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise ToolTimeout("Recovery exceeded its time limit.")
        return left

    def _psql(self, env: dict, script: str, stage: str, stdout_chunk=None) -> bytes:
        with TemporaryFile(dir=self.work) as stream:
            stream.write(script.encode("utf-8"))
            stream.seek(0)
            return run_tool(
                ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1"],
                env,
                self.work,
                self.remaining(),
                stage,
                stdin_file=stream,
                stdout_chunk=stdout_chunk,
                output_limit=64 * 1024 * 1024,
            )

    def exists(self) -> bool:
        found = self._psql(
            self.admin_env,
            f"SELECT 1 FROM pg_database WHERE datname = '{self.database}';",
            "target server connection",
        )
        return found.strip() == b"1"

    def create(self) -> None:
        if self.exists():
            raise ConfigError(
                [f"Database {self.database} already exists; FinRecover never restores over it."]
            )
        self._psql(self.admin_env, f'CREATE DATABASE "{self.database}";', "create database")
        self.created = True

    def drop_created(self) -> bool:
        """Drop the database only if this run created it."""
        if not self.created:
            return False
        try:
            self._psql(self.admin_env, f'DROP DATABASE "{self.database}";', "drop database")
        except OperationError:
            return False
        self.created = False
        return True

    def restore(self, archive, keep_owners: bool) -> None:
        command = ["pg_restore", "--single-transaction", "--exit-on-error"]
        if not keep_owners:
            command += ["--no-owner", "--no-privileges"]
        _rewind(archive)
        run_tool(
            [*command, "--dbname", self.database],
            self.db_env,
            self.work,
            self.remaining(),
            "pg_restore into new database",
            stdin_file=archive,
        )

    # Interface used by the shared checks in docker_recovery._verify.
    def exec(self, command, stage, stdin_file=None, stdout_chunk=None) -> bytes:
        if command[0] != "pg_restore" or "--dbname" in command or "-d" in command:
            raise OperationError("Only offline archive inspection runs through exec.")
        return run_tool(
            command,
            self.local_env,
            self.work,
            self.remaining(),
            stage,
            stdin_file=stdin_file,
            stdout_chunk=stdout_chunk,
            output_limit=64 * 1024 * 1024,
        )

    def sql(self, script: str, stage: str, stdout_chunk=None) -> bytes:
        return self._psql(self.db_env, script, stage, stdout_chunk)


def recover_to_server(
    config: Config,
    service: Service,
    state: Path,
    *,
    database: str | None = None,
    snapshot: str | None = None,
    before: str | None = None,
    keep_owners: bool = False,
    timeout: float = 3600,
    report: dict | None = None,
) -> dict:
    report = report if report is not None else new_report(service.name, STEPS, "new-database")
    deadline = time.monotonic() + timeout
    state = state.absolute()
    private_directory(state)
    admin_url = required_env(service.recovery.target_env)
    database = database or default_database_name(service.name)
    snapshot = resolve_snapshot(config, service, state, timeout, snapshot, before)
    report["snapshot_id"] = snapshot
    restore_id = uuid.uuid4().hex
    with (
        _verified_archive(config, service.name, snapshot, state, timeout, MAX_ARCHIVE_BYTES) as (
            archive,
            backup_id,
            archive_sha256,
        ),
        TemporaryDirectory(dir=state, prefix="recover-") as scratch,
        open_history(state) as jobs,
    ):
        report["backup_id"] = backup_id
        _passed(
            report,
            archive_sha256=archive_sha256,
            archive_bytes=os.fstat(archive.fileno()).st_size,
        )
        report["source_server_version"] = dumped_server_version(os.pread(archive.fileno(), 4096, 0))
        expected = load_evidence(state, service.name, backup_id, snapshot, archive_sha256)
        target = ServerTarget(admin_url, database, Path(scratch), deadline)
        report["database"] = {"location": target.location, "name": database}
        if target.exists():
            raise ConfigError(
                [f"Database {database} already exists; FinRecover never restores over it."]
            )
        allocation_ref = hashlib.sha256(f"server:{target.location}".encode()).hexdigest()
        jobs.migrate_recovery()
        jobs.start_restore(
            service.name, restore_id, backup_id, snapshot, archive_sha256, allocation_ref
        )
        stage, job = "restore", restore_id
        total_start = time.monotonic_ns()
        try:
            target.create()
            _passed(report, database=database, owners="kept" if keep_owners else "target user")
            load_start = time.monotonic_ns()
            target.restore(archive, keep_owners)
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
            with suppress(HistoryError):
                jobs.finish_recovery(job, "failed", failure_code=failure_code(exc, stage))
            mark_failed(report)
            report["failure"] = (
                str(exc) if isinstance(exc, OperationError | ConfigError) else type(exc).__name__
            )
            if isinstance(exc, ConfigError):
                report["failure"] = "; ".join(exc.messages)
            # A failed load leaves an empty database behind; a failed verification
            # keeps the restored data so the operator can inspect it.
            if stage == "restore":
                report["database"]["dropped"] = target.drop_created()
            raise
        finally:
            report["finished_at"] = datetime.now(UTC).isoformat()
    return report
