"""Restore a backup into a new database on a real server. Never touch an existing one.

The load runs in a database with a random name. It gets the requested name only after it
is complete and matches the backup. CREATE and RENAME both fail if a name is taken, so the
server itself rules out overwriting, and only the random name is ever dropped.
"""

import hashlib
import os
import re
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from finrecover.artifact import MAX_ARCHIVE_BYTES, _verified_archive
from finrecover.backup import postgres_environment, required_env, service_lock, tool_environment
from finrecover.config import Config, ConfigError, Service
from finrecover.fingerprint import capture
from finrecover.history import open_history
from finrecover.process import OperationError, run_tool
from finrecover.recheck import (
    MAX_DIFFERENCES,
    RESTORED_ONLY,
    compare,
    read_contents,
    recorded,
    select_snapshot,
)

RESTORED = "RESTORED"
DIFFERENT = "DIFFERENT"


class Server:
    def __init__(self, uri: str, scratch: str, work: Path, timeout: float, lock_fd: int):
        self.work, self.timeout, self.lock_fd, self.scratch = work, timeout, lock_fd, scratch
        for name in ("admin", "target"):
            (work / name).mkdir(mode=0o700)
        self.admin = postgres_environment(uri, work / "admin")
        moved = urlsplit(uri)._replace(path="/" + scratch).geturl()
        self.target = postgres_environment(moved, work / "target")

    def sql(self, statement: str, stage: str, env: dict | None = None) -> str:
        command = ["psql", "-XAtqw", "-v", "ON_ERROR_STOP=1", "-c", statement]
        raw = run_tool(command, env or self.admin, self.work, self.timeout, stage, self.lock_fd)
        return raw.decode("utf-8", "replace").strip()

    def exists(self, database: str) -> bool:
        # Names are restricted to [a-z0-9_], so they need no escaping.
        query = f"SELECT count(*) FROM pg_database WHERE datname = '{database}'"
        return self.sql(query, "database lookup") != "0"

    def create(self, encoding: str | None) -> None:
        option = f" ENCODING '{encoding}'" if encoding else ""
        self.sql(f"CREATE DATABASE {self.scratch} TEMPLATE template0{option}", "create database")

    def publish(self, database: str) -> None:
        self.sql(f"ALTER DATABASE {self.scratch} RENAME TO {database}", "name database")

    def discard(self) -> bool:
        try:
            force = int(self.sql("SHOW server_version_num", "server version")) >= 130000
            # An interrupted pg_restore can leave its session running on the server.
            suffix = " WITH (FORCE)" if force else ""
            self.sql(f"DROP DATABASE IF EXISTS {self.scratch}{suffix}", "drop database")
            return True
        except (OperationError, ValueError):
            return False


def _check_server(server: Server, major: int, extensions: set[str]) -> list[str]:
    version, privileged, create = server.sql(
        "SELECT current_setting('server_version_num'), rolsuper, rolsuper OR rolcreatedb "
        "FROM pg_roles WHERE rolname = current_user",
        "server check",
    ).split("|")
    if int(version) // 10000 < major:
        raise OperationError(
            f"This backup needs PostgreSQL {major} or newer. The server is {int(version) // 10000}."
        )
    if create != "t":
        raise OperationError("The server account needs the CREATEDB privilege.")
    query = "SELECT name FROM pg_available_extensions"
    missing = sorted(extensions - set(server.sql(query, "extension check").split()))
    if missing:
        raise OperationError(f"The server lacks extensions: {', '.join(missing)}.")
    if privileged == "t":
        return ["The server account is a superuser. A backup can then run any code there."]
    return []


def restore_backup(
    config: Config,
    service: Service,
    state: Path,
    timeout: float,
    database: str,
    server_env: str | None = None,
    snapshot: str | None = None,
) -> dict:
    if not re.fullmatch("[a-z_][a-z0-9_]{0,62}", database):
        raise ConfigError(["Use a new database name with lowercase letters, digits and _."])
    if server_env is None:
        # A separate recovery server may be configured. The source's own server is the default.
        server_env = service.recovery.target_env if service.recovery else service.connection_env
    uri = required_env(server_env)
    state = state.absolute()
    with (
        open_history(state) as jobs,
        service_lock(state, service.name, "recovery") as (directory, lock_fd),
        TemporaryDirectory(dir=directory, prefix="restore-") as temporary,
    ):
        work = Path(temporary)
        restore_id = uuid.uuid4().hex
        scratch = f"finrecover_{restore_id}"
        server = Server(uri, scratch, work, timeout, lock_fd)
        jobs.migrate_recovery()
        jobs.abandon_recovery(service.name)
        chosen = select_snapshot(config, service, state, timeout, snapshot)
        with _verified_archive(
            config, service.name, chosen["snapshot_id"], state, timeout, MAX_ARCHIVE_BYTES
        ) as (archive, run_id, digest, expected):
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
            major, extensions, _ = read_contents(listing)
            warnings = _check_server(server, major, extensions)
            taken = f"Database {database} already exists. It was not changed. Choose a new name."
            if server.exists(database):
                raise OperationError(taken)

            started = time.monotonic_ns()
            result = {
                **chosen,
                "run_id": run_id,
                "restore_id": restore_id,
                "database": database,
                "differences": [],
                "warnings": warnings,
            }
            reference = hashlib.sha256(f"{restore_id}:{database}".encode()).hexdigest()
            identity = (run_id, chosen["snapshot_id"], digest, reference)
            jobs.start_restore(service.name, restore_id, *identity)
            keep = False
            try:
                with recorded(jobs, restore_id):
                    server.create(expected["encoding"] if expected else None)
                    loading = time.monotonic_ns()
                    run_tool(
                        [
                            "pg_restore",
                            "--single-transaction",
                            "--exit-on-error",
                            "--no-owner",
                            "--no-privileges",
                            "--no-subscriptions",
                            "--no-password",
                            f"--dbname={scratch}",
                        ],
                        server.target,
                        work,
                        timeout,
                        "restore",
                        lock_fd,
                        stdin_file=archive,
                    )
                finished = time.monotonic_ns()
                jobs.finish_recovery(
                    restore_id,
                    "restored_pending_verification",
                    database_restore_ns=finished - loading,
                    restore_total_ns=finished - started,
                )
                result["restore_seconds"] = round((finished - loading) / 1e9, 3)
                try:
                    server.sql("ANALYZE", "analyze", server.target)
                except OperationError:
                    warnings.append("ANALYZE did not finish. Run it before using the database.")

                if expected is not None:
                    check = jobs.start_verify(restore_id, reference)
                    with recorded(jobs, check):
                        with capture(server.target, work, timeout, lock_fd) as captured:
                            if captured is None:
                                raise OperationError("Reading the restored database failed.")
                            observed = captured[1]
                    elapsed = time.monotonic_ns() - finished
                    differences = compare(expected, observed)
                    if differences:
                        jobs.finish_recovery(check, "failed", failure_code="mismatch")
                        keep = True
                        reason = (
                            f"{len(differences)} differences from the backup record. The data was "
                            f"kept as {scratch} for inspection. {database} was not created."
                        )
                        return {
                            **result,
                            "database": scratch,
                            "differences": differences[:MAX_DIFFERENCES],
                            "outcome": DIFFERENT,
                            "message": reason,
                        }
                    jobs.finish_recovery(check, "verified", verification_ns=elapsed)
                    result |= {
                        "tables": len(observed["tables"]),
                        "rows": sum(row[2] for row in observed["tables"]),
                        "verification_seconds": round(elapsed / 1e9, 3),
                    }
                try:
                    server.publish(database)
                except OperationError:
                    if server.exists(database) and server.exists(scratch):
                        raise OperationError(taken) from None
                    raise
                keep = True
            finally:
                if not keep and not server.discard():
                    warnings.append(f"Database {scratch} may remain on the server. Drop it.")
                    print(warnings[-1], file=sys.stderr)
            if expected is None:
                reason = "This backup has no fingerprint, so its contents could not be compared."
                return {**result, "outcome": RESTORED_ONLY, "message": reason}
            message = "Ownership and grants are not restored. Set them before switching over."
            return {**result, "outcome": RESTORED, "message": message}
