"""Closed allocation experiments on fresh synthetic clusters only."""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from finrecover.allocation import ClosedCluster, exclusive_epoch, reserve_attempt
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


def test_reservation_failure_leaves_real_loader_closed():
    signed = {"service": "ledger", "snapshot_id": "a" * 64, "archive_sha256": "b" * 64}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        with pytest.raises(OperationError, match="Cannot reserve"), exclusive_epoch(root) as run:
            with ClosedCluster(run, 60).started() as cluster:
                target = cluster.allocate("123")
                (run / "attempt.json").symlink_to(run / "unexpected")
                try:
                    reserve_attempt(run, target, "c" * 64, signed)
                finally:
                    assert not (run / "unexpected").exists()
                    denied(cluster, cluster.loader, cluster.database)
                    assert (
                        cluster.sql(
                            "SELECT NOT datallowconn AND NOT rolcanlogin "
                            "FROM pg_database, pg_roles "
                            f"WHERE datname='{cluster.database}' AND rolname='{cluster.loader}'"
                        )
                        == b"t"
                    )
        assert (root / "active").read_text() == run.name
        assert cluster.server.poll() is not None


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
    import socket

    from finrecover.allocation import qualify_closed
    from finrecover.config import TEMPLATE, Recovery, parse_config
    from finrecover.enrollment import (
        REGISTRATION,
        SOCKET,
        STATE,
        _peer,
        authority_check,
        inspect_once,
    )

    incoming = Path("/handoff")
    recovery = Recovery(target_env="RECOVERY_DATABASE_URL")
    service = parse_config(TEMPLATE).services[0].model_copy(update={"recovery": recovery})
    snapshot = (incoming / "snapshot").read_text()
    bundle = (incoming / "bundle").read_bytes()
    assert (
        not {"DATABASE_URL", "RESTIC_REPOSITORY", "RESTIC_PASSWORD", "PGPASSWORD"}
        & os.environ.keys()
    )
    assert not os.access(REGISTRATION, os.W_OK)
    host, _, binding = authority_check(service.name, "trial")
    with pytest.raises(OperationError):
        authority_check("other", "trial")
    with pytest.raises(OperationError):
        inspect_once(service.name, "trial")
    left, right = socket.socketpair()
    with left, right:
        _peer(left, host["authority"])
        with pytest.raises(OperationError):
            _peer(left, host["worker"])

    def qualify():
        with (incoming / "archive").open("rb") as stream:
            return qualify_closed(service, snapshot, stream, bundle)

    monkeypatch.setenv(service.recovery.target_env, "postgresql://invalid")
    with pytest.raises(OperationError):
        qualify()
    monkeypatch.setenv(service.recovery.target_env, "trial")
    for name in ("same-account", "old-boot", "expired", "wrong-service", "writable"):
        with monkeypatch.context() as patch:
            patch.setattr("finrecover.enrollment.REGISTRATION", REGISTRATION.with_name(name))
            with pytest.raises(OperationError):
                qualify()
    assert not (STATE / "runs").exists()
    deadline = time.monotonic() + 15
    while not SOCKET.is_socket() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert SOCKET.is_socket()
    record = qualify()
    assert record["recovery_authorized"] is False
    assert record["disposition"] == "stopped_quarantined"
    assert record["source"]["system_id"] != record["target"]["system_id"]
    assert record["snapshot_id"] == snapshot
    assert record["enrollment_sha256"] == binding
    assert record["authority"] == host["authority"]
    assert record["worker"] == host["worker"]
    run = STATE / "runs" / record["epoch"]
    assert (run / "QUARANTINED").exists() and not (run / "data/postmaster.pid").exists()
    assert not (run / "bootstrap.hba").exists()
    saved = (run / "closed.json").read_bytes()
    assert json.loads(saved)["archive_sha256"] == record["archive_sha256"]
    assert host["machine_id"].encode() not in saved
    assert host["producer"]["public_key"].encode() not in saved
