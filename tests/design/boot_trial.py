#!/app/.venv/bin/python
"""PID 1 in the disposable, networkless reboot fixture only."""

import json
import os
import pwd
import subprocess
import sys
import time
from pathlib import Path

from fence_namespace import client_env, interrupted_run, restart, until

from finrecover.allocation import ClosedCluster, exclusive_epoch
from finrecover.enrollment import _validate
from finrecover.process import OperationError

ROOT = Path("/trial/reboot")
RECORD = Path("/trial/previous-boot")


def account(name):
    entry = pwd.getpwnam(name)
    return {"uid": entry.pw_uid, "gid": entry.pw_gid}


def first_boot(machine, boot):
    now = int(time.time())
    # Exercise the host fields only. This guest has no producer or restore grant.
    host = dict(
        environment="trial",
        machine_id=machine,
        boot_id=boot,
        authority=account("postgres"),
        worker=account("frworker"),
        valid_from=now - 1,
        expires_at=now + 3600,
        producer={},
    )
    _validate(host, machine, boot, now)
    with exclusive_epoch(ROOT) as run, ClosedCluster(run, 300).started() as cluster:
        cluster.allocate("123")
        cluster.sql(f"ALTER DATABASE {cluster.database} ALLOW_CONNECTIONS true")
        with subprocess.Popen(
            ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", cluster.database],
            env=client_env(run),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as session:
            try:
                session.stdin.write(
                    b"BEGIN;\nCREATE TABLE public.pending(id int);\n"
                    b"INSERT INTO public.pending VALUES (1);\nSELECT pg_sleep(180);\n"
                )
                session.stdin.flush()
                query = """SELECT count(*) FROM pg_stat_activity
                           WHERE application_name='trial_witness'
                           AND wait_event='PgSleep' AND backend_xid IS NOT NULL"""
                until(lambda: cluster.sql(query) == b"1", time.monotonic() + 30)
                with RECORD.open("x") as stream:
                    json.dump({"host": host, "epoch": run.name}, stream)
                os.sync()
                print("FINRECOVER_ACTIVE_TRANSACTION", flush=True)
                session.wait(timeout=120)
                raise RuntimeError("Expected abrupt guest power loss.")
            finally:
                session.kill()


def second_boot(machine, boot):
    previous = json.loads(RECORD.read_bytes())
    host = previous["host"]
    now = int(time.time())
    _validate(host, machine, host["boot_id"], now)
    if boot == host["boot_id"] or interrupted_run(ROOT).name != previous["epoch"]:
        raise RuntimeError("Expected a new boot with the same quarantined epoch.")
    try:
        _validate(host, machine, boot, now)
    except OperationError:
        pass
    else:
        raise RuntimeError("Old boot binding survived.")
    restart(ROOT)
    print("FINRECOVER_CLOSED_AFTER_REBOOT", flush=True)


if __name__ == "__main__":
    if "finrecover_trial=1" not in Path("/proc/cmdline").read_text().split():
        raise RuntimeError("Disposable guest required.")
    if os.getpid() == 1:
        env = {"PATH": "/usr/lib/postgresql/15/bin:/usr/sbin:/usr/bin:/bin", "LC_ALL": "C"}
        Path("/dev/shm").mkdir(exist_ok=True)
        subprocess.run(
            ["mount", "-t", "tmpfs", "tmpfs", "/dev/shm"], env=env, check=True, timeout=5
        )
        subprocess.run(
            [sys.executable, __file__],
            env=env,
            user="postgres",
            group="postgres",
            extra_groups=[],
            check=True,
            timeout=360,
        )
        time.sleep(30)
    else:
        machine = Path("/etc/machine-id").read_text().strip()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        (second_boot if RECORD.exists() else first_boot)(machine, boot)
