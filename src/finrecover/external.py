"""Verify a PostgreSQL dump that another tool made, from a local file or a Restic repository.

Many teams already run `pg_dump | restic backup --stdin` or back up a dump file from
cron. Others only keep the dump file. This checks those backups without changing how
they are made: the file is copied, or read from the snapshot with Restic's read-only
commands, restored into the same
disposable container that `verify` uses, and every table is compared with the
rows the dump itself contains. FinRecover did not observe the source database, so
this proves the dump restores completely, not that it matched the source.
"""

import gzip
import hashlib
import os
import re
import stat
import tarfile
import time
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from finrecover.artifact import MAX_ARCHIVE_BYTES, strict_json
from finrecover.backup import service_lock, tool_environment
from finrecover.config import ConfigError
from finrecover.fingerprint import capture
from finrecover.process import OperationError, ToolTimeout, run_tool
from finrecover.recheck import FAILED, MAX_DIFFERENCES, UNSUPPORTED, read_contents
from finrecover.sandbox import sandbox
from finrecover.track import SHRUNK, Track, find_drops, load, save

RESTORABLE = "RESTORABLE"


class DamagedDump(OperationError):
    """The dump is unreadable past its header: the backup itself is bad."""


class UncountableDump(OperationError):
    """The dump holds table data in a form whose rows FinRecover cannot count."""


# The operator's own Restic setup, for any backend Restic supports. Only Restic
# reads these; they never reach PostgreSQL, Docker or the output.
PASS_PREFIXES = ("RESTIC_", "AWS_", "B2_", "AZURE_", "GOOGLE_", "OS_", "ST_", "RCLONE_")
PASS_NAMES = ("SSH_AUTH_SOCK",)
# pg_dump writes these comments before each object and at the very end.
SECTION = re.compile(rb"-- (Data for )?Name: .*; Type: ([A-Z ]+); Schema: ")
PLAIN_END = b"-- PostgreSQL database dump complete"
COPY_HEADER = re.compile(rb"COPY (.+?)(?: \(.*\))? FROM stdin;")
IDENT = r'(?:[A-Za-z_][A-Za-z0-9_$]*|"(?:[^"]|"")+")'
QUALIFIED = re.compile(rf"({IDENT})\.({IDENT})")
CUSTOM, TAR, PLAIN = "custom", "tar", "plain"
# Roles that a plain dump may name and that always exist or are keywords.
BUILTIN_ROLES = {"public", "postgres", "current_user", "session_user", "current_role"}


def restic_environment(work: Path) -> dict[str, str]:
    env = tool_environment(work)
    for name, value in os.environ.items():
        if name.startswith(PASS_PREFIXES) or name in PASS_NAMES:
            env[name] = value
    # sftp and cloud SDKs read keys and settings from the real home directory.
    if "HOME" in os.environ:
        env["HOME"] = os.environ["HOME"]
    if not {"RESTIC_REPOSITORY", "RESTIC_REPOSITORY_FILE"} & env.keys():
        raise ConfigError(["Set RESTIC_REPOSITORY (or RESTIC_REPOSITORY_FILE) as for restic."])
    if not {"RESTIC_PASSWORD", "RESTIC_PASSWORD_FILE", "RESTIC_PASSWORD_COMMAND"} & env.keys():
        raise ConfigError(["Set RESTIC_PASSWORD_FILE (or another restic password variable)."])
    env["RESTIC_PROGRESS_FPS"] = "0"
    return env


def restic(*args: str) -> list[str]:
    # --no-lock: never write to the repository, so read-only and append-only access work.
    return ["restic", "--no-lock", "--no-cache", "--json", *args]


def contains(item: dict, path: str) -> bool:
    """Whether a snapshot was taken of this file or of a directory above it."""
    paths = item.get("paths")
    if not isinstance(paths, list):
        return False
    return any(
        isinstance(root, str) and (path == root or path.startswith(root.rstrip("/") + "/"))
        for root in paths
    )


def snapshot_instant(item: dict) -> datetime:
    """Restic keeps each host's own UTC offset, so the text does not sort by time."""
    try:
        instant = datetime.fromisoformat(item["time"])
    except ValueError:
        instant = None
    if instant is None or instant.tzinfo is None:
        raise OperationError("Restic returned a snapshot time FinRecover cannot read.")
    return instant


def choose_snapshot(records, requested: str | None, path: str) -> dict:
    if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
        raise OperationError("Restic returned an unexpected snapshot list.")
    snapshots = [
        item
        for item in records
        if isinstance(item.get("id"), str)
        and re.fullmatch("[0-9a-f]{64}", item["id"])
        and isinstance(item.get("time"), str)
    ]
    if requested is None:
        snapshots = [item for item in snapshots if contains(item, path)]
    else:
        if not re.fullmatch("[0-9a-f]{8,64}", requested):
            raise ConfigError(["Snapshot IDs have 8 to 64 lowercase hexadecimal characters."])
        snapshots = [item for item in snapshots if item["id"].startswith(requested)]
        if len(snapshots) > 1:
            raise OperationError("Ambiguous snapshot ID. Use more characters.")
    if not snapshots:
        raise OperationError("No snapshot in the repository contains that file.")
    chosen = max(snapshots, key=snapshot_instant)
    return {"snapshot_id": chosen["id"], "snapshot_time": chosen["time"]}


def download(env, work: Path, timeout: float, lock_fd, snapshot: str, path: str) -> Path:
    """Copy one file out of the snapshot into a private file, within the size policy."""
    target = work / "dump"
    with open(target, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as stream:

        def write(chunk: bytes) -> None:
            if stream.tell() + len(chunk) > MAX_ARCHIVE_BYTES:
                raise OperationError("The file exceeds the 32 GiB size policy.")
            stream.write(chunk)

        try:
            run_tool(
                ["restic", "--no-lock", "--no-cache", "dump", snapshot, path],
                env,
                work,
                timeout,
                "file download from Restic",
                lock_fd,
                stdout_chunk=write,
            )
        except ToolTimeout:
            raise
        except OperationError:
            raise OperationError(
                "Restic could not read that file from the snapshot. Check --file against "
                "`restic ls` output; files backed up from stdin are at /<stdin-filename>."
            ) from None
    if target.stat().st_size == 0:
        raise OperationError("The file in the snapshot is empty.")
    return target


def copy_local(source: Path, work: Path) -> tuple[Path, str]:
    """Copy a local dump into a private file, so the original is only ever read."""
    target = work / "dump"
    try:
        # O_NONBLOCK: opening a named pipe must not wait for a writer.
        stream = open(source, "rb", opener=lambda p, f: os.open(p, f | os.O_NONBLOCK))
    except IsADirectoryError:
        raise ConfigError(
            ["--local needs one file. Directory-format dumps are not supported."]
        ) from None
    except OSError:
        raise OperationError(
            "Cannot read the --local file. Check the path and permissions."
        ) from None
    with stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ConfigError(["--local needs a regular file."])
        if before.st_size == 0:
            raise OperationError("The file is empty. pg_dump may have failed.")
        if before.st_size > MAX_ARCHIVE_BYTES:
            raise OperationError("The file exceeds the 32 GiB size policy.")
        with open(target, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as sink:
            while chunk := stream.read(1024 * 1024):
                if sink.tell() + len(chunk) > MAX_ARCHIVE_BYTES:
                    raise OperationError("The file exceeds the 32 GiB size policy.")
                sink.write(chunk)
        after = os.fstat(stream.fileno())
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise OperationError(
            "The file changed while it was read. Run this after the backup has finished."
        )
    modified = datetime.fromtimestamp(before.st_mtime).astimezone()
    return target, modified.isoformat(timespec="seconds")


def decompress(path: Path) -> Path:
    with open(path, "rb") as probe:
        if probe.read(2) != b"\x1f\x8b":
            return path
    plain = path.with_name("dump.unpacked")
    with (
        gzip.open(path, "rb") as source,
        open(plain, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as sink,
    ):
        while chunk := _unpack(source):
            if sink.tell() + len(chunk) > MAX_ARCHIVE_BYTES:
                raise OperationError("The unpacked file exceeds the 32 GiB size policy.")
            sink.write(chunk)
    path.unlink()
    return plain


def _unpack(source: gzip.GzipFile) -> bytes:
    try:
        return source.read(1024 * 1024)
    except (EOFError, zlib.error, gzip.BadGzipFile):
        raise DamagedDump("The gzip file is damaged or truncated.") from None


def detect_format(path: Path) -> str:
    with open(path, "rb") as probe:
        head = probe.read(8192)
    if head.startswith(b"PGDMP"):
        return CUSTOM
    if head[257:262] == b"ustar" and b"toc.dat" in head[:100]:
        return TAR
    if b"PostgreSQL database dump" in head[:2048]:
        return PLAIN
    raise ConfigError(
        [
            "The file is not a pg_dump archive (custom or tar) or a plain pg_dump SQL file. "
            "Directory-format dumps and pg_dumpall output are not supported."
        ]
    )


def check_tar(path: Path) -> None:
    """Reject a cut tar archive here: pg_restore never returns when it reads one from stdin."""
    try:
        with tarfile.open(path, "r:") as archive:
            end = 0
            for member in archive:
                end = member.offset_data + (member.size + 511) // 512 * 512
    except tarfile.TarError:
        raise DamagedDump("The tar archive is damaged or truncated.") from None
    # A complete archive ends with empty blocks, so a cut between two members shows as well.
    with open(path, "rb") as stream:
        stream.seek(end)
        if stream.read(512) != b"\0" * 512:
            raise DamagedDump("The tar archive is damaged or truncated.")


def unquote(identifier: str) -> str:
    if identifier.startswith('"'):
        return identifier[1:-1].replace('""', '"')
    return identifier.lower()


def table_key(qualified: str) -> tuple[str, str]:
    match = QUALIFIED.fullmatch(qualified)
    if not match:
        raise OperationError("The dump contains a table name FinRecover cannot read.")
    return unquote(match.group(1)), unquote(match.group(2))


class RowCounter:
    """Count COPY rows per table in plain SQL, the same text pg_restore -f - writes."""

    def __init__(self):
        self.counts: dict[tuple[str, str], int] = {}
        self.table: tuple[str, str] | None = None
        self.tail = b""
        self.in_data = False
        self.uncountable = False

    def feed(self, chunk: bytes) -> None:
        lines = (self.tail + chunk).split(b"\n")
        self.tail = lines.pop()
        for line in lines:
            self.line(line)

    def line(self, line: bytes) -> None:
        if self.table is not None:
            if line == b"\\.":
                self.table = None
            else:
                self.counts[self.table] += 1
            return
        match = COPY_HEADER.fullmatch(line)
        if match:
            self.table = table_key(match.group(1).decode("utf-8"))
            if self.table in self.counts:
                raise OperationError("The dump contains duplicate table data.")
            self.counts[self.table] = 0
        elif section := SECTION.match(line):
            self.in_data = section.group(2) == b"TABLE DATA"
        elif self.in_data and line.startswith((b"INSERT INTO ", b"COPY ")):
            # Outside a data section these can be lines of a function body.
            self.uncountable = True

    def finish(self) -> dict[tuple[str, str], int]:
        if self.tail:
            self.line(self.tail)
            self.tail = b""
        if self.table is not None:
            raise DamagedDump("The dump ends inside table data; it is truncated.")
        if self.uncountable:
            raise UncountableDump(
                "The dump stores rows as INSERT statements or in another form FinRecover cannot "
                "count, so it was not judged. Make it without --inserts, --column-inserts and "
                "--rows-per-insert."
            )
        return self.counts


def _role_names(text: str) -> Iterator[str]:
    for match in re.finditer(rf"OWNER TO ({IDENT})", text):
        yield match.group(1)
    for match in re.finditer(rf"FOR ROLE ({IDENT})", text):
        yield match.group(1)
    for line in re.findall(r"^(?:GRANT|REVOKE) .*$", text, re.M):
        target = re.search(r" (?:TO|FROM) (.+?)(?: WITH GRANT OPTION| GRANTED BY .*)?;$", line)
        if target:
            yield from (part.strip() for part in target.group(1).split(","))


@contextmanager
def plain_contents(path: Path) -> Iterator[dict]:
    """Read version, encoding, extensions, policies, roles and row counts in one pass."""
    counter = RowCounter()
    versions, extensions, roles = [], set(), set()
    found = {"policies": False, "encoding": "UTF8"}
    complete = False
    with open(path, "rb") as stream:
        for raw in stream:
            line = raw.rstrip(b"\n")
            if counter.table is not None:
                counter.line(line)
                continue
            counter.line(line)
            if line.rstrip() == PLAIN_END:
                complete = True
            text = line.decode("utf-8", "replace")
            if text.startswith("\\connect"):
                raise ConfigError(
                    ["Dumps made with --create or pg_dumpall switch databases; not supported."]
                )
            if version := re.match(r"-- Dumped (?:from database|by pg_dump) version (\d+)", text):
                versions.append(int(version.group(1)))
            elif encoding := re.match(r"SET client_encoding = '([A-Za-z0-9_]+)';", text):
                found["encoding"] = encoding.group(1)
            elif extension := re.match(r"CREATE EXTENSION IF NOT EXISTS (\S+)", text):
                extensions.add(unquote(extension.group(1)))
            elif text.startswith("CREATE POLICY"):
                found["policies"] = True
            if "OWNER TO" in text or "FOR ROLE" in text or text.startswith(("GRANT", "REVOKE")):
                roles.update(unquote(name) for name in _role_names(text))
    if len(versions) != 2:
        raise OperationError("Cannot read the PostgreSQL version of this dump.")
    if not complete and counter.table is None:
        # Cut between statements, the rest still restores without an error.
        raise DamagedDump("The dump ends before pg_dump's closing line; it is truncated.")
    counts = counter.finish()
    yield {
        "major": max(versions),
        "encoding": found["encoding"],
        "extensions": extensions,
        "policies": found["policies"],
        "roles": sorted(roles - BUILTIN_ROLES),
        "counts": counts,
    }


@contextmanager
def archive_contents(path: Path, work: Path, timeout: float, lock_fd) -> Iterator[dict]:
    env = tool_environment(work)

    def read(command: list[str], stage: str, **kwargs) -> bytes:
        with open(path, "rb") as archive:
            return run_tool(
                command, env, work, timeout, stage, lock_fd, stdin_file=archive, **kwargs
            )

    try:
        listing = read(["pg_restore", "--list"], "archive listing")
    except ToolTimeout:
        raise
    except OperationError:
        # Damage cannot be told apart from an archive newer than the local pg_restore.
        raise OperationError(
            "pg_restore could not read this archive. It is damaged, or a newer pg_dump made it "
            "than the local pg_restore can read; install a matching PostgreSQL client."
        ) from None
    major, extensions, policies = read_contents(listing)
    encoding = re.search(rb"^; +Encoding: ([A-Za-z0-9_]+)", listing, re.M)
    counter = RowCounter()
    try:
        read(["pg_restore", "--data-only", "--file=-"], "archive data", stdout_chunk=counter.feed)
    except ToolTimeout:
        raise
    except OperationError:
        # The table of contents was readable, so the table data itself is damaged.
        raise DamagedDump(
            "The archive is damaged or truncated; its table data is unreadable."
        ) from None
    yield {
        "major": major,
        "encoding": encoding.group(1).decode() if encoding else "UTF8",
        "extensions": extensions,
        "policies": policies,
        "roles": [],
        "counts": counter.finish(),
    }


def compare_counts(expected: dict, observed_tables: list) -> list[str]:
    observed = {(row[0], row[1]): row[2] for row in observed_tables}
    differences = []
    for key in sorted(expected):
        name = ".".join(key)
        if key not in observed:
            differences.append(f"table {name}: missing after restore")
        elif observed[key] != expected[key]:
            differences.append(
                f"table {name}: {expected[key]} rows in the dump, {observed[key]} restored"
            )
    return differences


def _sql_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def verify_external(
    path: str,
    state: Path,
    timeout: float,
    snapshot: str | None = None,
    host: str | None = None,
    tag: str | None = None,
    track: Track | None = None,
) -> dict:
    """Restore one dump file from a Restic snapshot into a new disposable container."""
    if not path.startswith("/") or "\0" in path:
        raise ConfigError(["--file must be the absolute path of the file inside the snapshot."])
    if track and snapshot:
        raise ConfigError(["--track follows the newest snapshot; do not give --snapshot."])
    state = state.absolute()
    with (
        service_lock(state, "_external", "recovery") as (directory, lock_fd),
        TemporaryDirectory(dir=directory, prefix="external-") as temporary,
    ):
        work = Path(temporary)
        env = restic_environment(work)
        filters = [*(["--host", host] if host else []), *(["--tag", tag] if tag else [])]
        records = strict_json(
            run_tool(restic("snapshots", *filters), env, work, timeout, "snapshot list", lock_fd)
        )
        result = {**choose_snapshot(records, snapshot, path), "file": path, "differences": []}
        previous = load(directory, track, result["snapshot_time"]) if track else None
        dump = download(env, work, timeout, lock_fd, result["snapshot_id"], path)
        result = _verify_dump(directory, work, dump, timeout, lock_fd, result)
        counts = result.pop("counts", None)
        if track and result["outcome"] == RESTORABLE:
            return _follow(directory, track, previous, counts, result)
        return result


def verify_local(path: str, state: Path, timeout: float, track: Track | None = None) -> dict:
    """Restore one local dump file into a new disposable container. Restic is not used."""
    if not path or "\0" in path:
        raise ConfigError(["--local must be the path of a dump file."])
    state = state.absolute()
    with (
        service_lock(state, "_external", "recovery") as (directory, lock_fd),
        TemporaryDirectory(dir=directory, prefix="external-") as temporary,
    ):
        work = Path(temporary)
        dump, modified = copy_local(Path(path), work)
        result = {"file": path, "modified": modified, "differences": []}
        previous = load(directory, track, modified) if track else None
        result = _verify_dump(directory, work, dump, timeout, lock_fd, result)
        counts = result.pop("counts", None)
        if track and result["outcome"] == RESTORABLE:
            return _follow(directory, track, previous, counts, result)
        return result


def _follow(directory, track: Track, previous, counts: dict[str, int], result: dict) -> dict:
    """Compare a dump that restored with the last accepted one, and accept it if it held up."""
    dump_time = result.get("snapshot_time") or result["modified"]
    drops = find_drops(track, previous["tables"], counts) if previous else []
    result["track"] = {
        "name": track.name,
        "previous": previous["dump_time"] if previous else None,
        "drops": drops,
    }
    if drops:
        # The earlier counts stay, so every later run reports this until someone accepts it.
        reason = (
            "The dump restores completely, but holds less data than the last accepted one. "
            "If that is intended, run once with --accept."
        )
        return {**result, "outcome": SHRUNK, "message": reason}
    save(directory, track, dump_time, counts)
    return result


def _verify_dump(directory, work, dump, timeout, lock_fd, result) -> dict:
    try:
        dump = decompress(dump)
        digest = hashlib.sha256()
        with open(dump, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        result["sha256"] = digest.hexdigest()
        kind = detect_format(dump)
        result["format"] = kind
        if kind == PLAIN:
            opened = plain_contents(dump)
        else:
            if kind == TAR:
                check_tar(dump)
            opened = archive_contents(dump, work, timeout, lock_fd)
        with opened as contents:
            result["postgres_major"] = contents["major"]
            if not contents["counts"]:
                # An empty table still has a data section, so this dump holds definitions only.
                reason = (
                    "The dump holds no table data, so there is nothing to compare. "
                    "Was it made with --schema-only?"
                )
                return {**result, "outcome": UNSUPPORTED, "message": reason}
            return _restore(directory, work, dump, kind, contents, timeout, lock_fd, result)
    except DamagedDump as exc:
        return {**result, "outcome": FAILED, "message": str(exc)}
    except UncountableDump as exc:
        return {**result, "outcome": UNSUPPORTED, "message": str(exc)}


def _restore(directory, work, dump, kind, contents, timeout, lock_fd, result) -> dict:
    with sandbox(contents["major"], directory, work, timeout, lock_fd) as target:
        result["image_id"] = target.image
        available = target.run(
            "extension check", "psql", "-XAtqc", "SELECT name FROM pg_available_extensions"
        )
        missing = sorted(contents["extensions"] - set(available.decode().split()))
        if missing:
            reason = (
                f"The postgres:{contents['major']} image lacks extensions: {', '.join(missing)}."
            )
            return {**result, "outcome": UNSUPPORTED, "message": reason}
        encoding = contents["encoding"]
        locale = "C.UTF-8" if encoding == "UTF8" else "C"
        target.run(
            "sandbox database",
            "createdb",
            "-T",
            "template0",
            "-E",
            encoding,
            "--locale",
            locale,
            "restored",
        )
        if contents["roles"]:
            # Plain dumps assign owners and grants. Empty stand-in roles exist only
            # inside the disposable container.
            script = "".join(
                f"CREATE ROLE {_sql_identifier(name)} NOLOGIN;" for name in contents["roles"]
            )
            target.run("sandbox roles", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", script)
        if kind == PLAIN:
            command = (
                "psql",
                "-Xq",
                "-v",
                "ON_ERROR_STOP=1",
                "--single-transaction",
                "-d",
                "restored",
            )
        else:
            command = (
                "pg_restore",
                "--single-transaction",
                "--exit-on-error",
                "--no-owner",
                "--no-privileges",
                "--no-subscriptions",
                "--dbname=restored",
            )
        started = time.monotonic_ns()
        try:
            with open(dump, "rb") as stream:
                target.run("restore", *command, stdin_file=stream)
        except ToolTimeout:
            raise
        except OperationError:
            if not target.alive():
                raise OperationError(
                    "The disposable container stopped during restore. The backup was not judged. "
                    "Check Docker memory and disk space."
                ) from None
            if contents["policies"]:
                reason = "Restore failed. Row security policies may name roles not in the dump."
                return {**result, "outcome": UNSUPPORTED, "message": reason}
            reason = (
                "PostgreSQL rejected the dump. Reproduce with pg_restore or psql on a scratch "
                "server for details. Missing locales or a full disk can also cause this."
            )
            return {**result, "outcome": FAILED, "message": reason}
        finished = time.monotonic_ns()
        result["restore_seconds"] = round((finished - started) / 1e9, 3)
        command = target.command("psql", "-d", "restored")
        with capture(target.env, work, timeout, lock_fd, command) as captured:
            if captured is None:
                raise OperationError("Cannot read the restored database.")
            observed = captured[1]
    differences = compare_counts(contents["counts"], observed["tables"])
    if differences:
        result["differences"] = differences[:MAX_DIFFERENCES]
        reason = f"{len(differences)} tables differ from the dump."
        return {**result, "outcome": FAILED, "message": reason}
    return {
        **result,
        "outcome": RESTORABLE,
        "tables": len(contents["counts"]),
        "rows": sum(contents["counts"].values()),
        "counts": {".".join(key): rows for key, rows in contents["counts"].items()},
        "message": (
            "Every table holds as many rows as the dump. FinRecover did not see the source "
            "database, so changes made before the dump cannot be detected."
        ),
    }
