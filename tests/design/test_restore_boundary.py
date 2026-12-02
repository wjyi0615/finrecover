"""Real tools, private synthetic inputs only. Product restore is still gated."""

import hashlib
import json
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
from probe_recovery import disposable_clusters, sql
from producer_receipt import check_producer_signature, dump_source_snapshot

from finrecover.artifact import verified_archive
from finrecover.config import TEMPLATE, parse_config

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_RESTORE_PROBE") != "1",
        reason="requires non-root private PostgreSQL server tools and Restic",
    ),
]


def wait_for_session(admin, condition):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if sql(admin, f"SELECT EXISTS(SELECT FROM pg_stat_activity WHERE {condition})") == "t":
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


def test_verified_fixture_and_authorization_boundary(monkeypatch):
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
            "source": source_identity,
            "profile": "synthetic-two-tables-v1",
        }
        check_producer_signature(root, receipt)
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
        sql(target, "ALTER DATABASE trial ALLOW_CONNECTIONS true")
        admin = {**target, "PGDATABASE": "trial"}
        sql(admin, "GRANT CREATE ON SCHEMA public TO loader")
        loader = {**admin, "PGUSER": "loader", "PGAPPNAME": "restore_trial"}
        args = [
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "--no-password",
            "--dbname=trial",
        ]
        config = parse_config(TEMPLATE)
        with verified_archive(config, service, snapshot, root / "state") as archive:
            interrupted_trials(admin, loader, args, archive)
        operation_start = time.monotonic()
        with verified_archive(config, service, snapshot, root / "state") as archive:
            assert hashlib.file_digest(archive, "sha256").hexdigest() == receipt["archive_sha256"]
            archive.seek(0)
            assert os.lseek(archive.fileno(), 0, os.SEEK_CUR) == 0
            # The fixture is authorized by construction only inside this disposable experiment.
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
            f"Fixture DB restore {restore_seconds:.4f}s; elapsed through independent reads "
            f"{time.monotonic() - operation_start:.4f}s; archive {manifest['archive_bytes']} bytes"
        )

        advisory_lease_loss(admin, loader)
        fence_trial_database(target, loader)
        assert sql(source, "SELECT count(*) FROM a_first") == "0"
