"""Unsigned observations for the PostgreSQL 15 integer profile."""

import hashlib
import re
from tempfile import TemporaryFile

from finrecover.process import OperationError, run_tool

PROFILE = "postgres15-int4-v1"
MAX_RECEIPT_BYTES = 65536
IDENTIFIER = re.compile("[a-z][a-z0-9_]{0,62}")
SNAPSHOT = re.compile("[0-9A-F]+-[0-9A-F]+-[0-9]+")


def valid_source(source):
    if not isinstance(source, dict) or source.keys() != {
        "system_id",
        "database_oid",
        "database_name",
    }:
        return False
    system, oid, name = source["system_id"], source["database_oid"], source["database_name"]
    return (
        isinstance(system, str)
        and bool(re.fullmatch("[1-9][0-9]{0,19}", system))
        and int(system) < 2**64
        and type(oid) is int
        and 0 < oid < 2**32
        and isinstance(name, str)
        and bool(re.fullmatch("[A-Za-z0-9_.-]{1,63}", name))
    )


def _require(ok):
    if not ok:
        raise OperationError("Incomplete or invalid PostgreSQL observations.")


def parse_row(line, required):
    values = line.split("\t")
    if len(values) != len(required):
        raise OperationError("Invalid PostgreSQL integer row.")
    row = []
    for value, mandatory in zip(values, required, strict=True):
        if value == r"\N" and not mandatory:
            row.append(None)
        elif re.fullmatch(r"-?(0|[1-9][0-9]{0,9})", value) and -(2**31) <= int(value) < 2**31:
            row.append(int(value))
        else:
            raise OperationError("Invalid PostgreSQL integer row.")
    return row


class TableDigest:
    """Hash ordered COPY records and require the independent count trailer."""

    def __init__(self, fields, key):
        self.required = list(fields.values())
        self.key = list(fields).index(key)
        self.previous = None
        self.digest = hashlib.sha256()
        self.count = 0
        self.done = False
        self.tail = b""

    def feed(self, chunk):
        lines = (self.tail + chunk).split(b"\n")
        self.tail = lines.pop()
        # int4 text, sign and separator, or a bigint count trailer.
        _require(len(self.tail) <= max(32, 12 * len(self.required)))
        for raw in lines:
            _require(not self.done and raw.isascii())
            if raw.startswith(b"COUNT "):
                _require(raw == f"COUNT {self.count}".encode())
                self.done = True
                continue
            row = parse_row(raw.decode("ascii"), self.required)
            key = row[self.key]
            _require(key is not None and (self.previous is None or key > self.previous))
            self.previous = key
            for value in row:
                self.digest.update(
                    b"\x00" if value is None else b"\x01" + value.to_bytes(4, "big", signed=True)
                )
            self.count += 1

    def finish(self):
        _require(self.done and not self.tail)
        return {"row_count": self.count, "sha256": self.digest.hexdigest()}


def copy_query(name, key, fields):
    """Use only validated catalog identifiers, including on the sealed reader."""
    _require(key in fields and all(IDENTIFIER.fullmatch(n) for n in (name, key, *fields)))
    columns = ", ".join(f'"{col}"' for col in fields)
    relation = f'ONLY public."{name}"'
    return (
        f'COPY (SELECT {columns} FROM {relation} ORDER BY "{key}") TO STDOUT;\n'
        f"SELECT 'COUNT ' || count(*) FROM {relation};\n"
    )


def observe_tables(snapshot, tables, env, work, timeout, lock_fd):
    _require(SNAPSHOT.fullmatch(snapshot) and tables)
    expected = {}
    for name, (constraint, key, fields) in sorted(tables.items()):
        query = (
            "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
            f"SET TRANSACTION SNAPSHOT '{snapshot}';\n"
            "SET LOCAL search_path = pg_catalog; SET LOCAL row_security = off;\n"
            f"{copy_query(name, key, fields)}COMMIT;\n"
        )
        digest = TableDigest(fields, key)
        with TemporaryFile(dir=work) as script:
            script.write(query.encode("ascii"))
            script.seek(0)
            run_tool(
                ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
                env,
                work,
                timeout,
                "PostgreSQL observation",
                lock_fd,
                stdin_file=script,
                stdout_chunk=digest.feed,
            )
        expected[f"public.{name}"] = {
            "columns": [
                {"name": col, "type": "int4", "nullable": not required}
                for col, required in fields.items()
            ],
            "primary_key": {"name": constraint, "column": key},
            **digest.finish(),
        }
    return expected


def expected_schema(expected):
    """Reconstruct the exact archive grammar required by a PG15 receipt."""
    _require(isinstance(expected, dict) and expected)
    tables = {}
    for qualified, table in expected.items():
        schema, _, name = qualified.partition(".")
        _require(schema == "public" and IDENTIFIER.fullmatch(name))
        _require(
            isinstance(table, dict)
            and table.keys() == {"columns", "primary_key", "row_count", "sha256"}
        )
        _require(type(table["row_count"]) is int and 0 <= table["row_count"] < 2**63)
        digest = table["sha256"]
        _require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest))
        if not table["row_count"]:
            _require(digest == hashlib.sha256(b"").hexdigest())
        fields = {}
        _require(isinstance(table["columns"], list))
        for column in table["columns"]:
            _require(isinstance(column, dict) and column.keys() == {"name", "type", "nullable"})
            col = column["name"]
            _require(isinstance(col, str) and IDENTIFIER.fullmatch(col) and col not in fields)
            _require(column["type"] == "int4" and type(column["nullable"]) is bool)
            fields[col] = not column["nullable"]
        pk = table["primary_key"]
        _require(isinstance(pk, dict) and pk.keys() == {"name", "column"})
        _require(isinstance(pk["name"], str) and IDENTIFIER.fullmatch(pk["name"]))
        _require(isinstance(pk["column"], str) and fields.get(pk["column"]) is True)
        tables[name] = (pk["name"], pk["column"], fields)
    return tables
