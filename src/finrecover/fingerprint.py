"""Record what a dump should contain, for comparison after a later restore.

Hash sums detect damage and omissions. They do not authenticate a backup.
"""

import json
import os
import re
import selectors
import signal
import subprocess
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path

from finrecover.process import OperationError, ToolTimeout

# An exported PostgreSQL snapshot name, as pg_export_snapshot() returns it.
SNAPSHOT = re.compile("[0-9A-F]+-[0-9A-F]+-[0-9]+")
METHOD = "row-hash-sum-v1"
# The reader accepts manifests up to 1 MiB. Leave room for the other fields.
MAX_FINGERPRINT_BYTES = 1000 * 1024
HERE = Path(__file__).parent
SESSION = (HERE / "session.sql").read_text(encoding="utf-8")
SCRIPT = (HERE / "fingerprint.sql").read_text(encoding="utf-8")
HOLD = SCRIPT.partition("-- session.sql")[0] + "SELECT to_json(pg_export_snapshot());\n\\echo END\n"
SCRIPT = SCRIPT.replace("-- session.sql is inserted here.\n", SESSION)
KINDS = {"relations", "columns", "constraints", "triggers", "policies", "functions", "enums"}


def _count(value) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _matches(pattern: str, value) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def valid_fingerprint(value) -> bool:
    """Check stored structure only. A valid record is not proof of a good backup."""
    if not isinstance(value, dict) or value.keys() != {
        "method",
        "server_version_num",
        "encoding",
        "large_objects",
        "extensions",
        "tables",
        "schema",
    }:
        return False
    tables, schema = value["tables"], value["schema"]
    return (
        value["method"] == METHOD
        and _count(value["server_version_num"])
        and _matches("[A-Za-z0-9_]{1,63}", value["encoding"])
        and _count(value["large_objects"])
        and isinstance(value["extensions"], list)
        and all(isinstance(name, str) for name in value["extensions"])
        and isinstance(tables, list)
        and all(
            isinstance(row, list)
            and len(row) == 4
            and isinstance(row[0], str)
            and isinstance(row[1], str)
            and _count(row[2])
            and _matches("0|-?[1-9][0-9]{0,39}", row[3])
            for row in tables
        )
        and len({(row[0], row[1]) for row in tables}) == len(tables)
        and isinstance(schema, dict)
        and schema.keys() <= KINDS
        and all(
            isinstance(item, list)
            and len(item) == 2
            and _count(item[0])
            and _matches("[0-9a-f]{64}", item[1])
            for item in schema.values()
        )
    )


def _parse(raw: bytes) -> tuple[str, dict]:
    try:
        first, *rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]
        label, snapshot, version, encoding, large_objects, extensions = first
        if label != "database" or not _matches(SNAPSHOT.pattern, snapshot):
            raise ValueError
        result = {
            "method": METHOD,
            "server_version_num": version,
            "encoding": encoding,
            "large_objects": large_objects,
            "extensions": extensions,
            "tables": [row[1:] for row in rows if row[0] == "table"],
            "schema": {row[1]: row[2:] for row in rows if row[0] == "schema"},
        }
        if len(rows) != len(result["tables"]) + len(result["schema"]) or not valid_fingerprint(
            result
        ):
            raise ValueError
        return snapshot, result
    except (ValueError, TypeError, LookupError, RecursionError):
        raise OperationError("PostgreSQL returned an invalid backup fingerprint.") from None


def _stop(process: subprocess.Popen) -> None:
    # EOF ends an idle session. SIGINT makes psql cancel a query still running
    # on the server, which killing the client alone would not do.
    with suppress(OSError):
        process.stdin.close()
    with suppress(ProcessLookupError):
        process.send_signal(signal.SIGINT)
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    process.stdout.close()


def response_chunks(process, deadline):
    """Read one psql response, which the script ends with a line holding END."""
    tail = b""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise ToolTimeout("Fingerprint capture timed out.")
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                raise OperationError("psql ended before the fingerprint was complete.")
            data = tail + chunk
            if data.endswith(b"END\n"):
                yield data[:-4]
                return
            yield data[:-4]
            tail = data[-4:]


@contextmanager
def capture(
    env: dict[str, str],
    work: Path,
    timeout: float,
    lock_fd: int | None,
    command: Sequence[str] = ("psql",),
    *,
    snapshot_only: bool = False,
) -> Iterator[tuple[str, dict] | None]:
    """Yield a held snapshot and its fingerprint, or None if one cannot be taken.

    An unavailable fingerprint must never cost the operator a backup. The caller
    reports it and takes an ordinary dump. A command prefix selects another client.
    """
    try:
        process = subprocess.Popen(
            [
                *command,
                "-XqAtw",
                "-v",
                f"limit_ms={max(1, int(timeout * 1000))}",
                "-f",
                "-",
            ],
            cwd=work,
            env=env,
            # An orphaned session must keep the service lock, like other tools.
            pass_fds=() if lock_fd is None else (lock_fd,),
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        yield None
        return
    try:
        captured = None
        try:
            # The script fits in a pipe buffer. The open pipe then keeps the session alive.
            with suppress(BrokenPipeError):
                process.stdin.write((HOLD if snapshot_only else SCRIPT).encode())
                process.stdin.flush()
            data = bytearray()
            for chunk in response_chunks(process, time.monotonic() + timeout):
                data += chunk
                if len(data) > MAX_FINGERPRINT_BYTES:
                    raise OperationError("Backup fingerprint exceeds its size limit.")
            captured = (json.loads(data), {}) if snapshot_only else _parse(bytes(data))
        except (OperationError, ValueError):
            # Release its locks before the ordinary dump starts.
            _stop(process)
        yield captured
    finally:
        _stop(process)
