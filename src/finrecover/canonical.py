"""Compare rows across engines that store and print the same value differently.

Each engine renders a value in one agreed form before hashing, for example 1.50 as 1.5
and a boolean as 0 or 1. A column with no exact common form is reported as not compared.
"""

import re
import ssl
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, unquote, urlsplit

import pymysql

from finrecover.compare import MAX_BUCKETS, MAX_OPEN_BUCKETS, ROWS_PER_BUCKET, Side, database_uri
from finrecover.config import ConfigError
from finrecover.process import OperationError

# Forms that every engine renders identically.
SHARED = {"number", "text", "bytes", "date", "datetime", "instant", "time"}


@dataclass
class Column:
    name: str
    form: str
    type: str
    # Set when an instant is compared with a date and time that has no zone.
    zone: str | None = None


@dataclass
class Table:
    schema: str
    name: str
    columns: dict[str, Column] = field(default_factory=dict)
    key: list[str] = field(default_factory=list)


class Postgres(Side):
    label = "PostgreSQL"
    FORMS = {
        "bool": "number",
        "int2": "number",
        "int4": "number",
        "int8": "number",
        "numeric": "number",
        "text": "text",
        "varchar": "text",
        "bpchar": "text",
        "citext": "text",
        "uuid": "text",
        "bytea": "bytes",
        "date": "date",
        "timestamp": "datetime",
        "timestamptz": "instant",
        "time": "time",
    }

    def connect(self, stack: ExitStack) -> None:
        self.open(stack, snapshot_only=True)

    def tables(self) -> list[Table]:
        rows = self.query(
            "SELECT json_build_array(n.nspname, c.relname, a.attname, "
            "CASE WHEN b.typtype = 'e' THEN 'text' ELSE b.typname END, "
            "array_position(i.indkey::int2[], a.attnum)) "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped "
            "JOIN pg_type t ON t.oid = a.atttypid "
            "JOIN pg_type b ON b.oid = CASE WHEN t.typtype = 'd' THEN t.typbasetype ELSE t.oid END "
            "LEFT JOIN pg_index i ON i.indrelid = c.oid AND i.indisprimary "
            # MySQL shows a partitioned table as one table, so read it through its parent.
            "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition "
            "AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
            "ORDER BY n.nspname, c.relname, a.attnum"
        )
        return _collect((*row[:4], self.FORMS.get(row[3], "other"), row[4]) for row in rows)

    def relation(self, table: Table) -> str:
        return f"{self.quote(table.schema)}.{self.quote(table.name)} r"

    @staticmethod
    def quote(name: str) -> str:
        return '"' + name.replace('"', '""') + '"'

    def text(self, column: Column) -> str:
        value = f"r.{self.quote(column.name)}"
        if column.type == "bool":
            return f"({value}::int)::text"
        if column.form == "number":
            digits = f"{value}::text"
            return (
                f"CASE WHEN position('.' IN {digits}) > 0 "
                f"THEN rtrim(rtrim({digits}, '0'), '.') ELSE {digits} END"
            )
        if column.form == "bytes":
            return f"encode({value}, 'hex')"
        formats = {
            "date": "YYYY-MM-DD",
            "datetime": "YYYY-MM-DD HH24:MI:SS.US",
            "instant": "YYYY-MM-DD HH24:MI:SS.US",
            "time": "HH24:MI:SS.US",
        }
        if column.zone:
            # A bare offset string would follow the POSIX sign convention, which is reversed.
            kind = "INTERVAL " if column.zone[0] in "+-" else ""
            value = f"({value} AT TIME ZONE {kind}'{column.zone}')"
        if column.form in formats:
            return f"to_char({value}, '{formats[column.form]}')"
        return f"{value}::text"

    def digest(self, columns: list[Column]) -> str:
        # A value without a common rendering, such as infinity, must not vanish from the sum.
        parts = [
            f"CASE WHEN r.{self.quote(c.name)} IS NULL THEN 'N' "
            f"ELSE coalesce(md5(convert_to({self.text(c)}, 'UTF8')), 'X') END"
            for c in columns
        ]
        return self._number(" || ".join(parts))

    @staticmethod
    def _number(text: str) -> str:
        return f"('x' || substr(md5({text}), 1, 15))::bit(60)::bigint"

    def rows(self, columns: list[str], source: str) -> list[list]:
        return self.query(f"SELECT json_build_array({', '.join(columns)}) FROM {source}")

    @staticmethod
    def total(value: str) -> str:
        return f"sum({value}::numeric)::text"


class MySQL:
    label = "MySQL"
    FORMS = {
        **dict.fromkeys(
            ("tinyint", "smallint", "mediumint", "int", "bigint", "decimal", "year"), "number"
        ),
        **dict.fromkeys(
            ("char", "varchar", "tinytext", "text", "mediumtext", "longtext", "enum", "uuid"),
            "text",
        ),
        **dict.fromkeys(
            ("binary", "varbinary", "tinyblob", "blob", "mediumblob", "longblob"), "bytes"
        ),
        "date": "date",
        "datetime": "datetime",
        "timestamp": "instant",
        "time": "time",
    }

    def __init__(self, name: str, work: Path, timeout: float):
        self.name, self.timeout = name, timeout
        try:
            uri = urlsplit(database_uri(name))
            query = parse_qs(uri.query, strict_parsing=True) if uri.query else {}
            [mode] = query.get("sslmode", ["prefer"])
            self.options = {
                "host": uri.hostname,
                "port": uri.port or 3306,
                "user": unquote(uri.username or ""),
                "password": unquote(uri.password or ""),
                "database": unquote(uri.path[1:]),
            }
            if (
                set(query) - {"sslmode"}
                or mode not in {"disable", "prefer", "require", "verify-full"}
                or not all(self.options.values())
            ):
                raise ValueError
        except ValueError:
            raise ConfigError(
                [
                    "Invalid MySQL URI; use mysql://USER:PASSWORD@HOST:3306/DATABASE with an "
                    "optional sslmode of disable, prefer, require or verify-full."
                ]
            ) from None
        if mode == "disable":
            self.options["ssl_disabled"] = True
        elif mode != "prefer":
            context = ssl.create_default_context()
            if mode == "require":
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            self.options["ssl"] = context

    def connect(self, stack: ExitStack) -> None:
        try:
            self.connection = stack.enter_context(
                closing(
                    pymysql.connect(
                        **self.options,
                        charset="utf8mb4",
                        connect_timeout=10,
                        read_timeout=max(1, int(self.timeout)),
                        write_timeout=max(1, int(self.timeout)),
                    )
                )
            )
        except (pymysql.MySQLError, OSError, RuntimeError):
            raise OperationError(
                f"Cannot connect to {self.name}. Check the address, account and sslmode."
            ) from None
        for statement in (
            "SET SESSION sql_mode = ''",
            "SET SESSION time_zone = '+00:00'",
            "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ",
            "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY",
        ):
            self.query(statement)

    def query(self, statement: str) -> list:
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(statement)
                return [list(row) for row in cursor.fetchall()]
        except (pymysql.MySQLError, OSError):
            raise OperationError(
                f"Reading {self.name} failed. Check SELECT permission on every table and the "
                "timeout."
            ) from None

    def tables(self) -> list[Table]:
        rows = self.query(
            "SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, k.ORDINAL_POSITION "
            "FROM information_schema.COLUMNS c JOIN information_schema.TABLES t "
            "ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME "
            "LEFT JOIN information_schema.KEY_COLUMN_USAGE k ON k.TABLE_SCHEMA = c.TABLE_SCHEMA "
            "AND k.TABLE_NAME = c.TABLE_NAME AND k.COLUMN_NAME = c.COLUMN_NAME "
            "AND k.CONSTRAINT_NAME = 'PRIMARY' "
            "WHERE c.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE' "
            "ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION"
        )
        return _collect((*row[:4], self.FORMS.get(row[3].lower(), "other"), row[4]) for row in rows)

    def relation(self, table: Table) -> str:
        return f"{self.quote(table.schema)}.{self.quote(table.name)} r"

    @staticmethod
    def quote(name: str) -> str:
        return "`" + name.replace("`", "``") + "`"

    def text(self, column: Column) -> str:
        value = f"r.{self.quote(column.name)}"
        if column.form == "number":
            digits = f"CAST({value} AS CHAR)"
            return (
                f"IF(LOCATE('.', {digits}) > 0, "
                f"TRIM(TRAILING '.' FROM TRIM(TRAILING '0' FROM {digits})), {digits})"
            )
        if column.form == "bytes":
            return f"LOWER(HEX({value}))"
        if column.zone:
            value = f"CONVERT_TZ({value}, '+00:00', '{column.zone}')"
        moment = "%Y-%m-%d %H:%i:%s.%f"
        formats = {"date": "%Y-%m-%d", "datetime": moment, "instant": moment}
        if column.form in formats:
            return f"DATE_FORMAT({value}, '{formats[column.form]}')"
        if column.form == "time":
            return f"TIME_FORMAT({value}, '%H:%i:%s.%f')"
        if column.type in ("float", "double"):
            # Printing a FLOAT directly rounds it to six digits.
            return f"CAST({value} + 0e0 AS CHAR)"
        if column.form == "other" and column.type != "json":
            return f"LOWER(HEX({value}))"
        return f"CONVERT({value} USING utf8mb4)"

    def digest(self, columns: list[Column]) -> str:
        parts = [f"IF(r.{self.quote(c.name)} IS NULL, 'N', MD5({self.text(c)}))" for c in columns]
        return f"CAST(CONV(SUBSTRING(MD5(CONCAT({', '.join(parts)})), 1, 15), 16, 10) AS UNSIGNED)"

    def rows(self, columns: list[str], source: str) -> list[list]:
        return self.query(f"SELECT {', '.join(columns)} FROM {source}")

    @staticmethod
    def total(value: str) -> str:
        return f"CAST(SUM({value}) AS CHAR)"


def _collect(rows) -> list[Table]:
    tables: dict[tuple, Table] = {}
    keys = defaultdict(list)
    for schema, table, column, kind, form, position in rows:
        entry = tables.setdefault((schema, table), Table(schema, table))
        if column.lower() in entry.columns:
            raise OperationError(f"Table {table} has columns that differ only in letter case.")
        entry.columns[column.lower()] = Column(column, form, kind.lower())
        if position is not None:
            keys[schema, table].append((position, column.lower()))
    for identity, positions in keys.items():
        tables[identity].key = [name for _, name in sorted(positions)]
    return list(tables.values())


def _side(name: str, work: Path, timeout: float):
    scheme = database_uri(name).partition(":")[0]
    return (MySQL if scheme in ("mysql", "mariadb") else Postgres)(name, work, timeout)


def _by_name(side, schema: str | None) -> dict[str, Table]:
    """Engines disagree on schemas and letter case, so match tables by lowercase name."""
    found = {}
    for table in side.tables():
        if isinstance(side, Postgres) and schema is not None and table.schema != schema:
            continue
        if table.name.lower() in found:
            raise ConfigError(
                [f"{side.name} has several tables named {table.name}. Choose one with --schema."]
            )
        found[table.name.lower()] = table
    return found


def _comparable(first: Column, second: Column, same_engine: bool, zone: str | None) -> bool:
    if {first.form, second.form} == {"datetime", "instant"}:
        if zone is None:
            return False
        for column in (first, second):
            column.zone = zone if column.form == "instant" else None
        return True
    if first.form != second.form:
        return False
    return first.form in SHARED or (same_engine and first.type == second.type)


def _skipped(first: Column, second: Column) -> str:
    zoned = {first.form, second.form} == {"datetime", "instant"}
    hint = "; needs --timezone" if zoned else ""
    return f"{first.name} ({first.type} / {second.type}{hint})"


def _compare_table(pool, sides, pair: list[Table], limit: int, zone: str | None) -> dict:
    left, right = pair
    result = {"only_first": [], "only_second": [], "changed": [], "skipped": [], "note": None}
    same_engine = type(sides[0]) is type(sides[1])
    shared = [name for name in left.columns if name in right.columns]
    names = [n for n in shared if _comparable(left.columns[n], right.columns[n], same_engine, zone)]
    result["skipped"] = [
        _skipped(left.columns[n], right.columns[n]) for n in shared if n not in names
    ]
    unmatched = sorted(left.columns.keys() ^ right.columns.keys())
    if unmatched:
        result["note"] = f"Columns on one side only: {', '.join(unmatched)}."

    def both(function) -> list:
        return list(pool.map(function, sides, pair))

    def digest(side, table, wanted):
        return side.digest([table.columns[name] for name in wanted])

    def summary(side, table):
        if not names:
            [[count]] = side.rows(["count(*)"], side.relation(table))
            return int(count), None
        value = digest(side, table, names)
        columns = ["count(*)", f"count({value})", side.total(value)]
        [[count, hashed, total]] = side.rows(columns, side.relation(table))
        if count != hashed:
            raise OperationError(
                f"{side.name}: some rows of {table.name} could not be read. "
                "A value may exceed max_allowed_packet, or MySQL may lack the time zone; "
                "use an offset such as +09:00."
            )
        return int(count), total

    before, after = both(summary)
    result["rows"] = [before[0], after[0]]
    result["same"] = before == after and not unmatched
    if before == after or not limit:
        return result
    if not left.key or left.key != right.key or not set(left.key) <= set(names):
        reason = "No comparable primary key on both sides, so the different rows cannot be named."
        result["note"] = " ".join(filter(None, (result["note"], reason)))
        return result

    buckets = min(MAX_BUCKETS, max(result["rows"]) // ROWS_PER_BUCKET + 1)

    def grouped(side, table):
        bucket = f"{digest(side, table, left.key)} % {buckets}"
        columns = [bucket, "count(*)", side.total(digest(side, table, names))]
        rows = side.rows(columns, f"{side.relation(table)} GROUP BY {bucket}")
        return {int(row[0]): (int(row[1]), row[2]) for row in rows}

    first, second = both(grouped)
    unequal = sorted(b for b in first.keys() | second.keys() if first.get(b) != second.get(b))
    chosen = unequal[:MAX_OPEN_BUCKETS]

    def opened(side, table):
        bucket = f"{digest(side, table, left.key)} % {buckets}"
        hashes = [digest(side, table, [name]) for name in names]
        columns = [*(side.text(table.columns[n]) for n in left.key), *hashes]
        source = f"{side.relation(table)} WHERE {bucket} IN ({', '.join(map(str, chosen))})"
        size = len(left.key)
        return {
            tuple(row[:size]): [int(value) for value in row[size:]]
            for row in side.rows(columns, source)
        }

    first, second = both(opened)
    exact = len(chosen) == len(unequal)
    for name, keys in (
        ("only_first", first.keys() - second.keys()),
        ("only_second", second.keys() - first.keys()),
        ("changed", {k for k in first.keys() & second.keys() if first[k] != second[k]}),
    ):
        exact = exact and len(keys) <= limit
        ordered = sorted(keys, key=lambda k: [(len(v), v) for v in k])
        titles = [left.columns[n].name for n in left.key]
        result[name] = [
            ", ".join(f"{title}={value}" for title, value in zip(titles, values, strict=True))
            + (_changed_columns(first[values], second[values], names) if name == "changed" else "")
            for values in ordered[:limit]
        ]
    if not exact:
        more = "Showing some of the different rows. There are more."
        result["note"] = " ".join(filter(None, (result["note"], more)))
    return result


def _changed_columns(first: list, second: list, names: list[str]) -> str:
    changed = [n for n, a, b in zip(names, first, second, strict=True) if a != b]
    return f" ({', '.join(changed)})"


def compare_engines(
    first: str,
    second: str,
    timeout: float,
    limit: int,
    schema: str | None,
    zone: str | None,
) -> dict:
    if zone is not None and not re.fullmatch(r"[+-]\d\d:\d\d|[A-Za-z][A-Za-z0-9_+/-]{0,63}", zone):
        raise ConfigError(["Use a time zone such as Asia/Seoul or +09:00."])
    with (
        TemporaryDirectory(prefix="finrecover-compare-") as temporary,
        ExitStack() as stack,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        work = Path(temporary)
        sides = [_side(first, work / "first", timeout), _side(second, work / "second", timeout)]
        list(pool.map(lambda side: side.connect(stack), sides))
        left, right = pool.map(lambda side: _by_name(side, schema), sides)
        tables = []
        for name in sorted(left.keys() | right.keys()):
            before, after = left.get(name), right.get(name)
            entry = {"table": (before or after).name}
            if before is None or after is None:
                side, table = (sides[0], before) if before else (sides[1], after)
                [[count]] = side.rows(["count(*)"], side.relation(table))
                absent = first if before is None else second
                entry |= {
                    "same": False,
                    "rows": [int(count), 0] if before else [0, int(count)],
                    "only_first": [],
                    "only_second": [],
                    "changed": [],
                    "skipped": [],
                    "note": f"The table does not exist in {absent}.",
                }
            else:
                entry |= _compare_table(pool, sides, [before, after], limit, zone)
            tables.append(entry)
        if not tables:
            raise OperationError("Neither database has tables to compare.")
        return {
            "same": all(table["same"] for table in tables),
            "complete": not any(table["skipped"] for table in tables),
            "tables": tables,
            "schema": [],
        }
