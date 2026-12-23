"""Compare the rows of two PostgreSQL databases, then locate the ones that differ.

canonical.py handles pairs that involve MySQL or MariaDB.
"""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from finrecover.backup import postgres_environment
from finrecover.config import ConfigError
from finrecover.fingerprint import SESSION, capture
from finrecover.process import OperationError, run_tool

ROWS_PER_BUCKET = 500
MAX_BUCKETS = 16384
MAX_OPEN_BUCKETS = 20


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def database_uri(name: str) -> str:
    value = os.environ.get(name, "")
    if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name) or not value.strip():
        raise ConfigError(["Pass the names of two environment variables that hold database URIs."])
    return value


class Side:
    """One database, always read from the snapshot that its fingerprint used."""

    def __init__(self, name: str, work: Path, timeout: float):
        work.mkdir(mode=0o700)
        self.name, self.work, self.timeout = name, work, timeout
        self.env = postgres_environment(database_uri(name), work)
        self.snapshot = ""

    def open(self, stack: ExitStack, *, snapshot_only: bool = False) -> dict:
        captured = stack.enter_context(
            capture(self.env, self.work, self.timeout, None, snapshot_only=snapshot_only)
        )
        if captured is None:
            raise OperationError(
                f"Cannot read {self.name}. Check the address, SELECT permission on every table, "
                "PostgreSQL 11 or newer, a direct connection and the timeout."
            )
        self.snapshot, fingerprint = captured
        return fingerprint

    def query(self, statement: str) -> list:
        script = (
            "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
            f"SET TRANSACTION SNAPSHOT {_literal(self.snapshot)};\n{SESSION}"
            f"SET LOCAL statement_timeout = {max(1, int(self.timeout * 1000))};\n{statement};\n"
        )
        with TemporaryFile(dir=self.work) as stream:
            stream.write(script.encode())
            stream.seek(0)
            raw = run_tool(
                ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
                self.env,
                self.work,
                self.timeout,
                f"row search in {self.name}",
                stdin_file=stream,
                output_limit=64 * 1024 * 1024,
            )
        return [json.loads(line) for line in raw.decode("utf-8").splitlines()]

    def columns(self, schema: str, table: str) -> tuple[list, list]:
        relation = _literal(f"{_quote(schema)}.{_quote(table)}")
        [found] = self.query(
            "SELECT json_build_array("
            "(SELECT json_agg(json_build_array(attname, format_type(atttypid, atttypmod)) "
            f"ORDER BY attnum) FROM pg_attribute WHERE attrelid = {relation}::regclass "
            "AND attnum > 0 AND NOT attisdropped), "
            "(SELECT json_agg(attname ORDER BY array_position(indkey::int2[], attnum)) "
            "FROM pg_index JOIN pg_attribute ON attrelid = indrelid AND attnum = ANY(indkey) "
            f"WHERE indrelid = {relation}::regclass AND indisprimary))"
        )
        return found[0] or [], found[1] or []


def _both(pool: ThreadPoolExecutor, sides, function) -> list:
    return list(pool.map(function, sides))


def _changed(names: list[str], before: str, after: str) -> str:
    pairs = zip(names, before.split(","), after.split(","), strict=True)
    changed = [name for name, old, new in pairs if old != new]
    return f" ({', '.join(changed)})"


def _locate(pool, sides, schema: str, table: str, rows: int, limit: int) -> dict:
    found = {"only_first": [], "only_second": [], "changed": [], "note": None}
    (left, key), (right, other) = _both(pool, sides, lambda side: side.columns(schema, table))
    if left != right:
        found["note"] = "Columns, their types or their order differ, so rows were not matched."
        return found
    if not key or key != other:
        found["note"] = "No shared primary key, so the different rows cannot be named."
        return found
    if not limit:
        return found
    relation = f"ONLY {_quote(schema)}.{_quote(table)} r"
    identity = (
        "json_build_array(" + ", ".join(f"r.{_quote(name)}::text" for name in key) + ")::text"
    )
    content = 'hashtextextended((r.*)::text COLLATE "C", 0)'
    # Group rows by a hash of their key. Only groups that disagree are read in full.
    buckets = min(MAX_BUCKETS, rows // ROWS_PER_BUCKET + 1)
    bucket = f'abs(hashtextextended({identity} COLLATE "C", 1) % {buckets})'
    summary = (
        f"SELECT json_build_array({bucket}, count(*), sum({content}::numeric)::text) "
        f"FROM {relation} GROUP BY {bucket}"
    )
    first, second = (
        {row[0]: row[1:] for row in side}
        for side in _both(pool, sides, lambda side: side.query(summary))
    )
    unequal = sorted(b for b in first.keys() | second.keys() if first.get(b) != second.get(b))
    chosen = unequal[:MAX_OPEN_BUCKETS]
    # json_build_array takes at most 100 arguments, so concatenate the column hashes instead.
    names = [name for name, _ in left]
    hashes = " || ',' || ".join(
        f"coalesce(hashtextextended(r.{_quote(name)}::text COLLATE \"C\", 0)::text, '')"
        for name in names
    )
    detail = (
        f"SELECT json_build_array({identity}, {hashes}) FROM {relation} "
        f"WHERE {bucket} IN ({', '.join(map(str, chosen))})"
    )
    first, second = (dict(side) for side in _both(pool, sides, lambda side: side.query(detail)))
    exact = len(chosen) == len(unequal)
    for name, keys in (
        ("only_first", first.keys() - second.keys()),
        ("only_second", second.keys() - first.keys()),
        ("changed", {k for k in first.keys() & second.keys() if first[k] != second[k]}),
    ):
        exact = exact and len(keys) <= limit
        ordered = sorted(keys, key=lambda k: [(len(v), v) for v in json.loads(k)])
        found[name] = [
            ", ".join(f"{column}={value}" for column, value in zip(key, json.loads(k), strict=True))
            + (_changed(names, first[k], second[k]) if name == "changed" else "")
            for k in ordered[:limit]
        ]
    if not exact:
        found["note"] = "Showing some of the different rows. There are more."
    return found


def compare_databases(
    first: str,
    second: str,
    timeout: float,
    limit: int,
    schema: str | None = None,
    zone: str | None = None,
) -> dict:
    schemes = {database_uri(name).partition(":")[0] for name in (first, second)}
    if schemes & {"mysql", "mariadb"}:
        from finrecover.canonical import compare_engines

        return compare_engines(first, second, timeout, limit, schema, zone)
    if schema is not None or zone is not None:
        raise ConfigError(["--schema and --timezone apply only to pairs with MySQL or MariaDB."])
    with (
        TemporaryDirectory(prefix="finrecover-compare-") as temporary,
        ExitStack() as stack,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        work = Path(temporary)
        sides = [Side(first, work / "first", timeout), Side(second, work / "second", timeout)]
        prints = _both(pool, sides, lambda side: side.open(stack))
        left, right = ({(r[0], r[1]): r[2:] for r in item["tables"]} for item in prints)
        tables = []
        for schema, table in sorted(left.keys() | right.keys()):
            before, after = left.get((schema, table)), right.get((schema, table))
            entry = {
                "table": f"{schema}.{table}",
                "same": before == after,
                "rows": [before[0] if before else 0, after[0] if after else 0],
            }
            if before is None or after is None:
                absent = first if before is None else second
                entry |= {"only_first": [], "only_second": [], "changed": []}
                entry["note"] = f"The table does not exist in {absent}."
            elif before != after:
                rows = max(before[0], after[0])
                entry |= _locate(pool, sides, schema, table, rows, limit)
            tables.append(entry)
        # A managed server may add extensions. These do not change the verdict on the data.
        notes = [
            f"{kind} differ"
            for kind in sorted(prints[0]["schema"].keys() | prints[1]["schema"].keys())
            if prints[0]["schema"].get(kind) != prints[1]["schema"].get(kind)
        ]
        for field in ("encoding", "extensions", "large_objects"):
            if prints[0][field] != prints[1][field]:
                notes.append(f"{field.replace('_', ' ')} differ")
        same = all(t["same"] for t in tables)
        return {"same": same, "complete": True, "tables": tables, "schema": notes}
