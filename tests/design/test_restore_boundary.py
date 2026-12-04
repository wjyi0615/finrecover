"""Real tools, private synthetic inputs only. Product restore is still gated."""

import hashlib
import json
import multiprocessing
import os
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

import pytest
from fixture_verification import EVIDENCE
from probe_recovery import disposable_clusters, run, sql
from producer_receipt import check_fixture_signature, dump_source_snapshot

from finrecover.config import TEMPLATE, parse_config
from finrecover.process import OperationError
from finrecover.provenance import producer_archive

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_RESTORE_PROBE") != "1",
        reason="requires non-root private PostgreSQL server tools and Restic",
    ),
]


def wait_for_session(admin, condition, *, present=True):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        found = sql(admin, f"SELECT EXISTS(SELECT FROM pg_stat_activity WHERE {condition})")
        if found == ("t" if present else "f"):
            return
        time.sleep(0.05)
    pytest.fail("Expected disposable server session state was not observed")


@contextmanager
def client(args, env, stdin):
    with subprocess.Popen(
        args, env=env, stdin=stdin, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def interrupted_trials(admin, loader, args, archive):
    # Force real pg_restore to wait after its first CREATE, inside its transaction.
    with client(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
        {**admin, "PGAPPNAME": "holding_fixture"},
        subprocess.PIPE,
    ) as holder:
        holder.stdin.write(b"BEGIN; CREATE TABLE sample(id integer);\n")
        holder.stdin.flush()
        wait_for_session(
            admin, "application_name='holding_fixture' AND state='idle in transaction'"
        )
        for case in ("client_timeout", "server_cancel"):
            archive.seek(0)
            with client(args, loader, archive) as worker:
                wait_for_session(
                    admin,
                    "application_name='restore_trial' AND wait_event_type='Lock' "
                    "AND query LIKE '%CREATE TABLE public.sample%'",
                )
                if case == "client_timeout":
                    with pytest.raises(subprocess.TimeoutExpired):
                        worker.wait(timeout=0.2)
                    worker.kill()
                    assert worker.wait(timeout=5) < 0
                    # Test bootstrap can fence the server side. The product has no such authority.
                    sql(
                        admin,
                        "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                        "WHERE application_name='restore_trial'",
                    )
                else:
                    assert (
                        sql(
                            admin,
                            "SELECT pg_cancel_backend(pid) FROM pg_stat_activity "
                            "WHERE application_name='restore_trial'",
                        )
                        == "t"
                    )
                    assert worker.wait(timeout=5) == 1
            assert sql(admin, "SELECT to_regclass('public.a_first') IS NULL") == "t"
        holder.stdin.close()
        assert holder.wait(timeout=5) == 0
    assert sql(admin, "SELECT to_regclass('public.sample') IS NULL") == "t"


def advisory_lease_loss(admin, loader):
    # One controller loses its SQL lock while an already admitted transaction is open.
    session = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"]
    with client(session, {**admin, "PGAPPNAME": "lease_fixture"}, subprocess.PIPE) as controller:
        controller.stdin.write(b"SELECT pg_advisory_lock(33);\n")
        controller.stdin.flush()
        wait_for_session(
            admin,
            "application_name='lease_fixture' AND state='idle' AND "
            "pid IN (SELECT pid FROM pg_locks WHERE locktype='advisory' AND granted)",
        )
        with client(session, {**loader, "PGAPPNAME": "writer_fixture"}, subprocess.PIPE) as writer:
            writer.stdin.write(b"BEGIN; INSERT INTO a_first VALUES(33);\n")
            writer.stdin.flush()
            wait_for_session(
                admin, "application_name='writer_fixture' AND state='idle in transaction'"
            )
            controller.stdin.close()
            assert controller.wait(timeout=5) == 0
            assert sql(admin, "SELECT pg_try_advisory_lock(33)") == "t"
            writer.communicate(b"COMMIT;\n", timeout=5)
            assert writer.returncode == 0
    assert sql(admin, "SELECT id FROM a_first") == "33"


def fence_trial_database(target, loader):
    # Only the external test bootstrap holds the administrative connection to postgres.
    session = ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"]
    with client(session, {**loader, "PGAPPNAME": "stale_fixture"}, subprocess.PIPE) as writer:
        writer.stdin.write(b"BEGIN; INSERT INTO public.a_first VALUES(34);\n")
        writer.stdin.flush()
        wait_for_session(
            target,
            "datname='trial' AND application_name='stale_fixture' AND state='idle in transaction'",
        )
        sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS false")
        sql(loader, "SELECT 1", error="not currently accepting connections")
        assert (
            sql(
                target,
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname='trial'",
            )
            == "t"
        )
        writer.communicate(b"COMMIT;\n", timeout=5)
        assert writer.returncode != 0
    assert sql(target, "SELECT count(*) FROM pg_stat_activity WHERE datname='trial'") == "0"
    assert sql(target, "SELECT datallowconn FROM pg_database WHERE datname='trial'") == "f"
    sql(loader, "SELECT 1", error="not currently accepting connections")


def restore_with_competitor(target, admin, loader, args, archive):
    # Hold a catalog conflict just long enough to observe the real restore
    # connection. This is a test synchronization point, never an admission API.
    sql(target, "ALTER ROLE loader CONNECTION LIMIT 1")
    with client(["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"], admin, subprocess.PIPE) as holder:
        holder.stdin.write(b"BEGIN; CREATE TABLE public.sample(id integer);\n")
        holder.stdin.flush()
        wait_for_session(target, "datname='trial' AND state='idle in transaction'")
        start = time.monotonic()
        with client(args, loader, archive) as writer:
            wait_for_session(
                target,
                "datname='trial' AND usename='loader' AND wait_event_type='Lock' "
                "AND query LIKE '%CREATE TABLE public.sample%'",
            )
            sql(loader, "SELECT 1", error="too many connections for role")
            sql(target, "ALTER ROLE loader NOLOGIN")
            sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS false")
            sql(admin, "SELECT 1", error="not currently accepting connections")
            holder.stdin.write(b"ROLLBACK;\n")
            holder.stdin.close()
            assert holder.wait(timeout=5) == 0
            assert writer.wait(timeout=30) == 0
            elapsed = time.monotonic() - start
    wait_for_session(target, "datname='trial'", present=False)
    # Only bootstrap may prepare SELECT grants. The loader remains disabled.
    sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS true")
    sql(loader, "SELECT 1", error="not permitted to log in")
    return elapsed


def observe_with_admission_closed(target, admin, reader, query):
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
        env=reader,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as session:
        try:
            session.stdin.write(b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n")
            session.stdin.flush()
            wait_for_session(
                target, "datname='trial' AND usename='verifier' AND state='idle in transaction'"
            )
            sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS false")
            sql(target, "ALTER ROLE verifier NOLOGIN")
            sql(admin, "SELECT 1", error="not currently accepting connections")
            sql(reader, "SELECT 1", error="not permitted to log in")
            assert (
                sql(target, "SELECT usename FROM pg_stat_activity WHERE datname='trial'")
                == "verifier"
            )
            output, _ = session.communicate((query + "; COMMIT;\n").encode(), timeout=10)
            assert session.returncode == 0
        finally:
            if session.poll() is None:
                session.kill()
    wait_for_session(target, "datname='trial'", present=False)
    assert sql(target, "SELECT datallowconn FROM pg_database WHERE datname='trial'") == "f"
    return json.loads(output)


@pytest.mark.parametrize("damage", ["none", "same_count", "schema"])
def test_verified_fixture_and_authorization_boundary(monkeypatch, damage):
    assert os.geteuid() != 0 and __debug__
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="fr33-") as tmp, ExitStack() as stack:
        root = Path(tmp)
        source, _, target = disposable_clusters(root, stack)
        service = "example-postgres"
        sql(
            source,
            "CREATE TABLE a_first(id integer); CREATE TABLE sample(id integer PRIMARY KEY); "
            "INSERT INTO sample VALUES(7)",
        )
        dump = root / "database.dump"
        source_identity = dump_source_snapshot(source, dump)
        run_id = uuid.uuid4().hex
        with dump.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest = {
            "format_version": 1,
            "service": service,
            "run_id": run_id,
            "archive_bytes": dump.stat().st_size,
            "archive_sha256": digest,
            "started_at": "2026-01-01T00:00:00Z",
            "dump_completed_at": "2026-01-01T00:00:01Z",
            "recovery_point": None,
        }
        (root / "manifest.json").write_text(json.dumps(manifest))
        # An ordinary repository writer can supply every v1 identity field by itself.
        repo_env = {"PATH": os.environ["PATH"], "HOME": tmp}
        for key, value in {
            "RESTIC_PASSWORD": secrets.token_hex(32),
            "RESTIC_REPOSITORY": str(root / "repo"),
        }.items():
            repo_env[key] = value
            monkeypatch.setenv(key, value)

        def restic(*args):
            return subprocess.run(
                ["restic", "--no-cache", *args],
                env=repo_env,
                cwd=root,
                capture_output=True,
                check=True,
                timeout=60,
            ).stdout

        restic("init")
        tags = f"finrecover,service:{service},run:{run_id}"
        restic("backup", "--tag", tags, "--", "database.dump", "manifest.json")
        snapshot = json.loads(restic("--json", "snapshots", "--tag", tags))[0]["id"]
        receipt = {
            "service": service,
            "run_id": run_id,
            "snapshot_id": snapshot,
            "archive_sha256": digest,
            "expected": source_identity.pop("expected"),
            "source": source_identity,
            "profile": "synthetic-two-tables-v1",
        }
        evidence = check_fixture_signature(root, receipt, "backup")
        config = parse_config(TEMPLATE)

        def checked(**changes):
            policy = dict(evidence, source=source_identity, profile="synthetic-two-tables-v1")
            policy.update(changes)
            return producer_archive(config, service, snapshot, root / "state", **policy)

        if damage == "none":
            authority = root / "backup"
            for changes in [
                {"revoked_keys": (authority / "producer.pub").read_bytes()},
                {"allowed_signers": evidence["allowed_signers"].replace(b"backup/", b"other/")},
                {"signature": b"private-test-canary"},
                {"source": {**source_identity, "database_name": "different"}},
                {"profile": "different"},
                {"receipt": evidence["receipt"].replace(b"sample", b"changed")},
            ]:
                with pytest.raises(OperationError) as failure, checked(**changes):
                    pytest.fail("untrusted receipt exposed archive")
                assert "private-test-canary" not in str(failure.value)
            # A genuine signature for a different run or digest must still fail.
            for key in ("run_id", "archive_sha256"):
                changed = {**receipt, key: "0" * len(receipt[key])}
                message = json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()
                signature = subprocess.run(
                    [
                        "ssh-keygen",
                        "-Y",
                        "sign",
                        "-f",
                        "producer",
                        "-n",
                        "finrecover-backup-receipt-v1",
                        "-",
                    ],
                    cwd=authority,
                    input=message,
                    capture_output=True,
                    timeout=10,
                    check=True,
                ).stdout
                with (
                    pytest.raises(OperationError, match="verified archive"),
                    checked(receipt=message, signature=signature),
                ):
                    pytest.fail("mismatched signed archive exposed")
            assert not list((root / "state").iterdir())
        dump.unlink()
        # Even a retrievable snapshot and a working destination do not authorize CLI writes.
        cli = subprocess.run(
            [
                str(Path(sys.executable).with_name("finrecover")),
                "restore",
                service,
                "--snapshot",
                snapshot,
                "--json",
            ],
            env={**target, **repo_env, "RECOVERY_DATABASE_URL": "private-test-canary"},
            capture_output=True,
            timeout=10,
        )
        assert cli.returncode == 2 and json.loads(cli.stdout)["ok"] is False and not cli.stderr
        assert b"private-test-canary" not in cli.stdout
        assert repo_env["RESTIC_PASSWORD"].encode() not in cli.stdout

        sql(target, "CREATE ROLE loader LOGIN")
        sql(target, "CREATE DATABASE trial TEMPLATE template0 ALLOW_CONNECTIONS false")
        sql(
            target,
            "REVOKE ALL ON DATABASE trial FROM PUBLIC; GRANT CONNECT ON DATABASE trial TO loader",
        )
        lease_watcher = stack.enter_context(held_lease(target))
        sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS true")
        admin = {**target, "PGDATABASE": "trial"}
        sql(admin, "GRANT CREATE ON SCHEMA public TO loader")
        loader = {**admin, "PGUSER": "loader", "PGAPPNAME": "restore_trial"}
        target_identity = (
            "SELECT json_build_array(system_identifier::text, "
            "oid::text, datname) FROM pg_catalog.pg_control_system(), "
            "pg_catalog.pg_database WHERE datname=current_database()"
        )
        enrollment = {
            "service": service,
            "run": run_id,
            "snapshot": snapshot,
            "digest": digest,
            "target": json.loads(sql(admin, target_identity)),
            "reader": "verifier",
            "writer": "loader",
        }
        assert enrollment["target"][0] != source_identity["system_id"]
        assert json.loads(sql(loader, target_identity)) == enrollment["target"]
        check_fixture_signature(root, enrollment, "enrollment")
        args = [
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "--no-password",
            "--dbname=trial",
        ]
        with checked() as (archive, _):
            interrupted_trials(admin, loader, args, archive)
        operation_start = time.monotonic()
        with checked() as (archive, expectations):
            assert not archive.writable() and os.fstat(archive.fileno()).st_nlink == 0
            with pytest.raises(OSError):
                os.write(archive.fileno(), b"x")
            assert hashlib.file_digest(archive, "sha256").hexdigest() == receipt["archive_sha256"]
            archive.seek(0)
            assert os.lseek(archive.fileno(), 0, os.SEEK_CUR) == 0
            # The fixture is authorized by construction only inside this disposable experiment.
            if damage == "none":
                restore_seconds = restore_with_competitor(target, admin, loader, args, archive)
            else:
                start = time.monotonic()
                subprocess.run(
                    args,
                    stdin=archive,
                    env=loader,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=True,
                )
                restore_seconds = time.monotonic() - start
        assert archive.closed
        assert sql(admin, "SELECT to_regclass('public.after_export') IS NULL") == "t"
        assert sql(source, "SELECT to_regclass('public.after_export') IS NOT NULL") == "t"
        query = "SELECT id FROM public.sample ORDER BY id"
        assert sql(source, query) == sql(admin, query) == "7"
        assert (
            sql(
                admin,
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid='public.sample'::regclass AND contype='p'",
            )
            == "PRIMARY KEY (id)"
        )
        print(
            f"Fixture pg_restore including any lock wait {restore_seconds:.4f}s, "
            "elapsed through initial reads "
            f"{time.monotonic() - operation_start:.4f}s; archive {manifest['archive_bytes']} bytes"
        )

        if damage == "same_count":
            sql(loader, "UPDATE public.sample SET id=8 WHERE id=7")
        if damage == "schema":
            sql(loader, "ALTER TABLE public.sample ADD COLUMN extra integer")
        sql(
            target,
            "CREATE ROLE verifier LOGIN CONNECTION LIMIT 1; ALTER ROLE loader NOLOGIN; "
            "GRANT CONNECT ON DATABASE trial TO verifier",
        )
        sql(admin, "GRANT SELECT ON public.a_first, public.sample TO verifier")
        sql(loader, "SELECT 1", error="not permitted to log in")
        assert sql(target, "SELECT count(*) FROM pg_stat_activity WHERE datname='trial'") == "0"
        reader = {**admin, "PGUSER": "verifier"}
        sql(reader, "INSERT INTO public.sample VALUES(9)", error="permission denied")
        started = time.monotonic()
        actual = observe_with_admission_closed(
            target,
            admin,
            reader,
            f"""SET LOCAL search_path=pg_catalog;
            SELECT json_build_object('target', ({target_identity}),
                'role', current_user, 'read_only', current_setting('transaction_read_only'),
                'observed', ({EVIDENCE}))""",
        )
        assert actual["read_only"] == "on"
        assert actual["target"] == enrollment["target"] and actual["role"] == enrollment["reader"]
        assert (
            enrollment["run"] == receipt["run_id"]
            and enrollment["snapshot"] == receipt["snapshot_id"]
        )
        differences = {key for key in expectations if actual["observed"][key] != expectations[key]}
        assert (
            differences == {"none": set(), "same_count": {"sample"}, "schema": {"columns"}}[damage]
        )
        assert lease_watcher.is_alive()
        print(f"Verification {damage}: {time.monotonic() - started:.4f}s")
        assert sql(source, query) == "7"


def watch_lease(target, receiver, ready, lifetime):
    # A separate test bootstrap process owns the maintenance connection.
    ready.set()
    # EOF, unexpected input, or timeout all require quarantine.
    receiver.poll(lifetime)
    receiver.close()
    sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS false")
    sql(target, "SELECT pg_terminate_backend(pid,5000) FROM pg_stat_activity WHERE datname='trial'")


@contextmanager
def held_lease(target):
    ctx = multiprocessing.get_context("spawn")
    receiver, controller = ctx.Pipe(duplex=False)
    ready = ctx.Event()
    watcher = ctx.Process(target=watch_lease, args=(target, receiver, ready, 120))
    with receiver, controller:
        watcher.start()
        try:
            assert ready.wait(8)
            yield watcher
        finally:
            controller.close()
            watcher.join(8)
            if watcher.is_alive():
                watcher.kill()
                watcher.join(5)
            assert watcher.exitcode == 0
            assert sql(target, "SELECT datallowconn FROM pg_database WHERE datname='trial'") == "f"


@pytest.mark.parametrize("loss", ["death", "expiry", "commit_race", "manual"])
def test_quarantine_live_writer(loss):
    assert os.geteuid() != 0 and __debug__
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="frlease-") as tmp, ExitStack() as stack:
        _, _, target = disposable_clusters(Path(tmp), stack)
        sql(target, "CREATE DATABASE trial TEMPLATE template0 ALLOW_CONNECTIONS false")
        sql(
            target,
            "CREATE ROLE loader LOGIN; REVOKE ALL ON DATABASE trial FROM PUBLIC; "
            "GRANT CONNECT ON DATABASE trial TO loader",
        )
        sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS true")
        admin = {**target, "PGDATABASE": "trial"}
        loader = {**admin, "PGUSER": "loader"}
        sql(admin, "CREATE TABLE public.a_first(id integer); GRANT ALL ON public.a_first TO loader")
        if loss == "manual":
            advisory_lease_loss(admin, loader)
            fence_trial_database(target, loader)
            return
        with client(
            ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
            {**loader, "PGAPPNAME": "stale_fixture"},
            subprocess.PIPE,
        ) as writer:
            writer.stdin.write(b"BEGIN; INSERT INTO public.a_first VALUES(34);\n")
            writer.stdin.flush()
            wait_for_session(
                target, "application_name='stale_fixture' AND state='idle in transaction'"
            )
            ctx = multiprocessing.get_context("spawn")
            rx, tx = ctx.Pipe(duplex=False)
            with (
                rx,
                tx,
                subprocess.Popen(
                    [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                    env={"PATH": os.defpath},
                    pass_fds=(tx.fileno(),),
                ) as controller,
            ):
                try:
                    tx.close()
                    ready = ctx.Event()
                    watcher = ctx.Process(
                        target=watch_lease, args=(target, rx, ready, 1 if loss == "expiry" else 20)
                    )
                    watcher.start()
                    try:
                        assert ready.wait(8)
                        if loss in {"death", "commit_race"}:
                            controller.kill()
                            if loss == "commit_race":
                                writer.stdin.write(b"COMMIT;\n")
                                writer.stdin.flush()
                            controller.wait(timeout=3)
                        watcher.join(8)
                        assert watcher.exitcode == 0
                        if loss == "expiry":
                            assert controller.poll() is None
                    finally:
                        if watcher.is_alive():
                            watcher.kill()
                        watcher.join(5)
                finally:
                    controller.kill()
            writer.communicate(b"SELECT 1;\n" if loss == "commit_race" else b"COMMIT;\n", timeout=5)
            assert writer.returncode != 0
        sql(loader, "SELECT 1", error="not currently accepting connections")
        assert sql(target, "SELECT count(*) FROM pg_stat_activity WHERE datname='trial'") == "0"

        if loss == "commit_race":
            # Crash only the disposable server after fencing has completed.
            before = sql(target, "SELECT pg_postmaster_start_time()")
            database = "SELECT oid, datallowconn FROM pg_database WHERE datname='trial'"
            closed_db = sql(target, database)
            assert closed_db.endswith("|f")
            data = Path(tmp) / "target"
            run(["pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"], target)
            run(["pg_ctl", "-D", data, "-l", data / "log", "-w", "start"], target)
            assert sql(target, "SELECT pg_postmaster_start_time()") != before
            assert sql(target, database) == closed_db
            sql(loader, "SELECT 1", error="not currently accepting connections")
