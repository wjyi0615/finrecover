"""Remember the row counts of the last accepted check and notice when a later dump holds less.

A dump that lost a table before it was made still restores completely, so one check cannot
see the loss. Comparing with an earlier dump can, without connecting to the source database.
Only table names and row counts are kept, never row contents.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import NamedTemporaryFile

from finrecover.config import ConfigError
from finrecover.process import OperationError

SHRUNK = "SHRUNK"
DEFAULT_MAX_DROP = 20.0
VERSION = 1


@dataclass(frozen=True)
class Track:
    name: str
    max_drop: float = DEFAULT_MAX_DROP
    ignore: tuple[str, ...] = ()
    accept: bool = False

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", self.name):
            raise ConfigError(
                ["--track takes a name of lowercase letters, digits, - and _, such as shop."]
            )
        # Also refuses NaN, which would make every comparison pass.
        if not 0 <= self.max_drop <= 100:
            raise ConfigError(["--max-drop must be a percentage from 0 to 100."])


def _path(directory: Path, track: Track) -> Path:
    return directory / f"track-{track.name}.json"


def load(directory: Path, track: Track, dump_time: str) -> dict | None:
    """Return the last accepted check, or None on the first one or with --accept."""
    if track.accept:
        return None
    path = _path(directory, track)
    try:
        with open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW)) as stream:
            raw = stream.read()
    except FileNotFoundError:
        return None
    try:
        record = json.loads(raw)
        tables = record["tables"]
        if record["version"] != VERSION or not all(
            isinstance(name, str) and type(rows) is int and rows >= 0
            for name, rows in tables.items()
        ):
            raise ValueError
        older = datetime.fromisoformat(dump_time) < datetime.fromisoformat(record["dump_time"])
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        # Never treat a damaged record as a first check: that would report success.
        raise OperationError(
            f"The saved row counts of '{track.name}' are unreadable. "
            "Run once with --accept to replace them."
        ) from None
    if older:
        raise OperationError(
            f"This dump is older than the last one accepted for '{track.name}', so it was not "
            "checked. Is the newest backup missing? Use --accept if this is intended."
        )
    return record


def save(directory: Path, track: Track, dump_time: str, tables: dict[str, int]) -> None:
    record = {"version": VERSION, "dump_time": dump_time, "tables": tables}
    # Replaced in one step, so an interrupted run leaves the earlier record intact.
    with NamedTemporaryFile("w", dir=directory, prefix="track-", delete=False) as stream:
        try:
            json.dump(record, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(stream.name, _path(directory, track))
        except BaseException:
            os.unlink(stream.name)
            raise


def find_drops(track: Track, before: dict[str, int], now: dict[str, int]) -> list[str]:
    drops = []
    for name, rows in sorted(before.items()):
        if any(fnmatchcase(name, pattern) for pattern in track.ignore):
            continue
        if name not in now:
            drops.append(f"table {name}: no data in the dump, had {rows:,} rows")
        elif (rows - now[name]) * 100 > rows * track.max_drop:
            percent = (rows - now[name]) * 100 / rows
            drops.append(f"table {name}: {rows:,} -> {now[name]:,} rows (-{percent:.1f}%)")
    return drops
