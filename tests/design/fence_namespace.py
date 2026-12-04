"""Synthetic Linux PID namespace experiment. No product admission path."""

import os
import re
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

from finrecover.allocation import ClosedCluster, exclusive_epoch
from finrecover.backup import tool_environment
from finrecover.process import OperationError


def until(predicate, deadline):
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError("Disposable trial did not reach the required state.")


def controller(root):
    with exclusive_epoch(root) as run, ClosedCluster(run, 60).started() as cluster:
        cluster.allocate("123")
        # Interrupt the bootstrap inspection window before the database recloses.
        # Only the synthetic bootstrap peer can connect. No loader gets LOGIN.
        cluster.sql(f"ALTER DATABASE {cluster.database} ALLOW_CONNECTIONS true")
        (root / "ready").touch(mode=0o600, exist_ok=False)
        state = (
            "state='idle in transaction'"
            if root.name in ("stalled", "external")
            else "state='active' AND wait_event='PgSleep'"
        )
        query = f"""SELECT count(*) FROM pg_stat_activity
                    WHERE datname='{cluster.database}' AND application_name='trial_witness'
                    AND {state} AND backend_xid IS NOT NULL"""
        until(lambda: cluster.sql(query) == b"1", cluster.deadline)
        print("transaction active", flush=True)
        time.sleep(60)
        raise TimeoutError("Controller outlived the trial.")


def supervise(root, fault):
    # Only the disposable namespace init may intentionally exit with live children.
    if os.getpid() != 1 or os.getuid() == 0:
        raise RuntimeError("Requires a non-root private namespace init.")
    deadline = time.monotonic() + 30
    child = subprocess.Popen(
        [sys.executable, __file__, "controller", fault],
        env=tool_environment(root.parent),
        stdout=subprocess.PIPE,
    )
    with selectors.DefaultSelector() as ready:
        ready.register(child.stdout, selectors.EVENT_READ)
        if not ready.select(max(0, deadline - time.monotonic())):
            raise TimeoutError("No active witness before expiry.")
        if child.stdout.readline() != b"transaction active\n":
            raise RuntimeError("Controller failed before the fault.")
    if child.poll() is not None or time.monotonic() >= deadline:
        raise RuntimeError("Fault preconditions lost.")
    if fault == "supervisor":
        os._exit(72)
    if fault in ("stalled", "external"):
        (root / "deadline").write_text(str(deadline))
        (root / "armed").touch(exist_ok=False)
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            os._exit(71)
        raise RuntimeError("Controller exited before expiry.")
    if fault == "controller":
        child.kill()
        if child.wait(timeout=5) == -signal.SIGKILL:
            os._exit(70)
    else:
        # The controller cannot cooperate with expiry or clean up its children.
        child.send_signal(signal.SIGSTOP)

        def stopped():
            pid, status = os.waitpid(child.pid, os.WUNTRACED | os.WNOHANG)
            return pid == child.pid and os.WIFSTOPPED(status)

        until(stopped, deadline)
        try:
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline and child.poll() is None:
                os._exit(71)
    raise RuntimeError("Unexpected controller outcome.")


def interrupted_run(root):
    epoch = (root / "active").read_text()
    if not re.fullmatch("[a-f0-9]{32}", epoch) or not (root / epoch / "QUARANTINED").is_file():
        raise RuntimeError("Missing quarantine evidence.")
    return root / epoch


def client_env(run):
    return {
        **tool_environment(run),
        "PGHOST": str(run / "s"),
        "PGPORT": "5432",
        "PGCONNECT_TIMEOUT": "3",
        "PGAPPNAME": "trial_witness",
    }


def client(run, sql, database):
    return subprocess.run(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", database],
        input=sql,
        env=client_env(run),
        capture_output=True,
        timeout=50,
    )


def confirm_stopped(root):
    # Run inside the disposable namespace from a separate process.
    status = Path("/proc/1/status").read_text()
    if not re.search(r"^State:\s+T\s", status, re.MULTILINE):
        raise RuntimeError("Supervisor was not stopped.")
    if time.monotonic() >= float((root / "deadline").read_text()):
        raise RuntimeError("Suspension was too late.")
    (root / "stopped").touch(exist_ok=False)


def suspended_witness(root):
    until((root / "ready").exists, time.monotonic() + 35)
    run = interrupted_run(root)
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", "drill_" + run.name],
        env=client_env(run),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as session:
        try:

            def insert(value):
                session.stdin.write(
                    f"INSERT INTO public.pending VALUES ({value}) RETURNING id;\n".encode()
                )
                session.stdin.flush()
                with selectors.DefaultSelector() as ready:
                    ready.register(session.stdout, selectors.EVENT_READ)
                    if not ready.select(5) or session.stdout.readline() != f"{value}\n".encode():
                        raise RuntimeError("Expected a live transaction.")

            session.stdin.write(b"BEGIN;\nCREATE TABLE public.pending(id int);\n")
            insert(1)
            until((root / "stopped").exists, time.monotonic() + 35)
            deadline = float((root / "deadline").read_text())
            if root.name == "stalled":
                until(lambda: time.monotonic() > deadline, deadline + 5)
                insert(2)
            session.stdin.write(b"SELECT pg_sleep(90);\n")
            session.stdin.flush()
            (root / "observed").touch(exist_ok=False)
            if session.wait(timeout=40) != 2:
                raise RuntimeError("Expected connection loss.")
            if root.name == "external" and time.monotonic() >= deadline:
                raise RuntimeError("External termination missed the deadline.")
        finally:
            if session.poll() is None:
                session.kill()


def witness(root):
    # This process lives outside the namespace being terminated. A timeout,
    # failed connection or ordinary SQL error must never count as eviction.
    until((root / "ready").exists, time.monotonic() + 35)
    run = interrupted_run(root)
    result = client(
        run,
        b"BEGIN;\nCREATE TABLE public.pending(id int);\n"
        b"INSERT INTO public.pending VALUES (1) RETURNING id;\nSELECT pg_sleep(90);\n",
        "drill_" + run.name,
    )
    if result.returncode != 2 or result.stdout.strip() != b"1":
        raise RuntimeError("Expected connection loss during a live transaction.")


def restart(root):
    run = interrupted_run(root)
    try:
        with exclusive_epoch(root):
            raise RuntimeError("Interrupted allocation was reused.")
    except OperationError:
        if (root / "active").read_text() != run.name:
            raise

    def control(*args):
        subprocess.run(
            ["pg_ctl", "-D", str(run / "data"), "-w", "-t", "20", *args],
            env=tool_environment(run),
            cwd=run,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=True,
        )

    # No HBA override, deleted PID file, or repair step is allowed.
    control("start", "-l", str(run / "restart.log"))
    try:
        for database in ("postgres", "drill_" + run.name):
            result = client(run, b"SELECT 1;\n", database)
            if result.returncode == 0 or b"pg_hba.conf rejects connection" not in result.stderr:
                raise RuntimeError("Ordinary restart did not explicitly deny bootstrap.")
    finally:
        control("stop", "-m", "fast")


if __name__ == "__main__":
    action, fault = sys.argv[1:]
    if fault not in ("controller", "expiry", "supervisor", "stalled", "external"):
        raise ValueError("Unknown trial.")
    root = Path("/trial") / fault
    if action == "supervise":
        supervise(root, fault)
    elif action == "controller":
        controller(root)
    elif action == "witness":
        witness(root)
    elif action == "suspended-witness":
        suspended_witness(root)
    elif action == "confirm-stopped":
        confirm_stopped(root)
    elif action == "restart":
        restart(root)
    else:
        raise ValueError("Unknown action.")
