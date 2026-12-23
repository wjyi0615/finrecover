"""Fingerprints from real dumps, compared with a real restore into another database."""

import json
import shutil
import subprocess
from uuid import uuid4

import pytest
from test_real_backup import command, execute, pytestmark, safe_result, setup  # noqa: F401

from finrecover.fingerprint import capture

SCHEMA = """
CREATE SCHEMA "Shop's";
SET search_path = "Shop's";
CREATE TYPE status AS ENUM ('new', 'paid');
CREATE TABLE customers(
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, name text NOT NULL,
    email varchar(80) UNIQUE, joined timestamptz DEFAULT now(),
    kind varchar(10) CHECK (kind IN ('a', 'b')));
CREATE TABLE orders(
    id serial PRIMARY KEY, customer_id bigint REFERENCES customers, amount numeric(12,2),
    st status, meta jsonb, raw bytea, score float8, tags text[], dur interval, price money);
CREATE INDEX ON orders(customer_id, amount);
CREATE TABLE "r"("r" int, "T" text, "a b" text);
CREATE TABLE empty_table(id int);
CREATE TABLE no_key(msg text, at timestamp);
CREATE TABLE parted(id int, d date) PARTITION BY RANGE (d);
CREATE TABLE part_one PARTITION OF parted FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
CREATE TABLE parent(id int);
CREATE TABLE child(extra text) INHERITS (parent);
CREATE VIEW totals AS SELECT count(*) FROM orders;
CREATE FUNCTION shout() RETURNS trigger LANGUAGE plpgsql AS
    'BEGIN NEW.name := upper(NEW.name); RETURN NEW; END';
CREATE TRIGGER shout BEFORE UPDATE ON customers FOR EACH ROW EXECUTE FUNCTION shout();
INSERT INTO customers(name, email, kind)
    SELECT '고객' || g, g || '@example.test', 'a' FROM generate_series(1, 500) g;
INSERT INTO orders(customer_id, amount, st, meta, raw, score, tags, dur, price)
    SELECT 1 + g % 500, g * 1.37, 'paid', jsonb_build_object('n', g, 'k', E'line\\nEND'),
           decode(md5(g::text), 'hex'), sqrt(g), ARRAY['a', NULL, 'b,"'], g * interval '1 min', g
    FROM generate_series(1, 5000) g;
INSERT INTO "r" VALUES (1, 'secret-row-canary', 'x'), (2, NULL, 'y');
INSERT INTO no_key SELECT 'dup', '2026-01-01' FROM generate_series(1, 5);
INSERT INTO parted VALUES (1, '2026-02-01');
INSERT INTO parent VALUES (1);
INSERT INTO child VALUES (2, 'x');
"""


@pytest.fixture
def database(setup):  # noqa: F811
    root, env, cli, config = setup
    created = []

    def create():
        name = "fp_" + uuid4().hex
        execute(["createdb", "-T", "template0", "-E", "UTF8", name], env, root)
        created.append(name)
        return {
            **env,
            "PGDATABASE": name,
            "DATABASE_URL": env["DATABASE_URL"].replace("/" + env["PGDATABASE"], "/" + name),
        }

    yield create, (root, env, cli, config)
    for name in created:
        execute(["dropdb", "--force", name], env, root)


def sql(env, root, statement):
    return execute(["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-c", statement], env, root)


def observe(env, root):
    with (root / "lock").open("w") as lock, capture(env, root, 30, lock.fileno()) as captured:
        assert captured is not None
        return captured[1]


def stored(env, root, result, name):
    return execute(["restic", "dump", result["snapshot_id"], "/" + name], env, root)


def test_restored_database_matches_and_changes_do_not(database):
    create, setup_ = database
    root = setup_[0]
    source, target = create(), create()
    sql(source, root, SCHEMA)
    # Session defaults on either side must not alter the result.
    sql(source, root, f"ALTER DATABASE {source['PGDATABASE']} SET timezone = 'Asia/Seoul'")
    sql(source, root, f"ALTER DATABASE {source['PGDATABASE']} SET datestyle = 'German'")

    raw = execute(command(setup_), source, root)
    assert b"secret-row-canary" not in raw and b"customers" not in raw
    result = safe_result(raw, source)["result"]
    assert result["fingerprint"] == "recorded" and result["format_version"] == 2
    manifest = stored(source, root, result, "manifest.json")
    assert b"secret-row-canary" not in manifest
    expected = json.loads(manifest)["fingerprint"]
    assert {(row[1], row[2]) for row in expected["tables"]} == {
        ("customers", 500),
        ("orders", 5000),
        ("r", 2),
        ("empty_table", 0),
        ("no_key", 5),
        ("part_one", 1),
        ("parent", 1),
        ("child", 1),
    }

    (root / "restore.dump").write_bytes(stored(source, root, result, "database.dump"))
    execute(
        ["pg_restore", "--exit-on-error", "--single-transaction", "--no-owner", "--no-privileges"]
        + ["--dbname", target["PGDATABASE"], "restore.dump"],
        target,
        root,
    )
    assert observe(target, root) == expected

    shop = '"Shop\'s"'
    for statement, table in [
        (f"UPDATE {shop}.orders SET amount = amount + 0.01 WHERE id = 777", "orders"),
        # The column shares its table's name and the alias used by the query.
        (f"UPDATE {shop}.r SET \"T\" = 'changed' WHERE r = 1", "r"),
        (
            f"DELETE FROM {shop}.no_key WHERE ctid = (SELECT min(ctid) FROM {shop}.no_key)",
            "no_key",
        ),
        (f"INSERT INTO {shop}.empty_table VALUES (NULL)", "empty_table"),
    ]:
        before = observe(target, root)
        sql(target, root, statement)
        after = observe(target, root)
        changed = [
            new[1] for old, new in zip(before["tables"], after["tables"], strict=True) if old != new
        ]
        assert changed == [table] and before["schema"] == after["schema"]

    for statement, kind in [
        (f"DROP TRIGGER shout ON {shop}.customers", "triggers"),
        (f"ALTER TABLE {shop}.orders DROP CONSTRAINT orders_customer_id_fkey", "constraints"),
        (f"DROP VIEW {shop}.totals", "relations"),
        (f"ALTER TABLE {shop}.no_key ALTER msg TYPE varchar(9)", "columns"),
    ]:
        before = observe(target, root)["schema"]
        sql(target, root, statement)
        after = observe(target, root)["schema"]
        assert before.get(kind) != after.get(kind)


def test_dump_uses_the_fingerprinted_snapshot(database):
    create, (root, *_) = database
    source = create()
    sql(source, root, "CREATE TABLE t(id int); INSERT INTO t VALUES (1)")
    with (root / "lock").open("w") as lock, capture(source, root, 30, lock.fileno()) as captured:
        snapshot, expected = captured
        sql(source, root, "INSERT INTO t VALUES (2)")
        # TRUNCATE would empty the table even for older snapshots.
        blocked = subprocess.run(
            ["psql", "-Xqw", "-c", "SET lock_timeout = '200ms'; TRUNCATE t"],
            env=source,
            cwd=root,
            capture_output=True,
        )
        assert blocked.returncode != 0
        dump = ["pg_dump", "-Fc", f"--snapshot={snapshot}", "-f", "held.dump"]
        execute(dump, source, root)
    target = create()
    execute(["pg_restore", "--no-owner", "-d", target["PGDATABASE"], "held.dump"], target, root)
    assert observe(target, root) == expected
    assert observe(source, root) != expected
    # No session or lock outlives the capture.
    sql(source, root, "SET lock_timeout = '2s'; TRUNCATE t")


def test_unavailable_or_disabled_fingerprint_keeps_the_backup(database):
    create, setup_ = database
    root = setup_[0]
    source = create()
    sql(source, root, "CREATE TABLE t(id int); INSERT INTO t VALUES (1)")
    # Links also work where the temporary directory forbids executing files.
    tools = root / "bin"
    tools.mkdir()
    for tool in ("pg_dump", "restic"):
        (tools / tool).symlink_to(shutil.which(tool, path=source["PATH"]))
    broken = {**source, "PATH": str(tools)}
    result = safe_result(execute(command(setup_), broken, root), source)["result"]
    assert result["fingerprint"] == "unavailable" and "without a fingerprint" in result["message"]
    assert result["format_version"] == 1

    raw = execute([*command(setup_), "--no-fingerprint"], source, root)
    result = safe_result(raw, source)["result"]
    assert "fingerprint" not in result and result["format_version"] == 1
    assert b"fingerprint" not in stored(source, root, result, "manifest.json")


def test_new_manifest_is_readable(database, monkeypatch):
    from finrecover.artifact import verified_archive
    from finrecover.config import load_config

    create, setup_ = database
    root = setup_[0]
    source = create()
    sql(source, root, "CREATE TABLE t(id int)")
    result = safe_result(execute(command(setup_), source, root), source)["result"]
    for key in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD"):
        monkeypatch.setenv(key, source[key])
    with verified_archive(
        load_config(setup_[3]), result["service"], result["snapshot_id"], root / "state"
    ) as archive:
        assert archive.read(5) == b"PGDMP"
