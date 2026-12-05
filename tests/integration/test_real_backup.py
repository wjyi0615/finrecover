"""Real tools only. Run inside the disposable Compose environment, never on production."""

import copy
import fcntl
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import yaml

from finrecover.config import TEMPLATE

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_INTEGRATION") != "1",
        reason="opt-in disposable Compose environment required",
    ),
]


def execute(args, env, cwd, expected=0, timeout=60):
    result = subprocess.run(args, env=env, cwd=cwd, capture_output=True, timeout=timeout)
    # Never put raw diagnostics (possibly containing credentials) into pytest failures.
    assert result.returncode == expected, (
        f"{Path(args[0]).name}: unexpected exit {result.returncode}"
    )
    if Path(args[0]).name == "finrecover":
        assert not result.stderr, "JSON CLI must not emit raw stderr"
    return result.stdout


@pytest.fixture
def setup(tmp_path):
    connection = os.environ["TEST_DATABASE_URL"]
    uri = urlsplit(connection)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PGHOST": uri.hostname,
        "PGPORT": str(uri.port),
        "PGUSER": uri.username,
        "PGPASSWORD": uri.password,
        "PGDATABASE": uri.path[1:],
        "PGSSLMODE": "disable",
        "DATABASE_URL": connection,
        "RESTIC_REPOSITORY": str(tmp_path / "repository"),
        "RESTIC_PASSWORD": "disposable-restic-canary",
        "UNRELATED_SECRET": "never-inherit-canary",
    }
    execute(
        [
            "psql",
            "-X",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "CREATE TABLE IF NOT EXISTS phase2_test (id integer PRIMARY KEY, payload text); "
            "INSERT INTO phase2_test SELECT n, repeat('synthetic-data-', 100) "
            "FROM generate_series(1,1000) n "
            "ON CONFLICT DO NOTHING;",
        ],
        env,
        tmp_path,
    )
    # Only the test operator initializes the disposable repository. FinRecover never does.
    execute(["restic", "init"], env, tmp_path)
    config = yaml.safe_load(TEMPLATE)
    config["services"].append({**copy.deepcopy(config["services"][0]), "name": "second-service"})
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    cli = str(Path(sys.executable).parent / "finrecover")
    return tmp_path, env, [cli], path


def command(setup, operation="backup", service="example-postgres", timeout="30"):
    root, _, cli, config = setup
    return [
        *cli,
        operation,
        service,
        "-c",
        str(config),
        "--state-dir",
        str(root / "state"),
        "--timeout",
        timeout,
        "--json",
    ]


def safe_result(raw, env):
    for secret in (
        env["PGPASSWORD"],
        env["RESTIC_PASSWORD"],
        env["DATABASE_URL"],
        env["RESTIC_REPOSITORY"],
        env["UNRELATED_SECRET"],
    ):
        assert secret.encode() not in raw
    assert b"Traceback" not in raw
    return json.loads(raw)


def history_rows(root):
    path = root / "state/history.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute("SELECT * FROM jobs")]


def test_real_backup_integrity_and_service_snapshots(setup):
    root, env, _, _ = setup
    for tool in (["pg_dump", "--version"], ["restic", "version"]):
        print(execute(tool, env, root).decode().strip())
    # Observe supported options from the actual installed tools as well as executing them.
    assert b"--format" in execute(["pg_dump", "--help"], env, root)
    assert b"--tag" in execute(["restic", "backup", "--help"], env, root)
    first = safe_result(execute(command(setup), env, root), env)["result"]
    second = safe_result(execute(command(setup, service="second-service"), env, root), env)[
        "result"
    ]
    assert first["snapshot_id"] != second["snapshot_id"]
    for service, record in [("example-postgres", first), ("second-service", second)]:
        listing = safe_result(execute(command(setup, "snapshots", service), env, root), env)
        assert [s["snapshot_id"] for s in listing["result"]] == [record["snapshot_id"]]
        dump = execute(["restic", "dump", record["snapshot_id"], "/database.dump"], env, root)
        manifest = json.loads(
            execute(["restic", "dump", record["snapshot_id"], "/manifest.json"], env, root)
        )
        assert dump[:5] == b"PGDMP"
        assert len(dump) == record["archive_bytes"] == manifest["archive_bytes"]
        assert hashlib.sha256(dump).hexdigest() == manifest["archive_sha256"]
        assert manifest["service"] == service
        rows = history_rows(root)
        assert len(rows) == 2
        [job] = [row for row in rows if row["service"] == service]
        assert job["job_id"] == record["run_id"] == manifest["run_id"]
        assert job["status"] == "succeeded" and job["elapsed_ms"] >= 0
        assert job["finished_at"] and job["failure_code"] is None
        for key in ("snapshot_id", "archive_bytes", "archive_sha256"):
            assert job[key] == record[key]
        for secret in ("DATABASE_URL", "PGPASSWORD", "RESTIC_PASSWORD", "UNRELATED_SECRET"):
            assert env[secret].encode() not in (root / "state/history.sqlite3").read_bytes()
        archive = root / "check.dump"
        archive.write_bytes(dump)
        assert b"phase2_test" in execute(["pg_restore", "--list", str(archive)], env, root)
        # Decode the entire archive without connecting/restoring to any database.
        sql = execute(["pg_restore", "--file=-", str(archive)], env, root)
        assert b"synthetic-data-" in sql and b"1000\t" in sql
        assert not (root / "state" / service / "work").exists()
        assert record["recovery_point"] is None
        assert record["duration_seconds"] > 0
        print(
            "BACKUP_EVIDENCE",
            json.dumps(
                {
                    k: record[k]
                    for k in (
                        "service",
                        "snapshot_id",
                        "archive_bytes",
                        "duration_seconds",
                        "started_at",
                        "completed_at",
                    )
                }
            ),
        )
    # Query from a fresh process without configuration, DB credentials or tool access.
    cli = setup[2]
    options = ["--state-dir", str(root / "state"), "--json"]
    offline = {"HOME": str(root), "PATH": ""}
    status = safe_result(execute([*cli, "status", *options], offline, root), env)
    assert status["result"] == {
        "jobs": sorted(rows, key=lambda row: row["service"]),
        "truncated": False,
    }
    history = safe_result(
        execute([*cli, "history", "example-postgres", *options], offline, root), env
    )
    assert history["result"]["jobs"] == [status["result"]["jobs"][0]]
    execute(["restic", "check", "--read-data"], env, root)


@pytest.mark.parametrize(
    "failure", ["database_auth", "missing_repository", "unreachable_repository", "restic_auth"]
)
def test_real_failures_leave_no_dump_or_new_snapshot(setup, failure):
    root, env, _, _ = setup
    bad = dict(env)
    if failure == "database_auth":
        bad["DATABASE_URL"] = env["DATABASE_URL"].replace(env["PGPASSWORD"], "wrong-test-password")
    elif failure == "missing_repository":
        bad["RESTIC_REPOSITORY"] = str(root / "does-not-exist")
    elif failure == "unreachable_repository":
        bad["RESTIC_REPOSITORY"] = "rest:https://127.0.0.1:1/unreachable"
    else:
        bad["RESTIC_PASSWORD"] = "wrong-restic-password"
    output = execute(command(setup), bad, root, expected=1)
    assert safe_result(output, bad)["ok"] is False
    [job] = history_rows(root)
    assert job["status"] == "failed" and job["snapshot_id"] is None
    assert job["failure_code"] == (
        "tool_failed" if failure == "database_auth" else "outcome_unknown"
    )
    assert not (root / "state/example-postgres/work").exists()
    assert json.loads(execute(["restic", "--json", "snapshots"], env, root)) == []
    if failure == "missing_repository":
        assert not (root / "does-not-exist").exists()


def wait_for(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    pytest.fail("Timed out waiting for test synchronization")


def lock_held(path):
    if not path.exists():
        return False
    with path.open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True


@pytest.mark.parametrize("termination", ["timeout", "sigterm"])
def test_real_timeout_overlap_and_cleanup(setup, termination):
    root, env, _, _ = setup
    # Hold a real PostgreSQL relation lock so pg_dump waits instead of completing.
    blocker = subprocess.Popen(
        [
            "psql",
            "-X",
            "-c",
            "BEGIN; LOCK TABLE phase2_test IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(30);",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process = None
    try:

        def table_locked():
            raw = execute(
                [
                    "psql",
                    "-X",
                    "-At",
                    "-c",
                    "SELECT count(*) FROM pg_locks WHERE relation='phase2_test'::regclass "
                    "AND mode='AccessExclusiveLock' AND granted",
                ],
                env,
                root,
            )
            return raw.strip() == b"1"

        wait_for(table_locked)
        process = subprocess.Popen(
            command(setup, timeout="1" if termination == "timeout" else "20"),
            env=env,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        wait_for(lambda: lock_held(root / "state/example-postgres/backup.lock"))
        wait_for(lambda: (root / "state/history.sqlite3").exists() and history_rows(root))
        assert history_rows(root)[0]["status"] == "running"
        if termination == "sigterm":
            duplicate = execute(command(setup), env, root, expected=1)
            assert "still running" in safe_result(duplicate, env)["messages"][0]
            process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
        assert process.returncode == 1
        assert not err
        assert safe_result(out, env)["ok"] is False
        assert not (root / "state/example-postgres/work").exists()
        assert not lock_held(root / "state/example-postgres/backup.lock")
        [job] = history_rows(root)
        assert (job["status"], job["failure_code"]) == (
            ("interrupted", "cancelled") if termination == "sigterm" else ("failed", "timeout")
        )
        assert json.loads(execute(["restic", "--json", "snapshots"], env, root)) == []
    finally:
        if process and process.poll() is None:
            process.kill()
            process.wait()
        blocker.terminate()
        blocker.wait()
        # A killed psql may leave its backend query until socket activity resumes.
        execute(
            [
                "psql",
                "-X",
                "-c",
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE pid <> pg_backend_pid() AND query LIKE 'BEGIN; LOCK TABLE phase2_test%';",
            ],
            env,
            root,
        )


def test_download_phase2_backup(setup, monkeypatch):
    from finrecover.artifact import verified_archive
    from finrecover.config import load_config

    root, env, _, config_path = setup
    for key in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD"):
        monkeypatch.setenv(key, env[key])
    record = safe_result(execute(command(setup), env, root), env)["result"]
    with verified_archive(
        load_config(config_path), record["service"], record["snapshot_id"], root / "state"
    ) as archive:
        assert os.fstat(archive.fileno()).st_size == record["archive_bytes"]
        assert hashlib.file_digest(archive, "sha256").hexdigest() == record["archive_sha256"]


def test_upload_survives_history_write_failure(setup):
    root, env, _, _ = setup
    # Hold pg_dump until a competing SQLite writer has acquired the database.
    with subprocess.Popen(
        ["psql", "-Xqw", "-v", "ON_ERROR_STOP=1"],
        env={**env, "PGAPPNAME": "history_blocker"},
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as blocker:
        process = None
        try:
            blocker.stdin.write(b"BEGIN; LOCK TABLE phase2_test IN ACCESS EXCLUSIVE MODE;\n")
            blocker.stdin.flush()
            wait_for(
                lambda: (
                    execute(
                        [
                            "psql",
                            "-XAtw",
                            "-c",
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE application_name='history_blocker' "
                            "AND state='idle in transaction'",
                        ],
                        env,
                        root,
                    ).strip()
                    == b"1"
                )
            )
            process = subprocess.Popen(
                command(setup), env=env, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
            path = root / "state/history.sqlite3"
            wait_for(lambda: path.exists() and history_rows(root))
            [running] = history_rows(root)
            assert running["status"] == "running"
            with closing(sqlite3.connect(path, timeout=1)) as competing:
                competing.execute("BEGIN IMMEDIATE")
                blocker.communicate(b"ROLLBACK;\n", timeout=5)
                out, err = process.communicate(timeout=45)
                assert process.returncode == 1 and not err
                error = safe_result(out, env)
                assert error["ok"] is False and running["job_id"] in error["messages"][0]
                assert "history" in error["messages"][0]
            assert history_rows(root) == [running]
            [snapshot] = json.loads(execute(["restic", "--json", "snapshots"], env, root))
            assert "run:" + running["job_id"] in snapshot["tags"]
            assert not (root / "state/example-postgres/work").exists()

            # Reconciliation cannot infer success or repeat the upload.
            warning = safe_result(execute(command(setup), env, root, expected=1), env)
            assert running["job_id"] in warning["messages"][0]
            assert "unknown upload outcome" in warning["messages"][0]
            [reconciled] = history_rows(root)
            assert reconciled["status"] == "interrupted"
            assert reconciled["failure_code"] == "outcome_unknown"
            assert reconciled["finished_at"] and reconciled["elapsed_ms"] is None
            assert reconciled["snapshot_id"] is None
            assert json.loads(execute(["restic", "--json", "snapshots"], env, root)) == [snapshot]
        finally:
            if process and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            if blocker.poll() is None:
                blocker.kill()


def test_killed_controller_waits_for_orphan_dump_before_reconciliation(setup):
    root, env, cli, _ = setup
    state = root / "state"
    directory = state / "example-postgres"
    lock = directory / "backup.lock"
    work = directory / "work"
    with subprocess.Popen(
        ["psql", "-Xqw", "-v", "ON_ERROR_STOP=1"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as blocker:
        try:
            blocker.stdin.write(b"BEGIN; LOCK TABLE phase2_test IN ACCESS EXCLUSIVE MODE;\n")
            blocker.stdin.flush()

            def relation_lock(condition):
                return (
                    execute(
                        [
                            "psql",
                            "-XAtw",
                            "-c",
                            "SELECT EXISTS(SELECT FROM pg_locks "
                            "WHERE relation='phase2_test'::regclass " + condition + ")",
                        ],
                        env,
                        root,
                    ).strip()
                    == b"t"
                )

            wait_for(lambda: relation_lock("AND granted AND mode='AccessExclusiveLock'"))
            with subprocess.Popen(
                command(setup),
                env=env,
                cwd=root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ) as parent:
                try:
                    wait_for(lambda: relation_lock("AND NOT granted AND mode='AccessShareLock'"))
                    [running] = history_rows(root)
                    assert running["status"] == "running"
                finally:
                    parent.kill()
                    parent.wait(timeout=5)
            assert lock_held(lock)
            assert (work / "pgpass").exists()
            duplicate = safe_result(execute(command(setup), env, root, expected=1), env)
            assert "still running" in duplicate["messages"][0]
            assert history_rows(root) == [running]
            assert (work / "database.dump").exists()
            blocker.communicate(b"ROLLBACK;\n", timeout=5)
        finally:
            if blocker.poll() is None:
                blocker.kill()
    wait_for(lambda: not lock_held(lock))
    # Reads are observational, even once the last worker has released the lock.
    result = safe_result(
        execute([*cli, "status", "--state-dir", str(state), "--json"], env, root), env
    )
    assert result["result"]["jobs"] == [running]
    fresh = safe_result(execute(command(setup), env, root), env)["result"]
    rows = {row["job_id"]: row for row in history_rows(root)}
    assert set(rows) == {running["job_id"], fresh["run_id"]}
    old = rows[running["job_id"]]
    assert old["status"] == old["failure_code"] == "interrupted"
    assert old["finished_at"] and old["elapsed_ms"] is None and old["snapshot_id"] is None
    assert rows[fresh["run_id"]]["status"] == "succeeded"
    assert not work.exists()


def test_real_restic_retains_inherited_service_lock(setup):
    """Block a real Restic reader on stdin after the controller closes its FD."""
    from finrecover.backup import service_lock

    root, env, _, _ = setup
    locks = Path(env["RESTIC_REPOSITORY"]) / "locks"
    with service_lock(root / "state", "example-postgres") as (directory, fd):
        worker = subprocess.Popen(
            ["restic", "--no-cache", "backup", "--stdin"],
            env=env,
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(fd,),
        )
    try:
        wait_for(lambda: any(locks.iterdir()))
        assert lock_held(directory / "backup.lock")
        duplicate = safe_result(execute(command(setup), env, root, expected=1), env)
        assert "still running" in duplicate["messages"][0]
        assert history_rows(root) == []
        worker.communicate(b"synthetic input", timeout=30)
        assert worker.returncode == 0
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=5)
        worker.stdin.close()
    assert not lock_held(directory / "backup.lock")


def test_latest_failure_preserves_previous_confirmed_backup(setup):
    """Exercise the public CLI across fresh processes without querying SQLite directly."""
    root, env, cli, _ = setup
    saved = safe_result(execute(command(setup), env, root), env)["result"]
    bad = {
        **env,
        "DATABASE_URL": env["DATABASE_URL"].replace(env["PGPASSWORD"], "invalid-test-only"),
    }
    failure = execute(command(setup), bad, root, expected=1)
    assert b"invalid-test-only" not in failure
    assert not safe_result(failure, bad)["ok"]

    options = ["--state-dir", str(root / "state"), "--json"]
    offline = {"HOME": str(root), "PATH": ""}

    def query(*args):
        raw = execute([*cli, *args, *options], offline, root)
        assert b"invalid-test-only" not in raw
        return safe_result(raw, env)["result"]

    service = saved["service"]
    recent = query("history", service)
    assert not recent["truncated"]
    failed, succeeded = recent["jobs"]
    assert failed["status"] == "failed" and failed["failure_code"] == "tool_failed"
    assert failed["snapshot_id"] is None and failed["job_id"] != saved["run_id"]
    assert succeeded["status"] == "succeeded" and succeeded["job_id"] == saved["run_id"]
    assert succeeded["snapshot_id"] == saved["snapshot_id"]
    assert query("status") == {"jobs": [failed], "truncated": False}
    assert query("history", service, "--limit", "1") == {"jobs": [failed], "truncated": True}
    snapshots = safe_result(execute(command(setup, "snapshots", service), env, root), env)
    assert [row["snapshot_id"] for row in snapshots["result"]] == [saved["snapshot_id"]]
    assert query("history", service) == recent


def test_profile_capture(setup):
    from finrecover.process import OperationError
    from finrecover.profile import capture_catalog, inspect_archive

    root, env, _, _ = setup
    database = "ledger_" + uuid4().hex
    execute(["createdb", "-T", "template0", "-E", "UTF8", database], env, root)
    env["PGDATABASE"] = database
    env["DATABASE_URL"] = urlsplit(env["DATABASE_URL"])._replace(path="/" + database).geturl()
    render_env = {**env, "LANG": "C", "LC_ALL": "C", "TMPDIR": str(root)}

    def sql(statement):
        return execute(["psql", "-XAtw", "-v", "ON_ERROR_STOP=1", "-c", statement], env, root)

    sql(
        "CREATE TABLE items(id integer PRIMARY KEY, opening_units integer NOT NULL);"
        "CREATE TABLE movements(id integer PRIMARY KEY, item_id integer, delta integer);"
        "INSERT INTO items VALUES(1,10); INSERT INTO movements VALUES(1,1,5),(2,1,-2)"
    )
    checked = [*command(setup, timeout="10"), "--check-profile"]
    raw = execute(checked, env, root)
    result = safe_result(raw, env)["result"]
    assert result["object_profile"] == "postgres15-int4-v1" and not result["recovery_authorized"]
    snapshot_id = result["snapshot_id"]
    stored = execute(["restic", "dump", snapshot_id, "/database.dump"], env, root)
    manifest = json.loads(execute(["restic", "dump", snapshot_id, "/manifest.json"], env, root))
    assert (
        hashlib.sha256(stored).hexdigest() == result["archive_sha256"] == manifest["archive_sha256"]
    )
    assert "object_profile" not in manifest and "recovery_authorized" not in manifest
    (root / "database.dump").write_bytes(stored)
    with (root / "lock").open("wb") as lock:
        with capture_catalog(env, root, 10, lock.fileno()) as (snapshot, tables, _):
            assert set(tables) == {"items", "movements"}
            inspect_archive(tables, render_env, root, 10, lock.fileno())
            blocked = subprocess.run(
                [
                    "psql",
                    "-XAtw",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-v",
                    "VERBOSITY=verbose",
                    "-c",
                    "SET lock_timeout='200ms'; ALTER TABLE items ADD COLUMN hidden text",
                ],
                env=env,
                cwd=root,
                capture_output=True,
                timeout=5,
            )
            assert blocked.returncode != 0 and b"55P03" in blocked.stderr
            sql("CREATE TABLE later(id text)")
            execute(["pg_dump", "-Fc", "--snapshot", snapshot, "-f", "database.dump"], env, root)
            assert b"later" not in execute(["pg_restore", "-l", "database.dump"], env, root)
        inspect_archive(tables, render_env, root, 10, lock.fileno())
        sql("DROP TABLE later")
        for create, remove in [
            ("CREATE TABLE extra(id text PRIMARY KEY)", "DROP TABLE extra"),
            ("CREATE TABLE extra(id int)", "DROP TABLE extra"),
            ("CREATE TABLE extra(a int,b int,PRIMARY KEY(a,b))", "DROP TABLE extra"),
            (
                "ALTER TABLE items ALTER COLUMN opening_units SET DEFAULT 99",
                "ALTER TABLE items ALTER COLUMN opening_units DROP DEFAULT",
            ),
            ("CREATE TABLE extra(id int PRIMARY KEY DEFAULT 1)", "DROP TABLE extra"),
            ("CREATE TABLE extra(id int PRIMARY KEY REFERENCES items)", "DROP TABLE extra"),
            ("CREATE UNLOGGED TABLE extra(id int PRIMARY KEY)", "DROP TABLE extra"),
            ("CREATE SCHEMA extra", "DROP SCHEMA extra"),
            ("CREATE SEQUENCE extra", "DROP SEQUENCE extra"),
            ("CREATE TYPE extra AS ENUM ('x')", "DROP TYPE extra"),
            ("CREATE VIEW extra AS SELECT * FROM items", "DROP VIEW extra"),
            ("CREATE INDEX extra ON items(opening_units)", "DROP INDEX extra"),
            (
                "CREATE FUNCTION extra() RETURNS int LANGUAGE SQL AS 'SELECT 1'",
                "DROP FUNCTION extra()",
            ),
            ("CREATE EXTENSION hstore", "DROP EXTENSION hstore"),
            (
                "CREATE FUNCTION extra() RETURNS trigger LANGUAGE plpgsql "
                "AS 'BEGIN RETURN NEW; END'; "
                "CREATE TRIGGER changed BEFORE INSERT ON items FOR EACH ROW "
                "EXECUTE FUNCTION extra()",
                "DROP TRIGGER changed ON items; DROP FUNCTION extra()",
            ),
            (
                "CREATE TABLE extra(id int PRIMARY KEY, x int GENERATED ALWAYS AS (id+1) STORED)",
                "DROP TABLE extra",
            ),
            (
                "CREATE RULE extra AS ON DELETE TO items DO INSTEAD NOTHING",
                "DROP RULE extra ON items",
            ),
            (
                "ALTER TABLE items ENABLE ROW LEVEL SECURITY",
                "ALTER TABLE items DISABLE ROW LEVEL SECURITY",
            ),
        ]:
            sql(create)
            with pytest.raises(OperationError), capture_catalog(env, root, 10, lock.fileno()):
                pytest.fail("unsupported catalog accepted")
            execute(["pg_dump", "-Fc", "-f", "database.dump"], env, root)
            with pytest.raises(OperationError, match="object profile"):
                inspect_archive(tables, render_env, root, 10, lock.fileno())
            sql(remove)
        with capture_catalog(env, root, 10, lock.fileno()) as (_, clean, _):
            assert clean == tables
    sql("ALTER TABLE items ALTER COLUMN opening_units SET DEFAULT 99")
    rejected = execute(checked, env, root, expected=1)
    assert not safe_result(rejected, env)["ok"]
    assert not (root / "state" / "example-postgres" / "work").exists()
    assert sorted(row["status"] for row in history_rows(root)) == ["failed", "succeeded"]
    assert len(json.loads(execute(["restic", "--json", "snapshots"], env, root))) == 1
    ordinary = safe_result(execute(command(setup), env, root), env)["result"]
    assert "object_profile" not in ordinary


def test_unsigned_snapshot_observations(setup):
    import selectors

    from finrecover.observations import observe_tables
    from finrecover.process import OperationError

    root, env, _, _ = setup
    database = "capture_" + uuid4().hex
    execute(["createdb", "-T", "template0", "-E", "UTF8", database], env, root)
    env["PGDATABASE"] = database
    env["DATABASE_URL"] = urlsplit(env["DATABASE_URL"])._replace(path="/" + database).geturl()
    psql = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"]

    def sql(statement):
        return execute([*psql, "-c", statement], env, root)

    sql(
        "CREATE TABLE items(units integer, id integer PRIMARY KEY);"
        "CREATE TABLE empty(id integer PRIMARY KEY);"
        "INSERT INTO items VALUES(NULL, 2),(-2,-1),(0,1)"
    )
    source = json.loads(
        sql(
            "SELECT json_build_object('system_id', system_identifier::text, "
            "'database_oid', oid::bigint, 'database_name', datname) "
            "FROM pg_control_system(), pg_database WHERE datname=current_database()"
        )
    )
    assert source["database_name"] == database
    rows = bytes.fromhex("01 fffffffe 01 ffffffff 01 00000000 01 00000001 00 01 00000002")
    expected = {
        "public.items": {
            "columns": [
                {"name": "units", "type": "int4", "nullable": True},
                {"name": "id", "type": "int4", "nullable": False},
            ],
            "primary_key": {"name": "items_pkey", "column": "id"},
            "row_count": 3,
            "sha256": hashlib.sha256(rows).hexdigest(),
        },
        "public.empty": {
            "columns": [{"name": "id", "type": "int4", "nullable": False}],
            "primary_key": {"name": "empty_pkey", "column": "id"},
            "row_count": 0,
            "sha256": hashlib.sha256(b"").hexdigest(),
        },
    }
    checked = [*command(setup, timeout="90"), "--capture-evidence"]
    raw = execute(checked, env, root, timeout=120)
    result = safe_result(raw, env)["result"]
    assert result["evidence"] == "unsigned" and result["recovery_authorized"] is False
    assert database.encode() not in raw and b"items_pkey" not in raw
    directory = root / "state" / "example-postgres"
    path = directory / (result["run_id"] + ".observations.json")
    assert path.stat().st_mode & 0o777 == 0o600
    evidence = json.loads(path.read_bytes())
    assert evidence == {
        **{k: result[k] for k in ("service", "snapshot_id", "run_id", "archive_sha256")},
        "profile": "postgres15-int4-v1",
        "source": source,
        "expected": expected,
    }
    stored = execute(["restic", "dump", result["snapshot_id"], "/database.dump"], env, root)
    assert hashlib.sha256(stored).hexdigest() == evidence["archive_sha256"]
    manifest = execute(["restic", "dump", result["snapshot_id"], "/manifest.json"], env, root)
    assert database.encode() not in manifest and b"expected" not in manifest
    assert database.encode() not in (root / "state/history.sqlite3").read_bytes()

    # Independently exercise snapshot import without A1's writer lock. A fresh
    # read here would see the committed update and disagree with the dump.
    tables = {"items": ("items_pkey", "id", {"units": False, "id": True})}
    with (
        subprocess.Popen(
            psql,
            env=env,
            cwd=root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as exporter,
        path.open("rb") as lock,
    ):
        try:
            exporter.stdin.write(
                b"BEGIN ISOLATION LEVEL REPEATABLE READ; "
                b"LOCK TABLE empty IN SHARE UPDATE EXCLUSIVE MODE; "
                b"SELECT pg_export_snapshot();\n"
            )
            exporter.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(exporter.stdout, selectors.EVENT_READ)
                assert ready.select(10)
            snapshot = exporter.stdout.readline().decode().strip()
            # Model the conflicting lock used by routine table maintenance.
            # Production capture must fail immediately and publish nothing.
            denied = execute(checked, env, root, expected=1, timeout=15)
            assert not safe_result(denied, env)["ok"]
            assert list(directory.glob("*.observations.json")) == [path]
            assert len(json.loads(execute(["restic", "--json", "snapshots"], env, root))) == 1
            sql("UPDATE items SET units=999 WHERE id=-1")
            captured = observe_tables(snapshot, tables, env, root, 10, lock.fileno())
            assert captured["public.items"] == expected["public.items"]
            execute(["pg_dump", "-Fc", "--snapshot", snapshot, "-f", "held.dump"], env, root)
            rendered = execute(["pg_restore", "--file=-", "held.dump"], env, root)
            assert b"-2\t-1\n" in rendered and b"999\t-1\n" not in rendered
            assert sql("SELECT units FROM items WHERE id=-1") == b"999\n"
            # Wait for server acknowledgement before testing expiration.
            output, _ = exporter.communicate(b"ROLLBACK; SELECT 1;\n", timeout=10)
            assert exporter.returncode == 0 and output == b"1\n"
        finally:
            if exporter.poll() is None:
                exporter.kill()

    # An expired snapshot must never fall back to a current read.
    with path.open("rb") as lock, pytest.raises(OperationError):
        observe_tables(snapshot, tables, env, root, 10, lock.fileno())

    # COPY stdout exceeds the ordinary 4 MiB diagnostic cap.
    sql("INSERT INTO empty SELECT n FROM generate_series(1,700000) n")
    # Finish bulk-load maintenance before testing the uncontended path.
    # VACUUM conflicts with the profile's deliberate SHARE NOWAIT lock.
    sql("VACUUM (ANALYZE) public.empty")
    second = safe_result(execute(checked, env, root, timeout=120), env)["result"]
    large = json.loads((directory / (second["run_id"] + ".observations.json")).read_bytes())
    digest = hashlib.sha256()
    for n in range(1, 700001):
        digest.update(b"\x01" + n.to_bytes(4, "big"))
    assert large["expected"]["public.empty"]["row_count"] == 700000
    assert large["expected"]["public.empty"]["sha256"] == digest.hexdigest()
    assert large["expected"]["public.items"]["sha256"] != expected["public.items"]["sha256"]
    assert json.loads(path.read_bytes()) == evidence

    sql("ALTER TABLE items ADD COLUMN unsupported text")
    failure = execute(checked, env, root, expected=1)
    assert not safe_result(failure, env)["ok"]
    assert len(list(directory.glob("*.observations.json"))) == 2
    assert not (directory / "work").exists()


def test_live_producer_receipt(setup, monkeypatch):
    from finrecover.config import parse_config
    from finrecover.issuance import enrolled_archive, staged_archive
    from finrecover.process import OperationError
    from finrecover.provenance import NAMESPACE

    root, env, _, _ = setup
    service = "example-postgres"
    guest = os.environ.get("FINRECOVER_GUEST_PRODUCER") == "1"
    database = "guest_source" if guest else "producer_" + uuid4().hex
    if not guest:
        execute(["createdb", "-T", "template0", "-E", "UTF8", database], env, root)
    env["PGDATABASE"] = database
    env["DATABASE_URL"] = urlsplit(env["DATABASE_URL"])._replace(path="/" + database).geturl()
    sql = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-c"]
    execute(
        [
            *sql,
            "CREATE TABLE items(id int PRIMARY KEY); INSERT INTO items VALUES (1);"
            "CREATE TABLE empty(id int PRIMARY KEY)",
        ],
        env,
        root,
    )
    source = json.loads(
        execute(
            [
                *sql,
                "SELECT json_build_object('system_id', system_identifier::text,"
                "'database_oid',oid::bigint,'database_name',datname) "
                "FROM pg_control_system(),pg_database "
                "WHERE datname=current_database()",
            ],
            env,
            root,
        )
    )
    enrollment = root / ".finrecover-producer"
    enrollment.mkdir(mode=0o700)
    signer = enrollment / service
    signer.mkdir(mode=0o700)
    for key in ("signing_key", "other"):
        if guest and key == "signing_key":
            Path("/scratch/signer").rename(signer / key)
            (signer / "signing_key.pub").write_bytes(
                execute(["ssh-keygen", "-y", "-f", key], env, signer)
            )
            continue
        execute(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], env, signer)
    public = " ".join((signer / "signing_key.pub").read_text().split()[:2])
    now = int(time.time())
    policy = dict(
        service=service,
        profile="postgres15-int4-v1",
        source=source,
        valid_from=now - 10,
        expires_at=now + 3600,
        public_key=public,
        revoked_keys=[],
    )
    current = signer / "policy.json"
    independent = root / "independent.json"
    for path in (current, independent):
        path.touch(mode=0o600)
        path.write_text(json.dumps(policy))
    state = root / "state"
    signed = [*command(setup, timeout="60"), "--sign-receipt"]
    raw = execute(signed, env, root, timeout=120)
    result = safe_result(raw, env)["result"]
    assert result["backup"] == "succeeded" and result["evidence"] == "signed"
    assert result["recovery_authorized"] is False
    assert database.encode() not in raw and public.encode() not in raw
    path = state / service / (result["run_id"] + ".receipt.json")
    assert path.stat().st_mode & 0o777 == 0o600
    bundle = path.read_bytes()
    pair = json.loads(bundle)
    receipt = json.loads(pair["receipt"])
    assert receipt["source"] == source
    assert set(receipt["expected"]) == {"public.items", "public.empty"}
    assert receipt["expected"]["public.items"]["row_count"] == 1
    for field in ("service", "snapshot_id", "run_id", "archive_sha256"):
        assert receipt[field] == result[field]
    for key in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD"):
        monkeypatch.setenv(key, env[key])

    def verify(data):
        return enrolled_archive(
            parse_config(TEMPLATE),
            service,
            result["snapshot_id"],
            root / "reader",
            data,
            independent,
        )

    with verify(bundle) as (archive, expected):
        assert archive.tell() == 0
        assert hashlib.file_digest(archive, "sha256").hexdigest() == receipt["archive_sha256"]
        assert expected == receipt["expected"]

    snapshot = result["snapshot_id"]
    stored = execute(["restic", "dump", snapshot, "/database.dump"], env, root)
    transfer = root / "transfer.dump"
    transfer.touch(mode=0o600)
    transfer.write_bytes(stored)

    def stage(stream, selected=snapshot):
        return staged_archive(service, selected, root / "reader", bundle, independent, stream)

    with transfer.open("rb") as stream, stage(stream) as (archive, evidence):
        transfer.write_bytes(b"changed")
        assert evidence == receipt
        assert os.fstat(archive.fileno()).st_nlink == 0
        assert fcntl.fcntl(archive, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY
        assert archive.read() == stored
    with transfer.open("rb") as stream, pytest.raises(OperationError), stage(stream):
        pytest.fail("changed transfer accepted")
    transfer.write_bytes(stored)
    with transfer.open("rb") as stream, pytest.raises(OperationError), stage(stream, "0" * 64):
        pytest.fail("wrong snapshot accepted")

    if os.environ.get("FINRECOVER_TEST_HANDOFF") == "1":
        # Disposable CI fixture only. Production trust must arrive independently.
        for name, data in {
            "archive": stored,
            "snapshot": snapshot.encode(),
            "bundle": bundle,
        }.items():
            destination = Path("/handoff") / name
            destination.touch(mode=0o600, exist_ok=False)
            destination.write_bytes(data)
        if not guest:
            public_fixture = Path("/public/policy.json")
            public_fixture.touch(mode=0o644, exist_ok=False)
            public_fixture.write_bytes(independent.read_bytes())

    def reject(data):
        with pytest.raises(OperationError), verify(data):
            pytest.fail("unapproved evidence accepted")

    reject(
        json.dumps(
            {**pair, "receipt": pair["receipt"].replace('"row_count":1', '"row_count":2')}
        ).encode()
    )
    reject(json.dumps({**pair, "signature": "invalid"}).encode())
    independent.write_text(json.dumps({**policy, "revoked_keys": [public]}))
    reject(bundle)
    with transfer.open("rb") as stream, pytest.raises(OperationError), stage(stream):
        pytest.fail("revoked producer accepted offline")
    independent.write_text(json.dumps({**policy, "expires_at": now - 1}))
    reject(bundle)
    for change in (
        {"source": {**source, "database_oid": 1}},
        {"public_key": " ".join((signer / "other.pub").read_text().split()[:2])},
    ):
        independent.write_text(json.dumps({**policy, **change}))
        reject(bundle)
    independent.write_text(json.dumps(policy))

    # Even a genuine signature cannot make partial coverage or wrong bindings valid.
    for fault in ("missing", "count", "run_id", "archive_sha256", "snapshot_id"):
        wrong = copy.deepcopy(receipt)
        if fault == "missing":
            del wrong["expected"]["public.empty"]
        elif fault == "count":
            wrong["expected"]["public.items"]["row_count"] += 1
        else:
            wrong[fault] = "0" * len(wrong[fault])
        message = json.dumps(wrong, sort_keys=True, separators=(",", ":"))
        (signer / fault).write_text(message)
        execute(
            ["ssh-keygen", "-Y", "sign", "-n", NAMESPACE, "-f", "signing_key", fault], env, signer
        )
        reject(
            json.dumps(
                {"receipt": message, "signature": (signer / (fault + ".sig")).read_text()}
            ).encode()
        )

    # A failed issuance preserves the confirmed backup and never signs an old file.
    (state / service / "old.observations.json").write_text(pair["receipt"])
    for update in (
        {"revoked_keys": [public]},
        {"source": {**source, "database_oid": 1}},
        {"public_key": " ".join((signer / "other.pub").read_text().split()[:2])},
    ):
        current.write_text(json.dumps({**policy, **update}))
        rejected = safe_result(execute(signed, env, root, expected=1, timeout=120), env)
        assert not rejected["ok"]
        outcome = rejected["result"]
        assert outcome["backup"] == "succeeded" and outcome["evidence"] == "unconfirmed"
        assert outcome["recovery_authorized"] is False
        assert any(
            row["snapshot_id"] == outcome["snapshot_id"] and row["status"] == "succeeded"
            for row in history_rows(root)
        )
        assert list((state / service).glob("*.receipt.json")) == [path]
        assert not (state / service / "work").exists()
