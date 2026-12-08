"""Host-side deadline for one disposable Compose authority, independent of test progress."""

import json
import multiprocessing
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

INTERRUPTIONS = ("before_timeout", "before_cancel", "during_timeout", "during_cancel")

LIVE_FAILURES = (*INTERRUPTIONS, "worker_lost")


def run(*args, timeout=30):
    return subprocess.check_output(args, timeout=timeout, text=True).strip()


def primary(container, cutoff, control):
    try:
        control.send_bytes(b"armed")
        if control.poll(max(0, cutoff - time.monotonic())) and control.recv_bytes() == b"finished":
            return
    except (EOFError, OSError):
        pass  # Loss of the harness also requires termination.
    run("docker", "kill", "--signal", "KILL", container, timeout=5)
    sys.exit(75)


def fence(container, cutoff, armed, expected_exit="0"):
    # Never wait on the controller or a fault marker to initiate termination.
    try:
        armed.set()
        status = run("docker", "wait", container, timeout=max(0, cutoff - time.monotonic()))
    except (OSError, subprocess.SubprocessError) as error:
        run("docker", "kill", "--signal", "KILL", container, timeout=5)
        status = run("docker", "wait", container, timeout=5)
        if not isinstance(error, subprocess.TimeoutExpired):
            raise RuntimeError("Lost host supervision during the drill.") from error
        if status != "137" or time.monotonic() >= cutoff + 10:
            raise RuntimeError("Could not confirm termination within the trial margin.") from None
        return "fallback"
    if status not in (expected_exit, "137") or time.monotonic() >= cutoff:
        raise RuntimeError("Unexpected authority outcome.")
    return "finished" if status == expected_exit else "primary"


def stop_guard(guard, cutoff):
    os.kill(guard.pid, signal.SIGSTOP)
    while time.monotonic() < cutoff:
        state = os.waitid(os.P_PID, guard.pid, os.WSTOPPED | os.WNOHANG)
        if state and state.si_code == os.CLD_STOPPED and state.si_status == signal.SIGSTOP:
            return
        time.sleep(0.05)
    raise RuntimeError("Guard suspension was not confirmed.")


def interrupt_guard(guard, case, cutoff):
    if case == "guard_dead":
        guard.kill()
        guard.join(2)
        if guard.exitcode != -signal.SIGKILL:
            raise RuntimeError("Guard death was not confirmed.")
    elif case == "lost_ack":
        stop_guard(guard, cutoff)
    if time.monotonic() >= cutoff:
        raise RuntimeError("Guard fault was too late.")


def suspend(authority, root, cutoff):
    run(
        "docker",
        "exec",
        authority,
        "sh",
        "-ec",
        'until test -f "$1/interrupt"; do sleep 0.1; done',
        "sh",
        root,
        timeout=18,
    )
    run("docker", "kill", "--signal", "STOP", authority, timeout=3)
    run(
        "docker",
        "exec",
        authority,
        "grep",
        "-q",
        "^State:[[:space:]]*T",
        "/proc/1/status",
        timeout=3,
    )
    if time.monotonic() >= cutoff:
        raise RuntimeError("Supervisor suspension was too late.")


def check_private_route(compose, authority, worker, root):
    admin = ["docker", "exec", authority]
    run(
        *admin,
        "sh",
        "-ec",
        "until test -f /bridge/private/published; do sleep 0.1; done",
        timeout=10,
    )
    epoch = run(*admin, "cat", root + "/epoch")
    if not re.fullmatch("[0-9a-f]{32}", epoch):
        raise RuntimeError("Invalid private allocation.")
    uid = run("docker", "exec", worker, "id", "-u")
    result = subprocess.run(
        [
            *compose,
            "--rm",
            "--entrypoint",
            "sh",
            "drill-worker",
            "-ec",
            'test "$(id -u)" = "$1"; test ! -e /run/finrecover-worker/private; '
            'exec psql -Xw -d "$2" -c "SELECT 1"',
            "sh",
            uid,
            f"host={root} dbname=drill_{epoch} user=loader_{epoch} "
            "requirepeer=postgres connect_timeout=2",
        ],
        capture_output=True,
        timeout=8,
    )
    if (
        result.returncode != 2
        or b"No such file or directory" not in result.stderr
        or (root + "/.s.PGSQL.5432").encode() not in result.stderr
    ):
        raise RuntimeError("Missing explicit denial of the same-UID outsider.")
    run(*admin, "test", "-S", root + "/.s.PGSQL.5432")
    run(*admin, "touch", root + "/denied")
    print("PASS private route denied the same UID before first admission", flush=True)


def supervise(authority, root, case, compose, worker):
    # The outer observer never waits for the primary or the fault injector.
    ctx = multiprocessing.get_context("spawn")
    control, child = ctx.Pipe()
    cutoff = time.monotonic() + 25
    guard = ctx.Process(target=primary, args=(authority, cutoff, child))
    guard.start()
    child.close()
    controlled = case in ("complete", "private", *LIVE_FAILURES)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            armed = Event()
            expected_exit = "1" if case in LIVE_FAILURES else "0"
            observer = pool.submit(fence, authority, cutoff + 10, armed, expected_exit)
            if not control.poll(3) or control.recv_bytes() != b"armed":
                raise RuntimeError("Primary guard unavailable.")
            if not armed.wait(3) or not guard.is_alive() or observer.done():
                raise RuntimeError("External deadline unavailable.")
            run("docker", "exec", authority, "touch", root + "/armed", timeout=3)
            if case == "private":
                check_private_route(compose, authority, worker, root)
            elif not controlled:
                suspend(authority, root, cutoff)
                interrupt_guard(guard, case, cutoff)
            outcome = observer.result(timeout=46)
            if case in ("guard_dead", "lost_ack"):
                if outcome != "fallback":
                    raise RuntimeError("Fallback termination was not confirmed.")
                return
            if controlled:
                if outcome != "finished" or time.monotonic() >= cutoff:
                    raise RuntimeError("Missing or late completion.")
                control.send_bytes(b"finished")
            guard.join(5)
            expected = ("finished", 0) if controlled else ("primary", 75)
            if (outcome, guard.exitcode) != expected:
                raise RuntimeError("Independent deadline outcome mismatch.")
    finally:
        control.close()
        if guard.is_alive():
            guard.kill()
        guard.join(3)
        guard.close()


def compose_run(project):
    return [
        "docker",
        "compose",
        "-p",
        project,
        "-f",
        "tests/integration/compose.yaml",
        "run",
        "-T",
        "--no-deps",
    ]


def trial(project, case):
    compose = compose_run(project)
    loader, owner = (
        ("private-worker", "private-drill") if case == "private" else ("drill-worker", "drill")
    )
    worker = run(*compose, "-d", loader, "worker", case)
    authority = run(*compose, "-d", owner, "authority", case)
    root = "/bridge/" + case
    try:
        run(
            "docker",
            "exec",
            authority,
            "sh",
            "-ec",
            'until test -d "$1" && test -S "/run/finrecover-worker/$2"; do sleep 0.1; done',
            "sh",
            root,
            case,
            timeout=10,
        )
        supervise(authority, root, case, compose, worker)
        status = run("docker", "wait", worker, timeout=10)
        expected = {"restore": "72", "guard_dead": "72", "lost_ack": "73", "worker_lost": "81"}
        if case in INTERRUPTIONS:
            expected[case] = "80"
        if status != expected.get(case, "0"):
            raise RuntimeError("Unexpected worker outcome.")
        print(run(*compose, "--rm", owner, "history", case), flush=True)
        if case not in ("complete", "private"):
            report = json.loads(run(*compose, "--rm", "drill", "restart", case))
            restore_id = report.pop("restore_id")
            if not re.fullmatch("[a-f0-9]{32}", restore_id) or report != {
                "status": "indeterminate",
                "database_restore_ns": None,
                "restore_total_ns": None,
            }:
                raise RuntimeError("Interrupted attempt claimed a confirmed outcome or timing.")
            if case in LIVE_FAILURES:
                lines = run("docker", "logs", "--tail", "2", authority).splitlines()
                expected_status = "failed" if case.startswith("before_") else "indeterminate"
                reason = "cancelled" if case.endswith("_cancel") else "timeout"
                marker = f"INTERRUPT {case}"
                if case == "worker_lost":
                    marker = "PASS committed row visible after load"
                    reason = "worker_unconfirmed"
                if (
                    len(lines) != 2
                    or lines[0] != marker
                    or json.loads(lines[1])
                    != {
                        "restore_id": restore_id,
                        "status": expected_status,
                        "failure_code": reason,
                        "database_restore_ns": None,
                        "restore_total_ns": None,
                    }
                ):
                    raise RuntimeError("Live interruption classification mismatch.")
                print(f"PASS {case} live {expected_status}, restart indeterminate", flush=True)
            else:
                print(f"PASS {case} indeterminate without confirmed timings", flush=True)
        print(f"PASS enrolled drill {case}", flush=True)
    finally:
        # Only report code locations from the disposable fixture.
        for container in (authority, worker):
            logs = subprocess.check_output(
                ["docker", "logs", "--tail", "30", container],
                stderr=subprocess.STDOUT,
                text=True,
                timeout=5,
            )
            for line in logs.splitlines():
                if line.strip().startswith('File "/app/') or line.startswith("PASS "):
                    print(line)
    run("docker", "rm", authority, worker)


if __name__ == "__main__":
    for case in (
        "complete",
        "restore",
        "verify",
        "guard_dead",
        "lost_ack",
        "private",
        *LIVE_FAILURES,
    ):
        trial(sys.argv[1], case)
