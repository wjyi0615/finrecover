"""Private, single-controller SQLite job history. No external operations run here."""

import fcntl
import os
import re
import sqlite3
import stat
import time
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

TIMEOUT = 2.0
MAX_RESULTS = 100
JOBS = """CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY NOT NULL CHECK(length(job_id)=32 AND job_id NOT GLOB '*[^0-9a-f]*'),
    service TEXT NOT NULL CHECK(length(service) BETWEEN 1 AND 63 AND service GLOB '[a-z]*'
        AND service NOT GLOB '*[^a-z0-9_-]*'),
    operation TEXT NOT NULL CHECK(operation='backup'),
    status TEXT NOT NULL CHECK(status IN ('running','succeeded','failed','interrupted')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    elapsed_ms INTEGER CHECK(elapsed_ms IS NULL OR
                             (typeof(elapsed_ms)='integer' AND elapsed_ms>=0)),
    snapshot_id TEXT CHECK(length(snapshot_id)=64 AND snapshot_id NOT GLOB '*[^0-9a-f]*'),
    archive_bytes INTEGER CHECK(typeof(archive_bytes)='integer' AND archive_bytes>0
                                OR archive_bytes IS NULL),
    archive_sha256 TEXT CHECK(length(archive_sha256)=64 AND archive_sha256 NOT GLOB '*[^0-9a-f]*'),
    failure_code TEXT CHECK(failure_code IN ('tool_failed','timeout','cancelled','io_error',
                                             'outcome_unknown','interrupted')),
    CHECK ((status='running') = (finished_at IS NULL)),
    CHECK (status!='running' OR elapsed_ms IS NULL),
    CHECK (status IN ('running','interrupted') OR elapsed_ms IS NOT NULL),
    CHECK ((status='succeeded') = (snapshot_id IS NOT NULL)),
    CHECK ((status='succeeded') = (archive_bytes IS NOT NULL)),
    CHECK ((status='succeeded') = (archive_sha256 IS NOT NULL)),
    CHECK ((status IN ('failed','interrupted')) = (failure_code IS NOT NULL))
)"""
INDEX = "CREATE INDEX jobs_service_time ON jobs(service, started_at, job_id)"
JOBS_V2 = Path(__file__).with_name("history_v2.sql").read_text(encoding="utf-8").strip()
BACKUP_FIELDS = (
    "job_id",
    "service",
    "operation",
    "status",
    "started_at",
    "finished_at",
    "elapsed_ms",
    "snapshot_id",
    "archive_bytes",
    "archive_sha256",
    "failure_code",
)
RECOVERY_FIELDS = (
    "backup_id",
    "restore_id",
    "allocation_ref",
    "database_restore_ns",
    "restore_total_ns",
    "verification_ns",
)


class HistoryError(Exception):
    """Safe local history diagnostic."""


def _schema(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (1, 2):
        raise HistoryError("Unsupported history schema version.")
    objects = db.execute(
        "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY type,name"
    ).fetchall()
    table = JOBS if version == 1 else JOBS_V2
    if objects != [("index", "jobs_service_time", INDEX), ("table", "jobs", table)]:
        raise HistoryError("Unrecognized history schema.")
    return version


def _private_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_nlink == 1
    ):
        raise HistoryError("Unsafe history file.")
    return True


def _prepare_directory(path: Path, *, create: bool) -> None:
    if not path.is_absolute() or ".." in path.parts or path == path.parent:
        raise HistoryError("Use an absolute private state directory.")
    for directory in (*reversed(path.parents), path):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            if not create:
                raise HistoryError("Local history directory does not exist.") from None
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()):
            raise HistoryError("Unsafe history directory ancestry.")
        if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise HistoryError("Unsafe writable history directory.")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise HistoryError("History requires an owned private directory.")


def _connect(state: Path, *, read_only: bool = False) -> sqlite3.Connection:
    _prepare_directory(state, create=not read_only)
    path = state / "history.sqlite3"
    # Serialize initial publication, including validation by concurrent openers.
    directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise HistoryError("History initialization is busy.") from None
                time.sleep(0.02)
        exists = _private_file(path)
        journal = _private_file(state / "history.sqlite3-journal")
        if (journal and not exists) or any(
            os.path.lexists(state / ("history.sqlite3" + suffix)) for suffix in ("-wal", "-shm")
        ):
            raise HistoryError("Unexpected history sidecar.")
        if read_only:
            if not exists:
                raise HistoryError("Local job history does not exist.")
            # Even mode=ro can create sidecars when opening a WAL database.
            # SQLite header bytes 18 and 19 must both specify rollback journaling.
            with path.open("rb") as stream:
                if stream.read(20)[18:20] != bytes((1, 1)):
                    raise HistoryError("Unsupported history file format.")
        elif not exists:
            with TemporaryDirectory(dir=state) as scratch:
                new = Path(scratch) / path.name
                new.touch(mode=0o600, exist_ok=False)
                with closing(sqlite3.connect(new)) as init, init:
                    init.execute("BEGIN IMMEDIATE")
                    init.execute(JOBS)
                    init.execute(INDEX)
                    init.execute("PRAGMA user_version=1")
                os.replace(new, path)
                os.fsync(directory)
        mode = "ro" if read_only else "rw"
        db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=TIMEOUT)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN")
                _schema(db)
            if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise HistoryError("Unsupported history journal mode.")
            return db
        except BaseException:
            db.close()
            raise
    finally:
        os.close(directory)


@contextmanager
def open_history(state: Path) -> Iterator["History"]:
    """Open the store explicitly. Callers supply a trusted canonical directory path."""
    try:
        db = _connect(state)
    except (sqlite3.Error, OSError):
        raise HistoryError("Cannot open local job history.") from None
    with closing(db):
        yield History(db)


def _hex(value: object, length: int) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(f"[0-9a-f]{{{length}}}", value))


def _integer(value: object, minimum: int) -> bool:
    return type(value) is int and minimum <= value < 2**63


def valid_service(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", value))


def _validate_finish(
    job_id, status, elapsed_ms, snapshot_id, archive_bytes, archive_sha256, failure_code
) -> None:
    if not _hex(job_id, 32) or status not in ("succeeded", "failed", "interrupted"):
        raise HistoryError("Invalid job transition.")
    if not (status == "interrupted" and elapsed_ms is None) and not _integer(elapsed_ms, 0):
        raise HistoryError("Invalid elapsed duration.")
    if status == "succeeded":
        if not (
            _hex(snapshot_id, 64)
            and _hex(archive_sha256, 64)
            and _integer(archive_bytes, 1)
            and failure_code is None
        ):
            raise HistoryError("Incomplete or invalid confirmed backup result.")
    elif any(
        item is not None for item in (snapshot_id, archive_bytes, archive_sha256)
    ) or failure_code not in (
        "tool_failed",
        "timeout",
        "cancelled",
        "io_error",
        "outcome_unknown",
        "interrupted",
    ):
        raise HistoryError("Invalid failure metadata.")


class History:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def migrate_recovery(self) -> None:
        """Opt in explicitly. A failed copy leaves the entire v1 store intact."""
        db = self._db
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if _schema(db) == 2:
                    return
                # Never copy unbounded or unvalidated legacy text into the new table.
                previous = db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4096)
                cursor = db.execute("SELECT * FROM jobs")
                cursor.row_factory = sqlite3.Row
                try:
                    for row in cursor:
                        _public_job(row)
                finally:
                    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous)
                db.execute("ALTER TABLE jobs RENAME TO backup_v1")
                db.execute(JOBS_V2)
                columns = ",".join(BACKUP_FIELDS)
                db.execute(f"INSERT INTO jobs({columns}) SELECT {columns} FROM backup_v1")
                db.execute("DROP TABLE backup_v1")
                db.execute(INDEX)
                db.execute("PRAGMA user_version=2")
                _schema(db)
        except sqlite3.Error:
            raise HistoryError("Cannot migrate local job history.") from None

    def start_restore(
        self, service, restore_id, backup_id, snapshot_id, archive_sha256, allocation_ref
    ) -> None:
        _validate_link(service, restore_id, backup_id, snapshot_id, archive_sha256, allocation_ref)
        try:
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")
                # A separate recovery host may lack the producer's local backup row.
                # If present it must describe the same artifact. It grants no access.
                backup = self._db.execute(
                    "SELECT operation,service,status,snapshot_id,archive_sha256 "
                    "FROM jobs WHERE job_id=?",
                    (backup_id,),
                ).fetchone()
                if backup is not None and backup != (
                    "backup",
                    service,
                    "succeeded",
                    snapshot_id,
                    archive_sha256,
                ):
                    raise HistoryError("Local backup conflicts with recovery evidence.")
                self._db.execute(
                    "INSERT INTO jobs(job_id,service,operation,status,started_at,restore_id,"
                    "backup_id,snapshot_id,archive_sha256,allocation_ref) "
                    "VALUES(?,?,'restore','running',?,?,?,?,?,?)",
                    (
                        restore_id,
                        service,
                        datetime.now(UTC).isoformat(),
                        restore_id,
                        backup_id,
                        snapshot_id,
                        archive_sha256,
                        allocation_ref,
                    ),
                )
        except sqlite3.Error:
            raise HistoryError("Cannot record restore start.") from None

    def start_verify(self, restore_id, allocation_ref) -> str:
        """Link one check to its recorded load. Callers must authenticate the live target."""
        if not _hex(restore_id, 32) or not _hex(allocation_ref, 64):
            raise HistoryError("Invalid verification reference.")
        job_id = uuid.uuid4().hex
        try:
            with self._db:
                result = self._db.execute(
                    "INSERT INTO jobs(job_id,service,operation,status,started_at,restore_id,"
                    "backup_id,snapshot_id,archive_sha256,allocation_ref) "
                    "SELECT ?,service,'verify','running',?,restore_id,backup_id,snapshot_id,"
                    "archive_sha256,allocation_ref FROM jobs WHERE job_id=? AND allocation_ref=? "
                    "AND operation='restore' AND status='restored_pending_verification'",
                    (job_id, datetime.now(UTC).isoformat(), restore_id, allocation_ref),
                )
                if result.rowcount != 1:
                    raise HistoryError("No matching recorded restore.")
        except sqlite3.Error:
            raise HistoryError("Cannot record verification start.") from None
        return job_id

    def finish_recovery(
        self,
        job_id,
        status,
        *,
        database_restore_ns=None,
        restore_total_ns=None,
        verification_ns=None,
        failure_code=None,
    ) -> None:
        if not _hex(job_id, 32) or status == "running":
            raise HistoryError("Invalid recovery transition.")
        _validate_outcome(
            status, database_restore_ns, restore_total_ns, verification_ns, failure_code
        )
        try:
            with self._db:
                result = self._db.execute(
                    "UPDATE jobs SET status=?,finished_at=?,database_restore_ns=?,"
                    "restore_total_ns=?,verification_ns=?,failure_code=? "
                    "WHERE job_id=? AND operation IN ('restore','verify') AND status='running'",
                    (
                        status,
                        datetime.now(UTC).isoformat(),
                        database_restore_ns,
                        restore_total_ns,
                        verification_ns,
                        failure_code,
                        job_id,
                    ),
                )
                if result.rowcount != 1:
                    raise HistoryError("Recovery job is missing or already finished.")
        except sqlite3.Error:
            raise HistoryError("Cannot record recovery completion.") from None

    def abandon_recovery(self, service: str) -> None:
        """Close jobs left by a killed run. Requires the service's verification lock."""
        try:
            with self._db:
                self._db.execute(
                    "UPDATE jobs SET status='indeterminate',failure_code='outcome_unknown',"
                    "finished_at=? WHERE service=? AND operation IN ('restore','verify') "
                    "AND status='running'",
                    (datetime.now(UTC).isoformat(), service),
                )
        except sqlite3.Error:
            raise HistoryError("Cannot close unfinished verification jobs.") from None

    def pending_backup(self, service: str) -> str | None:
        """Read under the service lock. Multiple unfinished jobs are ambiguous."""
        try:
            rows = self._db.execute(
                "SELECT job_id FROM jobs WHERE service=? AND operation='backup' "
                "AND status='running' LIMIT 2",
                (service,),
            ).fetchall()
        except sqlite3.Error:
            raise HistoryError("Cannot inspect unfinished backups.") from None
        if not rows:
            return None
        if len(rows) != 1 or not _hex(rows[0][0], 32):
            raise HistoryError(
                "Ambiguous unfinished backups. Inspect local history before proceeding."
            )
        return rows[0][0]

    def start(self, service: str, operation: str = "backup", *, job_id: str | None = None) -> str:
        if not valid_service(service) or operation != "backup":
            raise HistoryError("Invalid job identity.")
        if job_id is None:
            job_id = uuid.uuid4().hex
        if not _hex(job_id, 32):
            raise HistoryError("Invalid job identity.")
        try:
            with self._db:
                self._db.execute(
                    "INSERT INTO jobs(job_id,service,operation,status,started_at) "
                    "VALUES(?,?,?,'running',?)",
                    (job_id, service, operation, datetime.now(UTC).isoformat()),
                )
        except sqlite3.Error:
            raise HistoryError("Cannot record job start.") from None
        return job_id

    def finish(
        self,
        job_id: str,
        status: str,
        *,
        elapsed_ms: int | None = None,
        snapshot_id: str | None = None,
        archive_bytes: int | None = None,
        archive_sha256: str | None = None,
        failure_code: str | None = None,
    ) -> None:
        _validate_finish(
            job_id, status, elapsed_ms, snapshot_id, archive_bytes, archive_sha256, failure_code
        )
        try:
            with self._db:
                result = self._db.execute(
                    "UPDATE jobs SET status=?, finished_at=?, elapsed_ms=?, snapshot_id=?, "
                    "archive_bytes=?, archive_sha256=?, failure_code=? "
                    "WHERE job_id=? AND operation='backup' AND status='running'",
                    (
                        status,
                        datetime.now(UTC).isoformat(),
                        elapsed_ms,
                        snapshot_id,
                        archive_bytes,
                        archive_sha256,
                        failure_code,
                        job_id,
                    ),
                )
                if result.rowcount != 1:
                    raise HistoryError("Job is missing or already finished.")
        except sqlite3.Error:
            raise HistoryError("Cannot record job completion.") from None


def _utc_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value.endswith("+00:00"):
        return False
    try:
        return datetime.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _validate_link(service, restore_id, backup_id, snapshot_id, archive_sha256, allocation_ref):
    if not (
        valid_service(service)
        and _hex(restore_id, 32)
        and _hex(backup_id, 32)
        and backup_id != restore_id
        and _hex(snapshot_id, 64)
        and _hex(archive_sha256, 64)
        and _hex(allocation_ref, 64)
    ):
        raise HistoryError("Invalid recovery reference.")


def _validate_outcome(status, database, total, verification, failure):
    if status == "restored_pending_verification":
        valid = (
            _integer(database, 1)
            and _integer(total, database)
            and verification is None
            and failure is None
        )
    elif status == "verified":
        valid = _integer(verification, 1) and database is None and total is None and failure is None
    else:
        valid = (
            database is None
            and total is None
            and verification is None
            and (
                (status == "running" and failure is None)
                or (
                    status == "failed"
                    and failure in ("timeout", "cancelled", "mismatch", "tool_failed")
                )
                or (
                    status == "indeterminate"
                    and failure in ("timeout", "cancelled", "worker_unconfirmed", "outcome_unknown")
                )
            )
        )
    if not valid:
        raise HistoryError("Invalid recovery outcome.")


def _public_job(row: sqlite3.Row) -> dict:
    # Recheck stored values before display, including unconstrained timestamp text.
    if not (
        _hex(row["job_id"], 32)
        and valid_service(row["service"])
        and row["operation"] in ("backup", "restore", "verify")
        and _utc_timestamp(row["started_at"])
    ):
        raise HistoryError("Invalid stored job.")
    if row["operation"] != "backup":
        _validate_link(
            row["service"],
            row["restore_id"],
            row["backup_id"],
            row["snapshot_id"],
            row["archive_sha256"],
            row["allocation_ref"],
        )
        status = row["status"]
        restore = row["operation"] == "restore"
        if (
            restore != (row["job_id"] == row["restore_id"])
            or row["job_id"] == row["backup_id"]
            or row["archive_bytes"] is not None
            or row["elapsed_ms"] is not None
            or (restore and status == "verified")
            or (not restore and status == "restored_pending_verification")
            or (restore and row["failure_code"] == "mismatch")
            or (not restore and row["failure_code"] in ("worker_unconfirmed", "tool_failed"))
            or (status == "running" and row["finished_at"] is not None)
            or (status != "running" and not _utc_timestamp(row["finished_at"]))
        ):
            raise HistoryError("Invalid stored recovery job.")
        _validate_outcome(
            status,
            row["database_restore_ns"],
            row["restore_total_ns"],
            row["verification_ns"],
            row["failure_code"],
        )
        return {key: row[key] for key in (*BACKUP_FIELDS, *RECOVERY_FIELDS)}
    if row["status"] == "running":
        if any(
            row[key] is not None
            for key in (
                "finished_at",
                "elapsed_ms",
                "snapshot_id",
                "archive_bytes",
                "archive_sha256",
                "failure_code",
            )
        ):
            raise HistoryError("Invalid running job.")
    else:
        if not _utc_timestamp(row["finished_at"]):
            raise HistoryError("Invalid stored finish time.")
        _validate_finish(
            row["job_id"],
            row["status"],
            row["elapsed_ms"],
            row["snapshot_id"],
            row["archive_bytes"],
            row["archive_sha256"],
            row["failure_code"],
        )
    return {key: row[key] for key in BACKUP_FIELDS}


def read_jobs(state: Path, service: str | None, limit: int) -> tuple[list[dict], bool]:
    """List recent jobs for one service, or the latest recorded job per service."""
    if not _integer(limit, 1) or limit > MAX_RESULTS:
        raise HistoryError("Invalid history limit.")
    if service is not None:
        if not valid_service(service):
            raise HistoryError("Invalid service name.")
        sql = "SELECT * FROM jobs WHERE service=? ORDER BY started_at DESC, job_id DESC LIMIT ?"
        params = (service, limit + 1)
    else:
        # Restrict the distinct service list before looking up each winner by index.
        sql = """SELECT * FROM jobs WHERE job_id IN (
            SELECT (SELECT job_id FROM jobs WHERE service=s.service
                    ORDER BY started_at DESC, job_id DESC LIMIT 1)
            FROM (SELECT DISTINCT service FROM jobs ORDER BY service LIMIT ?) AS s
        ) ORDER BY service"""
        params = (limit + 1,)
    try:
        with closing(_connect(state, read_only=True)) as db:
            # Bound malformed text before decoding either supported version.
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4096)
            db.row_factory = sqlite3.Row
            rows = db.execute(sql, params).fetchall()
    except (sqlite3.Error, OSError):
        raise HistoryError("Cannot read local job history.") from None
    return [_public_job(row) for row in rows[:limit]], len(rows) > limit
