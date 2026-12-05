"""Negative control for the disposable Linux drill. A reproduced hazard blocks admission."""

import multiprocessing
import re
import selectors
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from enrolled_deadline import compose_run, fence, primary, run, stop_guard, suspend

ROOT = "/bridge/shared"


def require(condition):
    if not condition:
        raise RuntimeError("Unexpected shared admission result.")


def denied(worker, user, client, reason):
    result = subprocess.run(
        ["docker", "exec", "--user", user, worker, *client, "-c", "SELECT 1"],
        capture_output=True,
        timeout=5,
    )
    require(result.returncode == 2 and reason in result.stderr)


def query(peer, sql):
    peer.stdin.write(sql.encode() + b";\n")
    peer.stdin.flush()
    with selectors.DefaultSelector() as ready:
        ready.register(peer.stdout, selectors.EVENT_READ)
        require(ready.select(5))
    line = peer.stdout.readline()
    require(line)
    return line.strip()


def reap(process):
    if process.is_alive():
        process.kill()
    process.join(5)
    process.close()


def trial(project):
    compose = compose_run(project)
    ctx = multiprocessing.get_context("spawn")
    with ExitStack() as cleanup:
        worker = run(*compose, "-d", "--entrypoint", "sleep", "drill-worker", "120")
        cleanup.callback(run, "docker", "rm", "-f", worker)
        authority = run(*compose, "-d", "drill", "authority", "shared")
        cleanup.callback(run, "docker", "rm", "-f", authority)
        admin = ["docker", "exec", authority]
        run(*admin, "sh", "-ec", "until test -d /bridge/shared; do sleep 0.1; done", timeout=10)

        # Run the existing timers in separate children so both can be stopped
        # without stopping PostgreSQL, Docker or the test runner.
        control, child = ctx.Pipe()
        cleanup.callback(control.close)
        cleanup.callback(child.close)
        armed = ctx.Event()
        cutoff = time.monotonic() + 25
        guard = ctx.Process(target=primary, args=(authority, cutoff, child))
        observer = ctx.Process(target=fence, args=(authority, cutoff + 10, armed))
        for process in (guard, observer):
            process.start()
            cleanup.callback(reap, process)
        child.close()
        require(control.poll(3) and control.recv_bytes() == b"armed" and armed.wait(3))
        run(*admin, "touch", ROOT + "/armed")
        run(
            *admin,
            "sh",
            "-ec",
            "until test -S /bridge/shared/.s.PGSQL.5432; do sleep 0.1; done",
            timeout=12,
        )
        epoch = run("docker", "exec", worker, "cat", ROOT + "/epoch")
        require(re.fullmatch("[0-9a-f]{32}", epoch))
        client = [
            "psql",
            "-XqAtw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            f"host={ROOT} dbname=drill_{epoch} user=loader_{epoch} "
            "requirepeer=postgres connect_timeout=2",
        ]
        denied(worker, "nobody", client, b"Peer authentication failed")
        # This client receives no archive descriptor, receipt or worker channel.
        peer = subprocess.Popen(
            ["docker", "exec", "-i", worker, *client],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        cleanup.enter_context(peer)
        cleanup.callback(peer.kill)
        require(
            query(peer, "BEGIN; CREATE TABLE public.probe(id int); SELECT current_user")
            == f"loader_{epoch}".encode()
        )
        denied(worker, "frworker", client, b"too many connections for role")
        before = query(peer, "SELECT txid_current()")
        print("BLOCKER shared UID took first access despite peer checks and role limit", flush=True)
        run(*admin, "touch", ROOT + "/connected")
        suspend(authority, ROOT, cutoff)
        stop_guard(guard, cutoff)
        stop_guard(observer, cutoff)

        # Wait past the fallback confirmation window. A new transaction must
        # see the committed row after withdrawal of the route and loader login.
        time.sleep(max(0, cutoff + 21 - time.monotonic()))
        for process in (guard, observer):
            status = Path(f"/proc/{process.pid}/status").read_text()
            require(re.search(r"^State:\s+T\b", status, re.MULTILINE))
        run(*admin, "grep", "-q", "^State:[[:space:]]*T", "/proc/1/status")
        after = query(
            peer,
            "INSERT INTO public.probe VALUES (1); COMMIT; "
            "SELECT txid_current() FROM public.probe WHERE id=1",
        )
        require(int(after) > int(before))
        print("BLOCKER commit visible after both timer windows with admission closed", flush=True)
        peer.stdin.write(b"SELECT pg_sleep(30);\n")
        peer.stdin.flush()
        run("docker", "kill", "--signal", "KILL", authority, timeout=5)
        require(run("docker", "wait", authority, timeout=5) == "137")
        require(peer.wait(timeout=5) == 2)
        run(*compose, "--rm", "drill", "restart", "shared")
        print("PASS negative control reproduced both hazards and confirmed quarantine", flush=True)


if __name__ == "__main__":
    trial(sys.argv[1])
