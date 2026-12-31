"""The table in docs/broken-backups.md: a plain restore against verify --local."""

import gzip
import os
import subprocess

import pytest
from test_real_backup import execute, safe_result, setup  # noqa: F401
from test_real_fingerprint import database, sql  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_DOCKER") != "1", reason="requires a local Docker engine"
    ),
]

SHOP = """
CREATE TABLE users (id int PRIMARY KEY, name text);
INSERT INTO users SELECT g, 'user ' || g FROM generate_series(1, 2000) g;
CREATE TABLE orders (id int PRIMARY KEY, total int, note text);
INSERT INTO orders SELECT g, g * 10, md5(g::text) FROM generate_series(1, 20000) g;
CREATE TABLE payments (id int PRIMARY KEY, amount int);
INSERT INTO payments SELECT g, g * 10 FROM generate_series(1, 15000) g;
"""
TABLES = ("orders", "payments", "users")


def before(data: bytes, marker: bytes) -> bytes:
    return data[: data.index(marker)]


def without_line(data: bytes, start: bytes) -> bytes:
    head, found, tail = data.partition(b"\n" + start)
    assert found
    return head + b"\n" + tail.partition(b"\n")[2]


def flipped(data: bytes) -> bytes:
    middle = len(data) // 2
    changed = bytes(byte ^ 0xFF for byte in data[middle : middle + 64])
    return data[:middle] + changed + data[middle + 64 :]


def two_thirds(data: bytes) -> bytes:
    return data[: len(data) * 2 // 3]


# name: (pg_dump options, damage, plain restore, rows left, FinRecover)
ALL = (20000, 15000, 2000)
CASES = {
    "intact.sql": ([], bytes, "success", ALL, "RESTORABLE"),
    "intact.dump": (["-Fc"], bytes, "success", ALL, "RESTORABLE"),
    "intact.tar": (["-Ft"], bytes, "success", ALL, "RESTORABLE"),
    "inserts.sql": (["--inserts"], bytes, "success", ALL, "UNSUPPORTED"),
    "cut-between-tables.sql": (
        [],
        lambda data: before(data, b"COPY public.payments"),
        "success",
        (20000, 0, 0),
        "FAILED",
    ),
    "cut-inside-table.sql": (
        [],
        lambda data: before(data, b"10000\t100000\t"),
        "success",
        (9999, 0, 0),
        "FAILED",
    ),
    "inserts-cut.sql": (
        ["--inserts"],
        lambda data: before(data, b"INSERT INTO public.payments"),
        "success",
        (20000, 0, 0),
        "FAILED",
    ),
    "cut.tar": (["-Ft"], two_thirds, "hangs", None, "FAILED"),
    "cut.dump": (["-Fc"], two_thirds, "error", None, "FAILED"),
    "flipped-bytes.dump": (["-Fc"], flipped, "error", None, "FAILED"),
    "cut.sql.gz": ([], lambda data: two_thirds(gzip.compress(data)), "error", None, "FAILED"),
    "empty.dump": (["-Fc"], lambda data: b"", "error", None, None),
    # The file is whole but holds the wrong data. FinRecover cannot see most of these.
    "row-removed.sql": (
        [],
        lambda data: without_line(data, b"12345\t123450\t"),
        "success",
        (19999, 15000, 2000),
        "RESTORABLE",
    ),
    "value-changed.sql": (
        [],
        lambda data: data.replace(b"\tuser 500\n", b"\tuser 5O0\n"),
        "success",
        ALL,
        "RESTORABLE",
    ),
    "table-left-out.dump": (
        ["-Fc", "--exclude-table=payments"],
        bytes,
        "success",
        (20000, None, 2000),
        "RESTORABLE",
    ),
    "schema-only.sql": (["--schema-only"], bytes, "success", (0, 0, 0), "UNSUPPORTED"),
}
EXIT = {"RESTORABLE": 0, "UNSUPPORTED": 3, "FAILED": 1, None: 1}


def plain_restore(path, env, root) -> str:
    """What a restore script sees: only the exit code of psql or pg_restore."""
    if path.suffix == ".gz":
        command = f"set -o pipefail; gunzip -c {path.name} | psql -Xq -v ON_ERROR_STOP=1"
        args = ["bash", "-c", command]
    elif path.suffix == ".sql":
        args = ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-f", path.name]
    else:
        args = ["pg_restore", "--exit-on-error", "-d", env["PGDATABASE"], path.name]
    try:
        done = subprocess.run(args, env=env, cwd=root, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        return "hangs"
    return "success" if done.returncode == 0 else "error"


def rows(env, root) -> tuple:
    counts = []
    for table in TABLES:
        exists = sql(env, root, f"SELECT to_regclass('public.{table}') IS NOT NULL") == b"t\n"
        counts.append(int(sql(env, root, f"SELECT count(*) FROM {table}")) if exists else None)
    return tuple(counts)


@pytest.mark.parametrize("name", CASES)
def test_broken_backup(name, database):  # noqa: F811
    options, damage, expected_restore, expected_rows, outcome = CASES[name]
    create, (root, _, cli, _) = database
    source, target = create(), create()
    sql(source, root, SHOP)
    path = root / name
    path.write_bytes(damage(execute(["pg_dump", *options], source, root)))

    assert plain_restore(path, target, root) == expected_restore
    if expected_rows is not None:
        assert rows(target, root) == expected_rows

    args = [*cli, "verify", "--local", name, "--state-dir", str(root / "state"), "--json"]
    report = safe_result(execute(args, source, root, expected=EXIT[outcome], timeout=300), source)
    assert report.get("result", {}).get("outcome") == outcome


def test_table_emptied_before_the_backup_is_not_noticed(database):  # noqa: F811
    create, (root, _, cli, _) = database
    source = create()
    sql(source, root, SHOP + "DELETE FROM orders;")
    (root / "emptied.dump").write_bytes(execute(["pg_dump", "-Fc"], source, root))
    args = [*cli, "verify", "--local", "emptied.dump", "--state-dir", str(root / "state"), "--json"]
    report = safe_result(execute(args, source, root, timeout=300), source)
    assert report["result"]["outcome"] == "RESTORABLE"
    assert report["result"]["rows"] == 17000


def test_track_notices_what_one_check_cannot(database):  # noqa: F811
    create, (root, _, cli, _) = database
    source = create()
    sql(source, root, SHOP)

    def check(name, *options, expected=0):
        (root / name).write_bytes(execute(["pg_dump", "-Fc", *options], source, root))
        args = [*cli, "verify", "--local", name, "--track", "shop"]
        args += ["--state-dir", str(root / "state"), "--json"]
        return safe_result(execute(args, source, root, expected=expected, timeout=300), source)

    # Daily dumps often have a new name each day; the track name joins them.
    assert check("day1.dump")["result"]["track"]["previous"] is None
    assert check("day2.dump")["result"]["track"]["drops"] == []
    left_out = check("day3.dump", "--exclude-table=payments", expected=4)["result"]
    assert left_out["outcome"] == "SHRUNK"
    assert left_out["track"]["drops"] == [
        "table public.payments: no data in the dump, had 15,000 rows"
    ]
    sql(source, root, "DELETE FROM orders")
    emptied = check("day4.dump", expected=4)["result"]
    assert emptied["track"]["drops"] == ["table public.orders: 20,000 -> 0 rows (-100.0%)"]
