"""Run the existing signed drill inside the disposable networkless guest."""

import json
import os
import pwd
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from fence_namespace import until

from finrecover.artifact import strict_json

DRILL = Path(__file__).with_name("enrolled_drill.py")
EXCHANGE = Path("/run/finrecover-worker")
SEALED = Path("/bridge/sealed/runs")
HANDOFF_FAILURES = ("changed_attempt", "expired", "substituted", "changed_rows", "busy_history")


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


def check_command(case, user="frreader"):
    return [*restricted(user), sys.executable, DRILL, "check", case]


def expect(case, ticket, code, env, user="frreader"):
    result = subprocess.run(check_command(case, user), input=ticket, env=env, timeout=12)
    if result.returncode != code:
        raise RuntimeError("Unexpected verification admission outcome.")


def reject_writer(root, env):
    epoch = (root / "epoch").read_text()
    if not re.fullmatch("[0-9a-f]{32}", epoch):
        raise RuntimeError("Invalid guest epoch.")
    # Even the bootstrap peer on the private route cannot open the target.
    result = subprocess.run(
        [
            *restricted("postgres"),
            "psql",
            "-Xw",
            "-d",
            f"host={root}/runs/{epoch}/s dbname=drill_{epoch} "
            "requirepeer=postgres connect_timeout=2",
            "-c",
            "BEGIN; CREATE TABLE public.intruder(id int); ROLLBACK",
        ],
        env=env,
        capture_output=True,
        timeout=8,
    )
    if result.returncode != 2 or b"not currently accepting connections" not in result.stderr:
        raise RuntimeError("Closed database did not explicitly reject a writer.")


def drill(case, env, stale=None):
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
        stdout=subprocess.PIPE,
    )
    authority = subprocess.Popen(
        [*restricted("postgres"), sys.executable, DRILL, "authority", case],
        env=env,
    )
    until(lambda: root.is_dir() and (EXCHANGE / case).is_socket(), time.monotonic() + 25)
    (root / "armed").touch(exist_ok=False)
    until((root / "published").exists, time.monotonic() + 30)
    # The worker is still waiting for the archive descriptor at this point.
    epoch = (root / "epoch").read_text()
    reserved = (root / "runs" / epoch / "attempt.json").read_bytes()
    challenge(root, env)
    (root / "denied").touch(exist_ok=False)
    raw, _ = worker.communicate(timeout=65)
    if worker.returncode != 0:
        raise RuntimeError("Guest loader did not complete.")
    report = strict_json(raw)
    if report.pop("status") != "restored_pending_verification":
        raise RuntimeError("Unexpected restore outcome before verification.")
    database = report.pop("database_restore_ns")
    total = report.pop("restore_total_ns")
    if type(database) is not int or type(total) is not int or not 0 < database <= total:
        raise RuntimeError("Invalid restore durations.")
    ticket = json.dumps(report, sort_keys=True).encode()
    if ticket != reserved or report["restore_id"] != epoch:
        raise RuntimeError("Guest loader failed to return its sealed reference.")
    # The restore process and its descriptors are gone before any request.
    if case == "expired":
        if authority.wait(timeout=30) != 74:
            raise RuntimeError("Missing handoff expiry.")
        expect(case, ticket, 76, env)
        return
    reject_writer(root, env)
    if case == "busy_history":
        # Block the verification start commit after the restore is already sealed.
        with closing(sqlite3.connect(root / "history/history.sqlite3", timeout=2)) as db:
            db.execute("BEGIN IMMEDIATE")
            expect(case, ticket, 77, env)
            if authority.wait(timeout=30) != 1:
                raise RuntimeError("History contention did not stop the authority.")
        expect(case, ticket, 76, env)
        print("FINRECOVER_HISTORY_BUSY_DENIED", flush=True)
        return
    if case == "changed_rows":
        expect(case, ticket, 77, env)
        if authority.wait(timeout=30) != 82:
            raise RuntimeError("Missing signed data mismatch.")
        expect(case, ticket, 76, env)
        print("FINRECOVER_CHANGED_ROWS_DENIED", flush=True)
        return
    if case == "changed_attempt":
        # Simulate storage corruption after the loader exits. The requester
        # still presents the correct original reference over the same route.
        changed = dict(json.loads(ticket), binding="0" * 64)
        (root / "runs" / epoch / "attempt.json").write_text(json.dumps(changed, sort_keys=True))
        expect(case, ticket, 77, env)
        if authority.wait(timeout=30) != 79:
            raise RuntimeError("Changed reservation did not stop verification.")
        return
    if case == "substituted":
        # Republish an inert socket at the withdrawn path. A valid request
        # must still fail without the reader accepting a replacement route.
        with socket.socket(socket.AF_UNIX) as substitute:
            substitute.bind(str(root / ".s.PGSQL.5432"))
            expect(case, ticket, 77, env)
            if authority.wait(timeout=30) != 78:
                raise RuntimeError("Missing route substitution rejection.")
        return
    if case == "lost_owner":
        authority.kill()
        if authority.wait(timeout=5) != -signal.SIGKILL:
            raise RuntimeError("Missing authority death.")
        expect(case, ticket, 76, env)
        reject_writer(root, env)
        return
    if case == "handoff":
        print(f"FINRECOVER_RESTORE_NS {database} {total}", flush=True)
        expect(case, ticket, 75, env, "frworker")
        for field in ("service", "restore_id", "snapshot_id", "binding"):
            altered = json.loads(ticket)
            altered[field] = "x" * len(altered[field])
            expect(case, json.dumps(altered, sort_keys=True).encode(), 75, env)
        reject_writer(root, env)
        expect(case, ticket, 0, env)
        if authority.wait(timeout=45) != 0:
            raise RuntimeError("Guest verification failed.")
        subprocess.run(
            [*restricted("postgres"), sys.executable, DRILL, "history", case],
            env=env,
            check=True,
            timeout=12,
        )
        expect(case, ticket, 76, env)
        print("FINRECOVER_SIGNED_DRILL_COMPLETE", flush=True)
        return ticket
    expect(case, stale, 75, env)
    requester = subprocess.Popen(check_command(case), env=env, stdin=subprocess.PIPE)
    requester.stdin.write(ticket)
    requester.stdin.close()
    state = os.waitid(os.P_PID, authority.pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT)
    if state.si_code != os.CLD_STOPPED or state.si_status != signal.SIGSTOP:
        raise RuntimeError("Guest reader interruption missing.")
    if requester.poll() is not None:
        raise RuntimeError("Interrupted verification returned early.")
    print("FINRECOVER_READER_INTERRUPTED", flush=True)
    return authority


def prepare_guest(env):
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
    return env


def integrated(env):
    env = prepare_guest(env)
    ticket = drill("handoff", env)
    drill("lost_owner", env)
    return drill("sealed", env, ticket)
