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


class HistoryError(Exception):
    """Safe local history diagnostic."""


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


def _prepare_directory(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts or path == path.parent:
        raise HistoryError("Use an absolute private state directory.")
    for directory in (*reversed(path.parents), path):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            directory.mkdir(mode=0o700, exist_ok=True)
            info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid()):
            raise HistoryError("Unsafe history directory ancestry.")
        if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
            raise HistoryError("Unsafe writable history directory.")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise HistoryError("History requires an owned private directory.")


def _connect(state: Path) -> sqlite3.Connection:
    _prepare_directory(state)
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
        if not exists:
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
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=TIMEOUT)
        try:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise HistoryError("Unsupported history schema version.")
            objects = db.execute(
                "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY type,name"
            ).fetchall()
            if objects != [("index", "jobs_service_time", INDEX), ("table", "jobs", JOBS)]:
                raise HistoryError("Unrecognized history schema.")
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


class History:
    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def start(self, service: str, operation: str = "backup") -> str:
        if (
            not isinstance(service, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", service)
            or operation != "backup"
        ):
            raise HistoryError("Invalid job identity.")
        job_id = uuid.uuid4().hex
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
        try:
            with self._db:
                result = self._db.execute(
                    "UPDATE jobs SET status=?, finished_at=?, elapsed_ms=?, snapshot_id=?, "
                    "archive_bytes=?, archive_sha256=?, failure_code=? "
                    "WHERE job_id=? AND status='running'",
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
