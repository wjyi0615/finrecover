"""Closed allocation experiments on fresh synthetic clusters only."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from finrecover.allocation import ClosedCluster, exclusive_epoch
from finrecover.process import OperationError

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_RESTORE_PROBE") != "1",
        reason="requires private disposable PostgreSQL tools",
    ),
]


@pytest.fixture
def epoch():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, exclusive_epoch(Path(tmp)) as allocation:
        yield allocation


def denied(cluster, user, database):
    result = subprocess.run(
        ["psql", "-XAtw", "-U", user, "-d", database, "-c", "SELECT 1"],
        env=cluster.env,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode != 0 and b"FATAL" in result.stderr


def test_abrupt_exit_blocks_new_epoch():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        for _ in range(2):
            with exclusive_epoch(root) as run:
                assert (root / "active").read_text() == run.name
        child = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os, sys\nfrom pathlib import Path\n"
                "from finrecover.allocation import exclusive_epoch\n"
                "with exclusive_epoch(Path(sys.argv[1])): os._exit(17)",
                tmp,
            ],
            timeout=10,
        )
        assert child.returncode == 17
        abandoned = (root / "active").read_text()
        assert (root / abandoned / "QUARANTINED").exists()
        with pytest.raises(OperationError), exclusive_epoch(root):
            pytest.fail("abandoned epoch silently cleared")


def test_closed_birth_collision_and_reuse(epoch):
    run = epoch
    with pytest.raises(OperationError), exclusive_epoch(run.parent):
        pytest.fail("competing authority admitted")
    with ClosedCluster(run, 60).started() as cluster:
        target = cluster.allocate("123")
        assert target["database_oid"] > 0
        assert cluster.sql("SHOW listen_addresses") == b""
        assert (
            cluster.sql(f"SELECT datallowconn FROM pg_database WHERE datname='{cluster.database}'")
            == b"f"
        )
        denied(cluster, cluster.loader, cluster.database)
        denied(cluster, cluster.loader, "postgres")
        with pytest.raises(OperationError):
            cluster.allocate("123")
    assert cluster.server.poll() is not None and (run / "QUARANTINED").exists()
    with pytest.raises(FileExistsError), ClosedCluster(run, 60).started():
        pytest.fail("adopted an existing run")


def test_source_collision_stops_before_provisioning(epoch):
    with ClosedCluster(epoch, 60).started() as cluster:
        system = cluster.sql("SELECT system_identifier FROM pg_control_system()").decode()
        with pytest.raises(OperationError):
            cluster.allocate(system)
        assert cluster.sql("SELECT count(*) FROM pg_database WHERE datname LIKE 'drill_%'") == b"0"


def test_populated_and_unknown_catalog(epoch):
    with ClosedCluster(epoch, 60).started() as cluster:
        cluster.sql(
            "CREATE TABLE public.existing(id integer); INSERT INTO public.existing VALUES(42)"
        )
        with pytest.raises(OperationError):
            cluster.allocate("123")
        assert cluster.sql("SELECT id FROM public.existing") == b"42"


def test_changed_route_and_expiry(epoch):
    with ClosedCluster(epoch, 60).started() as cluster:
        saved = cluster.socket.with_name("moved")
        cluster.socket.rename(saved)
        try:
            cluster.socket.symlink_to(saved)
            with pytest.raises(OperationError):
                cluster.live("123")
        finally:
            cluster.socket.unlink()
            saved.rename(cluster.socket)
        cluster.deadline = time.monotonic() - 1
        with pytest.raises(OperationError):
            cluster.live("123")
    assert cluster.server.poll() is not None


def test_existing_session_rejected_and_client_expiry_cannot_evict_it(epoch):
    with ClosedCluster(epoch, 60).started() as cluster:
        with subprocess.Popen(
            ["psql", "-XqAtw", "-d", "postgres"],
            env=cluster.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as client:
            try:
                import selectors

                def still_connected():
                    client.stdin.write(b"SELECT 1;\n")
                    client.stdin.flush()
                    with selectors.DefaultSelector() as ready:
                        ready.register(client.stdout, selectors.EVENT_READ)
                        assert ready.select(5)
                    assert client.stdout.readline() == b"1\n"

                still_connected()
                with pytest.raises(OperationError):
                    cluster.allocate("123")
                cluster.deadline = time.monotonic() - 1
                with pytest.raises(OperationError):
                    cluster.live("123")
                still_connected()
            finally:
                client.kill()


def test_restart_before_reclosure_denies_every_login(epoch):
    # Simulate interruption in the bootstrap-only inspection interval. The
    # durable default must deny even the owner when no controller survives.
    with (
        pytest.raises(OperationError, match="Closed allocation"),
        ClosedCluster(epoch, 60).started() as cluster,
    ):
        cluster.allocate("123")
        cluster.sql(f"ALTER DATABASE {cluster.database} ALLOW_CONNECTIONS true")
        denied(cluster, cluster.loader, cluster.database)
        cluster.server.kill()
        cluster.server.wait(timeout=5)
    ctl = ["pg_ctl", "-D", str(cluster.data), "-w", "-t", "20"]

    def control(*args):
        return subprocess.run(
            [*ctl, *args],
            env=cluster.env,
            cwd=cluster.run,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=True,
        )

    control("start", "-l", str(cluster.run / "restart.log"))
    try:
        denied(cluster, cluster.loader, cluster.database)
        denied(cluster, cluster.user, cluster.database)
        denied(cluster, cluster.user, "postgres")
    finally:
        control("stop", "-m", "fast")


@pytest.mark.skipif(
    os.environ.get("FINRECOVER_CLOSED_TRIAL") != "1", reason="offline Linux fixture"
)
def test_offline_linux_handoff(monkeypatch):
    import pwd

    from finrecover.allocation import qualify_closed
    from finrecover.config import TEMPLATE, parse_config

    incoming = Path("/handoff")
    service = parse_config(TEMPLATE).services[0]
    snapshot = (incoming / "snapshot").read_text()
    bundle = (incoming / "bundle").read_bytes()
    assert (
        not {"DATABASE_URL", "RESTIC_REPOSITORY", "RESTIC_PASSWORD", "PGPASSWORD"}
        & os.environ.keys()
    )
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        enrollment = root / "enrollment"
        enrollment.mkdir(mode=0o700)
        policy = enrollment / "policy.json"
        policy.touch(mode=0o600)
        policy.write_bytes((incoming / "public-policy").read_bytes())
        host = dict(
            environment="trial",
            service=service.name,
            authority_uid=os.getuid(),
            loader_uid=pwd.getpwnam("nobody").pw_uid,
            boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            expires_at=int(time.time()) + 120,
        )
        path = enrollment / "host.json"
        path.touch(mode=0o600)

        def qualify():
            with (incoming / "archive").open("rb") as stream:
                return qualify_closed(service, snapshot, stream, bundle, enrollment, root / "runs")

        monkeypatch.setenv(service.recovery.target_env, "trial")
        for change in (
            {"loader_uid": os.getuid()},
            {"boot_id": "old"},
            {"expires_at": 0},
            {"service": "other"},
        ):
            path.write_text(json.dumps({**host, **change}))
            with pytest.raises(OperationError):
                qualify()
        path.write_text(json.dumps(host))
        monkeypatch.setenv(service.recovery.target_env, "postgresql://invalid")
        with pytest.raises(OperationError):
            qualify()
        assert not (root / "runs").exists()
        monkeypatch.setenv(service.recovery.target_env, "trial")
        record = qualify()
        assert record["recovery_authorized"] is False
        assert record["disposition"] == "stopped_quarantined"
        assert record["source"]["system_id"] != record["target"]["system_id"]
        assert record["snapshot_id"] == snapshot
        run = root / "runs" / record["epoch"]
        assert (run / "QUARANTINED").exists() and not (run / "data/postmaster.pid").exists()
        assert not (run / "bootstrap.hba").exists()
        assert (
            json.loads((run / "closed.json").read_bytes())["archive_sha256"]
            == record["archive_sha256"]
        )
