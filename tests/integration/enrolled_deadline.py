"""Host-side deadline for one disposable Compose authority, independent of test progress."""

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event


def run(*args, timeout=30):
    return subprocess.check_output(args, timeout=timeout, text=True).strip()


def fence(container, cutoff, armed):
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
        return "evicted"
    if status != "0" or time.monotonic() >= cutoff:
        raise RuntimeError("Unexpected authority outcome.")
    return "finished"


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


def trial(project, case):
    compose = [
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
    worker = run(*compose, "-d", "drill-worker", "worker", case)
    authority = run(*compose, "-d", "drill", "authority", case)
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
        cutoff = time.monotonic() + 25
        with ThreadPoolExecutor(max_workers=1) as pool:
            # Arm before admission. The deadline task never waits for fault injection.
            armed = Event()
            guard = pool.submit(fence, authority, cutoff, armed)
            if not armed.wait(2) or guard.done():
                raise RuntimeError("External deadline unavailable.")
            run("docker", "exec", authority, "touch", root + "/armed", timeout=3)
            if case != "complete":
                suspend(authority, root, cutoff)
            if guard.result(timeout=40) != ("finished" if case == "complete" else "evicted"):
                raise RuntimeError("Independent deadline outcome mismatch.")
        status = run("docker", "wait", worker, timeout=10)
        if status != ("72" if case == "restore" else "0"):
            raise RuntimeError("Unexpected worker outcome.")
        if case != "complete":
            run(*compose, "--rm", "drill", "restart", case)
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
    for case in ("complete", "restore", "verify"):
        trial(sys.argv[1], case)
