"""The restore command against a real server, using an account without superuser rights."""

import signal
import subprocess
from uuid import uuid4

import pytest
from test_real_backup import (  # noqa: F401
    command,
    execute,
    history_rows,
    pytestmark,
    safe_result,
    setup,
    wait_for,
)
from test_real_fingerprint import SCHEMA, database, observe, sql  # noqa: F401
from test_real_verify import replace_snapshot


@pytest.fixture
def backed_up(database):  # noqa: F811
    create, setup_ = database
    root = setup_[0]
    source = create()
    sql(source, root, SCHEMA)
    role = "restorer_" + uuid4().hex[:8]
    sql(source, root, f"CREATE ROLE {role} LOGIN CREATEDB PASSWORD 'restore-canary'")
    result = safe_result(execute(command(setup_), source, root), source)["result"]
    uri = source["DATABASE_URL"]
    login = uri[uri.index("//") + 2 : uri.index("@")]
    env = {**source, "RECOVERY_SERVER": uri.replace(login, f"{role}:restore-canary")}
    name = "restored_" + uuid4().hex[:12]
    yield env, setup_, result, name
    sql(source, root, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    sql(source, root, f"DROP ROLE {role}")


def restore(setup_, env, name, expected=0, *extra):
    options = ["--into", name, "--server", "RECOVERY_SERVER", *extra]
    raw = execute([*command(setup_, "restore"), *options], env, setup_[0], expected=expected)
    assert b"restore-canary" not in raw
    return safe_result(raw, env)


def databases(env, root):
    return set(sql(env, root, "SELECT datname FROM pg_database").decode().split())


def test_restores_into_a_new_database_and_never_overwrites(backed_up):
    env, setup_, backup, name = backed_up
    root = setup_[0]
    before = observe(env, root)
    sql(env, root, 'DELETE FROM "Shop\'s".orders')
    damaged = observe(env, root)

    report = restore(setup_, env, name)
    result = report["result"]
    assert report["ok"] and result["outcome"] == "RESTORED"
    assert (result["database"], result["rows"]) == (name, 5510) and result["warnings"] == []
    assert observe({**env, "PGDATABASE": name}, root) == before
    assert observe(env, root) == damaged
    jobs = {row["operation"]: row["status"] for row in history_rows(root)}
    assert jobs["restore"] == "restored_pending_verification" and jobs["verify"] == "verified"

    # A second run, or the source's own name, must change nothing.
    sql({**env, "PGDATABASE": name}, root, "CREATE TABLE witness(id int)")
    for taken in (name, env["PGDATABASE"]):
        assert "already exists" in restore(setup_, env, taken, 1)["messages"][0]
    assert sql({**env, "PGDATABASE": name}, root, "SELECT count(*) FROM witness").strip() == b"0"
    assert observe(env, root) == damaged


@pytest.mark.parametrize("name", ["Upper", "a b", "x; DROP DATABASE y", "", "a" * 64])
def test_unsafe_names_are_refused(backed_up, name):
    env, setup_, _, _ = backed_up
    assert "new database name" in restore(setup_, env, name, 2)["messages"][0]


def test_failed_load_removes_only_its_own_database(backed_up):
    env, setup_, backup, name = backed_up
    root = setup_[0]
    existing = databases(env, root)
    replace_snapshot(env, root, backup, lambda m: None, lambda data: data[: len(data) * 2 // 3])
    assert not restore(setup_, env, name, 1)["ok"]
    assert databases(env, root) == existing


def test_different_contents_are_reported_and_kept(backed_up):
    env, setup_, backup, name = backed_up
    root = setup_[0]

    def alter(manifest):
        manifest["fingerprint"]["tables"][0][2] += 1

    replace_snapshot(env, root, backup, alter)
    result = restore(setup_, env, name, 1)["result"]
    assert result["outcome"] == "DIFFERENT" and len(result["differences"]) == 1
    # The requested name never holds data that differs from the backup.
    assert name not in databases(env, root) and result["database"] in databases(env, root)
    sql(env, root, f"DROP DATABASE {result['database']}")


def test_account_without_createdb_is_refused(backed_up):
    env, setup_, _, name = backed_up
    role = env["RECOVERY_SERVER"].split("//")[1].split(":")[0]
    sql(env, setup_[0], f"ALTER ROLE {role} NOCREATEDB")
    assert "CREATEDB" in restore(setup_, env, name, 1)["messages"][0]


def test_interrupted_restore_leaves_no_database(backed_up):
    env, setup_, _, name = backed_up
    root = setup_[0]
    existing = databases(env, root)
    process = subprocess.Popen(
        [*command(setup_, "restore"), "--into", name, "--server", "RECOVERY_SERVER"],
        env=env,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    wait_for(lambda: databases(env, root) != existing or process.poll() is not None, 30)
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=60)
    assert process.returncode == 1
    assert databases(env, root) == existing
    assert not [row for row in history_rows(root) if row["status"] == "running"]
