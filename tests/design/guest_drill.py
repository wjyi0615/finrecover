"""Run the existing signed drill inside the disposable networkless guest."""

import os
import pwd
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from fence_namespace import until

DRILL = Path(__file__).with_name("enrolled_drill.py")
EXCHANGE = Path("/run/finrecover-worker")
SEALED = Path("/bridge/sealed/runs")


def restricted(name):
    account = pwd.getpwnam(name)
    return [
        "setpriv",
        "--no-new-privs",
        "--bounding-set=-all",
        "--clear-groups",
        "--reuid",
        str(account.pw_uid),
        "--regid",
        str(account.pw_gid),
    ]


def isolated(mounts):
    # No sibling process or alternate /proc/<pid>/root route in this namespace.
    return [
        "unshare",
        "--mount",
        "--pid",
        "--fork",
        "--kill-child",
        "--mount-proc",
        "sh",
        "-ec",
        mounts + '; exec "$@"',
        "sh",
        *restricted("frworker"),
    ]


def challenge(root, env):
    epoch = (root / "epoch").read_text()
    if not re.fullmatch("[0-9a-f]{32}", epoch):
        raise RuntimeError("Invalid guest epoch.")
    result = subprocess.run(
        [
            *isolated("mount -t tmpfs tmpfs /bridge; mount -t tmpfs tmpfs /run/finrecover-worker"),
            "psql",
            "-Xw",
            "-d",
            f"host={root} dbname=drill_{epoch} user=loader_{epoch} "
            "requirepeer=postgres connect_timeout=2",
            "-c",
            "SELECT 1",
        ],
        env=env,
        capture_output=True,
        timeout=10,
    )
    route = root / ".s.PGSQL.5432"
    if (
        result.returncode != 2
        or b"No such file or directory" not in result.stderr
        or os.fsencode(route) not in result.stderr
        or not route.is_socket()
    ):
        raise RuntimeError("Guest outsider denial missing.")


def drill(case, env):
    root = Path("/bridge") / case
    worker = subprocess.Popen(
        [
            *isolated("mount --bind /bridge /bridge; mount -o remount,bind,ro /bridge"),
            sys.executable,
            DRILL,
            "worker",
            case,
        ],
        env=env,
    )
    authority = subprocess.Popen(
        [*restricted("postgres"), sys.executable, DRILL, "authority", case],
        env=env,
    )
    until(lambda: root.is_dir() and (EXCHANGE / case).is_socket(), time.monotonic() + 25)
    (root / "armed").touch(exist_ok=False)
    until((root / "published").exists, time.monotonic() + 30)
    challenge(root, env)
    (root / "denied").touch(exist_ok=False)
    if worker.wait(timeout=65) != 0:
        raise RuntimeError("Guest loader failed.")
    if case == "private":
        if authority.wait(timeout=45) != 0:
            raise RuntimeError("Guest verification failed.")
        print("FINRECOVER_SIGNED_DRILL_COMPLETE", flush=True)
        return None
    state = os.waitid(os.P_PID, authority.pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT)
    if state.si_code != os.CLD_STOPPED or state.si_status != signal.SIGSTOP:
        raise RuntimeError("Guest reader interruption missing.")
    print("FINRECOVER_READER_INTERRUPTED", flush=True)
    return authority


def integrated(env):
    if os.getpid() != 1 or "finrecover_trial=1" not in Path("/proc/cmdline").read_text().split():
        raise RuntimeError("Disposable guest init required.")
    env = dict(env, FINRECOVER_CLOSED_TRIAL="1")
    EXCHANGE.mkdir(exist_ok=True)
    worker = pwd.getpwnam("frworker")
    os.chown(EXCHANGE, worker.pw_uid, worker.pw_gid)
    subprocess.run(
        [sys.executable, DRILL.with_name("install_trial_policy.py")],
        env=env,
        check=True,
        timeout=10,
    )
    drill("private", env)
    return drill("sealed", env)
