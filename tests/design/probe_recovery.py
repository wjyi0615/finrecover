"""Phase 3.1 experiment. Run as a non-root user with PostgreSQL 15 tools on PATH."""

import os
import shutil
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path


def run(args, env, *, error=None):
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=30)
    if error is None:
        if result.returncode:
            raise RuntimeError(f"{args[0]} failed: {result.stderr}")
        return result.stdout.strip()
    assert result.returncode and error in result.stderr, (args[0], result.stderr)


def disposable_clusters(root, stack):
    base = {"PATH": os.environ["PATH"], "LC_ALL": "C", "HOME": str(root), "PGCONNECT_TIMEOUT": "3"}

    def init(name):
        data = root / name
        run(
            [
                "initdb",
                "-D",
                data,
                "-U",
                "bootstrap",
                "--auth-local=trust",
                "--auth-host=reject",
                "--no-locale",
            ],
            base,
        )
        return data

    def start(data):
        socket = root / (data.name + "-socket")
        socket.mkdir(mode=0o700)
        # Trust authentication is confined to this private test socket and OS account.
        with (data / "postgresql.conf").open("a") as conf:
            conf.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{socket}'\n")
        run(["pg_ctl", "-D", data, "-l", data / "log", "-w", "start"], base)
        stack.callback(run, ["pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"], base)
        return {**base, "PGHOST": str(socket), "PGUSER": "bootstrap", "PGDATABASE": "postgres"}

    print(run(["postgres", "--version"], base), flush=True)
    source_data = init("source")
    clone_data = root / "clone"
    shutil.copytree(source_data, clone_data)  # offline physical clone of a new fixture
    source, clone, target = start(source_data), start(clone_data), start(init("target"))
    return source, clone, target


def sql(env, query, error=None):
    return run(["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-c", query], env, error=error)


def probe(root, stack):
    source, clone, target = disposable_clusters(root, stack)
    identity = "SELECT system_identifier FROM pg_control_system()"
    source_id = sql(source, identity)
    assert source_id.isdecimal() and sql(target, identity) != source_id
    alias = root / "alias"
    alias.symlink_to(source["PGHOST"])
    assert sql({**source, "PGHOST": str(alias)}, identity) == source_id
    # A fresh connection follows changed routing after a successful preflight.
    alias.unlink()
    alias.symlink_to(target["PGHOST"])
    assert sql({**source, "PGHOST": str(alias)}, identity) == sql(target, identity)
    sql(source, "CREATE DATABASE other TEMPLATE template0")
    assert sql({**source, "PGDATABASE": "other"}, identity) == source_id
    assert sql(clone, identity) == source_id
    print("PASS independent clusters, socket alias, second database, physical clone", flush=True)

    sql(target, "CREATE ROLE loader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION")
    sql({**source, "PGUSER": "loader"}, "SELECT 1", error='role "loader" does not exist')
    sql(target, "REVOKE EXECUTE ON FUNCTION pg_catalog.pg_control_system() FROM PUBLIC")
    sql({**target, "PGUSER": "loader"}, identity, error="permission denied for function")
    sql(target, "GRANT EXECUTE ON FUNCTION pg_catalog.pg_control_system() TO loader")
    assert sql({**target, "PGUSER": "loader"}, identity) == sql(target, identity)
    sql(target, "CREATE ROLE outsider LOGIN")
    sql(target, "CREATE DATABASE drill TEMPLATE template0 ALLOW_CONNECTIONS false")
    admin = {**target, "PGDATABASE": "drill"}
    loader = {**admin, "PGUSER": "loader"}
    outsider = {**admin, "PGUSER": "outsider"}
    sql(loader, "SELECT 1", error="not currently accepting connections")
    sql(target, "REVOKE ALL ON DATABASE drill FROM PUBLIC")
    sql(target, "GRANT CONNECT ON DATABASE drill TO loader")
    sql(target, "ALTER DATABASE drill ALLOW_CONNECTIONS true")
    sql(outsider, "SELECT 1", error="permission denied for database")
    sql(loader, "CREATE ROLE forbidden", error="permission denied")
    sql(loader, "CREATE TABLE forbidden(id int)", error="permission denied")
    sql(admin, "GRANT CREATE ON SCHEMA public TO loader")
    print("PASS fresh database closed at birth, ACL and minimal role", flush=True)

    # Counterexample: new CONNECT checks cannot evict an already admitted writer.
    sql(admin, "CREATE TABLE witness(id int); GRANT INSERT ON witness TO outsider")
    sql(target, "GRANT CONNECT ON DATABASE drill TO outsider")
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
        env={**outsider, "PGAPPNAME": "witness_writer"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as writer:
        try:
            for _ in range(100):
                if (
                    sql(
                        admin,
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE application_name='witness_writer' AND state='idle'",
                    )
                    == "1"
                ):
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("Writer did not connect")
            sql(target, "REVOKE CONNECT ON DATABASE drill FROM outsider")
            sql(outsider, "SELECT 1", error="permission denied for database")
            writer.communicate("INSERT INTO witness VALUES(1);\n", timeout=5)
            assert writer.returncode == 0 and sql(admin, "SELECT count(*) FROM witness") == "1"
        finally:
            if writer.poll() is None:
                writer.kill()
    print("PASS existing session still writes after CONNECT revoked", flush=True)

    # Fresh names are one-use. A collision fails before any existing DB is touched.
    sql(target, "CREATE DATABASE drill TEMPLATE template0", error="already exists")
    sql(
        source,
        "CREATE TABLE a_first(id integer PRIMARY KEY); "
        "INSERT INTO a_first VALUES(7); CREATE TABLE z_last(id integer)",
    )
    dump = root / "fixture.dump"
    run(["pg_dump", "-Fc", "--no-password", "-f", dump], source)
    args = [
        "pg_restore",
        "--single-transaction",
        "--exit-on-error",
        "--no-owner",
        "--no-privileges",
        "--no-password",
        "--dbname=drill",
        dump,
    ]
    # Deliberate conflict only in this synthetic fault-injection DB.
    sql(loader, "CREATE TABLE z_last(id integer)")
    run(args, loader, error="already exists")
    assert sql(admin, "SELECT to_regclass('public.a_first') IS NULL") == "t"
    assert sql(admin, "SELECT count(*) FROM witness") == "1"
    sql(target, "CREATE DATABASE clean_drill TEMPLATE template0 ALLOW_CONNECTIONS false")
    sql(
        target,
        "REVOKE ALL ON DATABASE clean_drill FROM PUBLIC; "
        "GRANT CONNECT ON DATABASE clean_drill TO loader",
    )
    sql(target, "ALTER DATABASE clean_drill ALLOW_CONNECTIONS true")
    clean = {**admin, "PGDATABASE": "clean_drill"}
    sql(clean, "GRANT CREATE ON SCHEMA public TO loader")
    args[args.index("--dbname=drill")] = "--dbname=clean_drill"
    run(args, {**clean, "PGUSER": "loader"})
    assert sql(clean, "SELECT id FROM a_first") == sql(source, "SELECT id FROM a_first") == "7"
    assert (
        sql(
            clean,
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid='a_first'::regclass AND contype='p'",
        )
        == "PRIMARY KEY (id)"
    )
    print(
        "PASS restricted-role fixture restore, row and primary key, transactional rollback",
        flush=True,
    )


if __name__ == "__main__":
    if os.geteuid() == 0 or not __debug__:
        raise SystemExit("Use a non-root user and enabled Python assertions.")
    # A short socket path also fits the macOS sockaddr_un limit.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="fr31-") as scratch, ExitStack() as stack:
        probe(Path(scratch), stack)
