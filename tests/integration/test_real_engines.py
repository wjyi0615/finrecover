"""The compare command between PostgreSQL and real MySQL or MariaDB servers."""

import os
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pymysql
import pytest
from test_real_backup import execute, safe_result, setup  # noqa: F401
from test_real_fingerprint import database, sql  # noqa: F401

SERVERS = [name for name in ("TEST_MYSQL_URL", "TEST_MARIADB_URL") if os.environ.get(name)]
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_INTEGRATION") != "1" or not SERVERS,
        reason="requires disposable PostgreSQL and MySQL servers",
    ),
]

MYSQL = """
CREATE TABLE Users(
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY, name VARCHAR(50) CHARACTER SET latin1,
    bio TEXT CHARACTER SET utf8mb4, active TINYINT(1), balance DECIMAL(12,4), born DATE,
    seen DATETIME(6), made TIMESTAMP NULL, wakes TIME, avatar BLOB, kind ENUM('a','b'),
    code CHAR(5), big BIGINT UNSIGNED, `order` INT);
CREATE TABLE pairs(a VARCHAR(20), b INT, v INT, PRIMARY KEY (b, a));
CREATE TABLE nokey(v INT);
"""
POSTGRES = """
CREATE TYPE kind AS ENUM ('a', 'b');
CREATE TABLE users(
    "order" int, id bigint PRIMARY KEY, name text, bio text, active boolean, balance numeric,
    born date, seen timestamp, made timestamptz, wakes time, avatar bytea, kind kind,
    code char(5), big numeric);
CREATE TABLE pairs(a text, b int, v bigint, PRIMARY KEY (b, a));
CREATE TABLE nokey(v int);
ALTER DATABASE CURRENT_NAME SET timezone = 'Asia/Seoul';
"""
COLUMNS = (
    "(id, name, bio, active, balance, born, seen, made, wakes, avatar, kind, code, big, "
    "{0}order{0})"
)
ROWS = [
    "(1, 'José', '안녕 😀 it''s', {t}, 1.5, '2026-01-02', '2026-01-02 03:04:05.000006', "
    "'2026-07-01 00:00:00{z}', '23:59:59', {x}'00ff27', 'a', 'ab', 18446744073709551615, 1)",
    "(2, '', NULL, {f}, 100, NULL, NULL, NULL, NULL, {x}'', 'b', '', 0, NULL)",
    "(3, NULL, '', NULL, -0.0001, '1000-01-01', '1999-12-31 23:59:59', NULL, '00:00:00', "
    "NULL, NULL, NULL, NULL, -5)",
]


@pytest.fixture(params=SERVERS or ["none"])
def mysql(request):
    uri = urlsplit(os.environ[request.param])
    options = dict(host=uri.hostname, port=uri.port, user=uri.username)
    connection = pymysql.connect(
        **options, password=unquote(uri.password), charset="utf8mb4", autocommit=True
    )
    created = []

    def create():
        name = "fr_" + uuid4().hex
        run(f"CREATE DATABASE {name} CHARACTER SET utf8mb4", None)
        created.append(name)
        return name, uri._replace(path="/" + name).geturl()

    def run(script, name):
        with connection.cursor() as cursor:
            if name:
                cursor.execute(f"USE {name}")
            cursor.execute("SET time_zone = '+00:00'")
            for statement in script.split(";\n"):
                if statement.strip():
                    cursor.execute(statement)

    yield create, run
    for name in created:
        run(f"DROP DATABASE {name}", None)
    connection.close()


def load_mysql(run, name):
    run(MYSQL, name)
    for row in ROWS:
        values = row.format(t="1", f="0", z="", x="x")
        run(f"INSERT INTO Users {COLUMNS.format('`')} VALUES {values}", name)
    numbers = ", ".join(f"('k{n}', {n % 7}, {n})" for n in range(3000))
    run(f"INSERT INTO pairs VALUES {numbers}", name)
    run("INSERT INTO nokey VALUES (1), (1), (NULL)", name)


def load_postgres(side, root):
    script = POSTGRES.replace("CURRENT_NAME", side["PGDATABASE"])
    for row in ROWS:
        values = row.format(t="true", f="false", z="Z", x="'\\x' || ").replace("'\\x' || '", "'\\x")
        script += f"INSERT INTO users {COLUMNS.format(chr(34))} VALUES {values};"
    script += "INSERT INTO pairs SELECT 'k' || n, n % 7, n FROM generate_series(0, 2999) n;"
    script += "INSERT INTO nokey VALUES (1), (NULL), (1);"
    sql(side, root, script)


def compare(setup_, first, second, expected, *extra):
    root, env, cli, _ = setup_
    env = {**env, "OLD_DB": first, "NEW_DB": second}
    raw = execute([*cli, "compare", "OLD_DB", "NEW_DB", "--json", *extra], env, root, expected)
    return safe_result(raw, env)


def test_mysql_to_postgres(database, mysql):  # noqa: F811
    new_postgres, setup_ = database
    create, run = mysql
    root = setup_[0]
    name, old = create()
    load_mysql(run, name)
    target = new_postgres()
    load_postgres(target, root)
    new = target["DATABASE_URL"]
    report = compare(setup_, old, new, 0)
    assert report["ok"], report
    assert [t["rows"] for t in report["result"]["tables"]] == [[3, 3], [3000, 3000], [3, 3]]
    assert compare(setup_, new, old, 0)["ok"]

    for statement in (
        "UPDATE users SET seen = seen + interval '1 microsecond' WHERE id = 1",
        "UPDATE users SET bio = NULL WHERE id = 3",
        "UPDATE users SET avatar = NULL WHERE id = 2",
        "DELETE FROM pairs WHERE v = 2999",
        "INSERT INTO pairs VALUES ('new', 1, 1)",
        "UPDATE nokey SET v = 0 WHERE v IS NULL",
    ):
        sql(target, root, statement)
    result = compare(setup_, old, new, 1)["result"]
    tables = {t["table"].lower(): t for t in result["tables"]}
    assert tables["users"]["changed"] == ["id=1 (seen)", "id=2 (avatar)", "id=3 (bio)"]
    assert tables["pairs"]["rows"] == [3000, 3000]
    assert tables["pairs"]["only_first"] == ["b=3, a=k2999"]
    assert tables["pairs"]["only_second"] == ["b=1, a=new"]
    assert "primary key" in tables["nokey"]["note"]


def test_columns_without_a_common_form_are_never_called_equal(database, mysql):  # noqa: F811
    new_postgres, setup_ = database
    create, run = mysql
    name, old = create()
    run("CREATE TABLE t(id INT PRIMARY KEY, ratio DOUBLE, extra INT, tags TEXT)", name)
    run("INSERT INTO t VALUES (1, 0.1, 5, 'x')", name)
    target = new_postgres()
    schema = "CREATE TABLE t(id int PRIMARY KEY, ratio float8, extra int, tags text[]);"
    sql(target, setup_[0], schema + "INSERT INTO t VALUES (1, 0.2, 5, '{x}')")
    report = compare(setup_, old, target["DATABASE_URL"], 3)
    assert not report["ok"] and not report["result"]["complete"]
    [table] = report["result"]["tables"]
    assert table["skipped"] == ["ratio (double / float8)", "tags (text / _text)"]
    sql(target, setup_[0], "ALTER TABLE t DROP COLUMN extra; CREATE SCHEMA other;")
    sql(target, setup_[0], "CREATE TABLE other.t(id int PRIMARY KEY)")
    assert "--schema" in compare(setup_, old, target["DATABASE_URL"], 2)["messages"][0]
    report = compare(setup_, old, target["DATABASE_URL"], 1, "--schema", "public")
    assert "one side only: extra" in report["result"]["tables"][0]["note"]


def test_same_engine_compares_every_type(database, mysql):  # noqa: F811
    _, setup_ = database
    create, run = mysql
    schema = "CREATE TABLE t(id INT PRIMARY KEY, f FLOAT, d DOUBLE, j JSON, b BIT(9), p POINT)"
    row = "INSERT INTO t VALUES (1, 0.1234567, 1e300, '{\"a\": 1}', b'101010101', POINT(1, 2))"
    sides = [create(), create()]
    for name, _ in sides:
        run(schema, name)
        run(row, name)
    (_, old), (name, new) = sides
    assert compare(setup_, old, new, 0)["ok"]
    for change in ("f = 0.1234568", "j = '{\"a\": 2}'", "b = b'1'", "p = POINT(1, 3)"):
        run(f"UPDATE t SET {change}", name)
        assert compare(setup_, old, new, 1)["result"]["tables"][0]["changed"] == [
            f"id=1 ({change[0]})"
        ]
        run(f"DELETE FROM t;\n{row}", name)


@pytest.mark.parametrize("zone", ["Asia/Seoul", "+09:00"])
def test_zone_must_be_given_before_a_plain_datetime_matches(database, mysql, zone):  # noqa: F811
    """pgloader turns DATETIME into timestamptz, using the zone it runs in."""
    new_postgres, setup_ = database
    create, run = mysql
    name, old = create()
    run("CREATE TABLE t(id INT PRIMARY KEY, at DATETIME)", name)
    run("INSERT INTO t VALUES (1, '2026-01-01 00:03:00')", name)
    target = new_postgres()
    schema = "CREATE TABLE t(id int PRIMARY KEY, at timestamptz);"
    sql(target, setup_[0], schema + "INSERT INTO t VALUES (1, '2026-01-01 00:03:00+09')")
    new = target["DATABASE_URL"]
    report = compare(setup_, old, new, 3)
    assert "--timezone" in report["result"]["tables"][0]["skipped"][0]
    assert compare(setup_, old, new, 0, "--timezone", zone)["ok"]
    report = compare(setup_, old, new, 1, "--timezone", "+08:00")
    assert report["result"]["tables"][0]["changed"] == ["id=1 (at)"]
    assert "time zone" in compare(setup_, old, new, 2, "--timezone", "x'y")["messages"][0]
