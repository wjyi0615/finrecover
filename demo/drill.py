"""Checkout-only synthetic drill. No external data, routes or recovery credentials."""

import hashlib
import json
import os
import secrets
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from finrecover.allocation import ClosedCluster
from finrecover.backup import backup_service, list_snapshots, tool_environment
from finrecover.config import TEMPLATE, ConfigError, parse_config
from finrecover.history import HistoryError, open_history, read_jobs
from finrecover.issuance import enrolled_archive
from finrecover.observations import PROFILE
from finrecover.process import OperationError, run_tool
from finrecover.verification import verify_rows, verify_schema

STEPS = (
    "PostgreSQL backup",
    "Encrypted snapshot",
    "Isolated restore",
    "Schema verification",
    "Data hash verification",
    "Source preservation",
)
SEED = """
CREATE TABLE items(id int PRIMARY KEY, opening_units int NOT NULL);
CREATE TABLE movements(id int PRIMARY KEY, item_id int NOT NULL, delta int NOT NULL);
INSERT INTO items VALUES (1,10);
INSERT INTO movements VALUES (1,1,5),(2,1,-2);
"""
BALANCE = """SELECT opening_units + (SELECT sum(delta) FROM public.movements WHERE item_id=1)
             FROM public.items WHERE id=1"""
SOURCE = """SELECT json_build_object('system_id',system_identifier::text,
    'database_oid',oid::bigint,'database_name',datname)
    FROM pg_control_system(),pg_database WHERE datname=current_database()"""
SOURCE_STATE = """SELECT table_name,column_name,data_type,is_nullable
          FROM information_schema.columns WHERE table_schema='public'
          ORDER BY table_name,ordinal_position;
          SELECT conrelid,pg_get_constraintdef(oid) FROM pg_constraint
          WHERE connamespace='public'::regnamespace ORDER BY conrelid,conname;
          SELECT * FROM public.items ORDER BY id;
          SELECT * FROM public.movements ORDER BY id"""


def require(condition):
    if not condition:
        raise OperationError("Synthetic drill condition failed.")


def passed(report, **evidence):
    step = next(name for name in STEPS if report["checks"][name]["status"] == "not_run")
    report["checks"][step] = {"status": "passed", **evidence}
    print(f"{step:<25} PASS", file=sys.stderr, flush=True)


@contextmanager
def source(root):
    """Own a fresh loopback-only producer. All setup writes use its private socket."""
    base = tool_environment(root)
    password = secrets.token_hex(32)
    (root / "pw").write_text(password + "\n")
    run_tool(
        [
            "initdb",
            "-D",
            "source",
            "-U",
            "producer",
            "--no-locale",
            "-E",
            "UTF8",
            "-A",
            "scram-sha-256",
            "--pwfile=pw",
        ],
        base,
        root,
        60,
        "source init",
    )
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = str(probe.getsockname()[1])
    env = dict(
        base,
        PGHOST=str(root),
        PGPORT=port,
        PGUSER="producer",
        PGDATABASE="postgres",
        PGPASSWORD=password,
        PGCONNECT_TIMEOUT="3",
    )

    def sql(statement):
        return run_tool(
            ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-c", statement],
            env,
            root,
            15,
            "source query",
        ).strip()

    with subprocess.Popen(
        ["postgres", "-D", "source", "-h", "127.0.0.1", "-k", str(root), "-p", port],
        cwd=root,
        env=base,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as server:
        try:
            deadline = time.monotonic() + 30
            pid = root / "source/postmaster.pid"
            while not (pid.exists() and pid.read_text().rstrip().endswith("ready")):
                require(server.poll() is None and time.monotonic() < deadline)
                time.sleep(0.05)
            os.environ["DATABASE_URL"] = (
                f"postgresql://producer:{password}@127.0.0.1:{port}/postgres?sslmode=disable"
            )
            yield sql
        finally:
            if server.poll() is None:
                server.send_signal(signal.SIGINT)
            try:
                require(server.wait(timeout=10) == 0)
            except subprocess.TimeoutExpired:
                server.kill()
                raise


def enroll(root, service, identity):
    signer = root / ".finrecover-producer" / service
    signer.mkdir(parents=True)
    run_tool(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "synthetic", "-f", "signing_key"],
        tool_environment(root),
        signer,
        15,
        "demo key",
    )
    now = int(time.time())
    policy = json.dumps(
        dict(
            service=service,
            profile=PROFILE,
            source=identity,
            valid_from=now - 1,
            expires_at=now + 900,
            revoked_keys=[],
            public_key=" ".join((signer / "signing_key.pub").read_text().split()[:2]),
        )
    )
    (signer / "policy.json").write_text(policy)
    selection = root / "demo-policy.json"
    selection.write_text(policy)
    return selection


def admit_demo_roles(cluster):
    # Only this private, single-user synthetic cluster permits the demo peer map.
    db, loader, user = cluster.database, cluster.loader, cluster.user
    (cluster.data / "pg_ident.conf").write_text(f"demo {user} {loader}\ndemo {user} verifier\n")
    hba = cluster.run / "bootstrap.hba"
    hba.write_text(
        f'local postgres,{db} "{user}" peer\n'
        f"local {db} {loader},verifier peer map=demo\nlocal all all reject\n"
    )
    previous = cluster.sql("SELECT pg_conf_load_time()")
    require(cluster.sql("SELECT pg_reload_conf()") == b"t")
    while cluster.sql("SELECT pg_conf_load_time()") == previous:
        time.sleep(0.05)
    hba.unlink()
    cluster.sql(f"ALTER DATABASE {db} CONNECTION LIMIT 1")
    cluster.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS true")
    cluster.sql(f"GRANT CREATE ON SCHEMA public TO {loader}", db)
    cluster.sql(f"GRANT CONNECT ON DATABASE {db} TO {loader}")
    cluster.sql(f"ALTER ROLE {loader} LOGIN CONNECTION LIMIT 1")


def connection(cluster, role):
    return f"dbname={cluster.database} user={role} requirepeer={cluster.user}"


@contextmanager
def sealed_reader(cluster):
    db = cluster.database
    cluster.sql(f"ALTER ROLE {cluster.loader} NOLOGIN")
    cluster.sql("CREATE ROLE verifier LOGIN CONNECTION LIMIT 1")
    cluster.sql("GRANT SELECT ON public.items, public.movements TO verifier", db)
    cluster.sql(f"GRANT CONNECT ON DATABASE {db} TO verifier")
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", connection(cluster, "verifier")],
        cwd=cluster.run,
        env=cluster.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as reader:
        try:
            reader.stdin.write(
                b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SHOW transaction_read_only;\n"
            )
            reader.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(reader.stdout, selectors.EVENT_READ)
                require(ready.select(cluster.remaining()) and reader.stdout.readline() == b"on\n")
            cluster.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS false")
            cluster.sql("ALTER ROLE verifier NOLOGIN")
            require(
                cluster.sql(f"SELECT usename FROM pg_stat_activity WHERE datname='{db}'")
                == b"verifier"
            )
            yield reader
        finally:
            if reader.poll() is None:
                reader.kill()


def recover(root, identity, archive, expected, backup, report):
    state = root / "state"
    epoch = uuid.uuid4().hex
    run = root / epoch
    run.mkdir()
    start = time.monotonic_ns()
    with open_history(state) as jobs:
        jobs.migrate_recovery()
        with ClosedCluster(run, 180).started() as cluster:
            target = cluster.allocate(identity["system_id"])
            ref = hashlib.sha256(json.dumps(target, sort_keys=True).encode()).hexdigest()
            jobs.start_restore(
                backup["service"],
                epoch,
                backup["run_id"],
                backup["snapshot_id"],
                backup["archive_sha256"],
                ref,
            )
            admit_demo_roles(cluster)
            require(cluster.live(identity["system_id"]) == (target["system_id"], target["started"]))
            load = time.monotonic_ns()
            run_tool(
                [
                    "pg_restore",
                    "--single-transaction",
                    "--exit-on-error",
                    "--no-owner",
                    "--no-privileges",
                    "--no-password",
                    "--dbname",
                    connection(cluster, cluster.loader),
                ],
                cluster.env,
                run,
                cluster.remaining(),
                "demo restore",
                stdin_file=archive,
            )
            database_ns = time.monotonic_ns() - load
            with sealed_reader(cluster) as reader:
                total = time.monotonic_ns() - start
                jobs.finish_recovery(
                    epoch,
                    "restored_pending_verification",
                    database_restore_ns=database_ns,
                    restore_total_ns=total,
                )
                passed(
                    report,
                    restore_id=epoch,
                    database_restore_ns=database_ns,
                    restore_total_ns=total,
                    separate_cluster=True,
                    target_tcp=False,
                )
                check = jobs.start_verify(epoch, ref)
                started = time.monotonic_ns()
                tables = verify_schema(reader, target["database_oid"], expected, cluster.deadline)
                require(set(tables) == {"items", "movements"})
                passed(report, tables=sorted(tables), profile=PROFILE)
                observed = verify_rows(reader, tables, expected, cluster.deadline)
                balance, _ = reader.communicate(
                    (BALANCE + "; COMMIT;\n").encode(), timeout=cluster.remaining()
                )
                require(reader.returncode == 0 and balance.strip() == b"13")
                elapsed = time.monotonic_ns() - started
            require(cluster.live(identity["system_id"]) == (target["system_id"], target["started"]))
        jobs.finish_recovery(check, "verified", verification_ns=elapsed)
    rows, more = read_jobs(state, backup["service"], 3)
    require(
        not more
        and {r["job_id"]: r["status"] for r in rows}
        == {
            backup["run_id"]: "succeeded",
            epoch: "restored_pending_verification",
            check: "verified",
        }
    )
    passed(
        report,
        verification_id=check,
        verification_ns=elapsed,
        linked_history=True,
        restored_units=13,
        tables={
            name: dict(**values, signed_sha256=expected[name]["sha256"])
            for name, values in observed.items()
        },
    )


def drill(root, report):
    base = tool_environment(root)
    os.environ.clear()
    os.environ.update(base)
    os.environ.update(
        RESTIC_REPOSITORY=str(root / "repository"), RESTIC_PASSWORD=secrets.token_hex(32)
    )
    config = parse_config(TEMPLATE)
    service = config.services[0]
    state = root / "state"
    repo_env = dict(
        tool_environment(root),
        RESTIC_REPOSITORY=os.environ["RESTIC_REPOSITORY"],
        RESTIC_PASSWORD=os.environ["RESTIC_PASSWORD"],
    )
    run_tool(["restic", "--no-cache", "init"], repo_env, root, 60, "demo repository")
    with source(root) as sql:
        sql(SEED)
        identity = json.loads(sql(SOURCE))
        require(sql(BALANCE) == b"13")
        policy = enroll(root, service.name, identity)
        backup = backup_service(config, service, state, 90, sign_receipt=True)
        require(backup["backup"] == "succeeded" and backup["evidence"] == "signed")
        passed(
            report,
            backup_id=backup["run_id"],
            archive_bytes=backup["archive_bytes"],
            archive_sha256=backup["archive_sha256"],
            snapshot_units=13,
        )
        sql("INSERT INTO movements VALUES (3,1,7)")
        before = sql(SOURCE_STATE)
        require(sql(BALANCE) == b"20")
        snapshots = list_snapshots(config, service, state, 60)
        require([s["snapshot_id"] for s in snapshots] == [backup["snapshot_id"]])
        run_tool(
            ["restic", "--no-cache", "check", "--read-data"], repo_env, root, 90, "repository check"
        )
        bundle = (state / service.name / (backup["run_id"] + ".receipt.json")).read_bytes()
        with enrolled_archive(
            config, service.name, backup["snapshot_id"], root / "reader", bundle, policy, timeout=90
        ) as (archive, expected):
            passed(report, snapshot_id=backup["snapshot_id"], signed_readback=True)
            recover(root, identity, archive, expected, backup, report)
        require(
            json.loads(sql(SOURCE)) == identity
            and sql(SOURCE_STATE) == before
            and sql(BALANCE) == b"20"
        )
        passed(report, source_units=20, post_backup_change_preserved=True)


def main():
    if len(sys.argv) != 1 or os.geteuid() == 0:
        return 2
    os.umask(0o077)
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    signal.signal(signal.SIGHUP, signal.default_int_handler)
    report = dict(
        demo="finrecover-synthetic-v1",
        status="failed",
        production_authorized=False,
        isolation="disposable clusters on one trusted development runtime",
        started_at=datetime.now(UTC).isoformat(),
        checks={name: {"status": "not_run"} for name in STEPS},
    )
    try:
        with tempfile.TemporaryDirectory(prefix="fr-", dir="/tmp") as scratch:
            root = Path(scratch).resolve()
            drill(root, report)
        require(all(item["status"] == "passed" for item in report["checks"].values()))
        report["status"] = "passed"
        print(
            "Restored stock: 13 units   |   Source after later receipt: 20 units", file=sys.stderr
        )
    except (
        OperationError,
        ConfigError,
        HistoryError,
        OSError,
        subprocess.TimeoutExpired,
        KeyboardInterrupt,
        ValueError,
        KeyError,
    ):
        step = next(
            (name for name in STEPS if report["checks"][name]["status"] == "not_run"), "Cleanup"
        )
        report["checks"][step] = {"status": "failed"}
        print(f"{step:<25} FAIL", file=sys.stderr)
    report["finished_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
