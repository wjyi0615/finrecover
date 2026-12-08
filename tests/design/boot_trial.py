#!/app/.venv/bin/python
"""PID 1 in the disposable, networkless reboot fixture only."""

import json
import os
import pwd
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from enrolled_drill import check_trial_history, scalar
from fence_namespace import client_env, interrupted_run, restart, until
from guest_drill import HANDOFF_FAILURES, SEALED, drill, integrated, prepare_guest

from finrecover.allocation import ClosedCluster, exclusive_epoch
from finrecover.enrollment import _validate
from finrecover.process import OperationError

ROOT = Path("/trial/reboot")
RECORD = Path("/trial/previous-boot")
ACTIVE = """SELECT count(*) FROM pg_stat_activity
            WHERE application_name='trial_witness'
            AND wait_event='PgSleep' AND backend_xid IS NOT NULL"""
WAITING = """SELECT count(*) FROM pg_stat_activity
             WHERE application_name='commit_probe' AND wait_event='SyncRep'
             AND state='active' AND query='COMMIT;'"""


@contextmanager
def pending_commit(cluster):
    # Only this disposable writer cluster waits for a nonexistent standby.
    # Hold the real COMMIT between local WAL flush and client acknowledgement.
    with (cluster.data / "postgresql.conf").open("a") as config:
        config.write("\nsynchronous_standby_names = 'absent_standby'\n")
    cluster.sql("SELECT pg_reload_conf()")
    until(
        lambda: cluster.sql("SHOW synchronous_standby_names") == b"absent_standby",
        time.monotonic() + 15,
    )
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-d", cluster.database],
        env={**client_env(cluster.run), "PGAPPNAME": "commit_probe"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as peer:
        try:
            xid = scalar(
                peer,
                "BEGIN; SET LOCAL synchronous_commit=on; "
                "CREATE TABLE public.edge(id int); INSERT INTO public.edge VALUES (1); "
                "SELECT txid_current()",
            ).strip()
            start = cluster.sql("SELECT pg_current_wal_insert_lsn()")
            peer.stdin.write(b"COMMIT;\n")
            peer.stdin.flush()
            until(lambda: cluster.sql(WAITING) == b"1", time.monotonic() + 15)
            end = cluster.sql("SELECT pg_current_wal_flush_lsn()")
            yield dict(xid=str(int(xid)), start=start.decode(), end=end.decode())
        finally:
            peer.kill()


def confirm_local_commit(run, evidence):
    # Offline diagnostic only. A local commit cannot authorize success or retry.
    records = subprocess.check_output(
        [
            "pg_waldump",
            "-p",
            str(run / "data" / "pg_wal"),
            "-r",
            "Transaction",
            "-n",
            "2",
            "-x",
            evidence["xid"],
            "-s",
            evidence["start"],
            "-e",
            evidence["end"],
        ],
        env=client_env(run),
        stderr=subprocess.DEVNULL,
        timeout=10,
    )
    if records.count(b"desc: COMMIT ") != 1:
        raise RuntimeError("Missing unique local commit evidence.")
    print("FINRECOVER_UNACKNOWLEDGED_LOCAL_COMMIT", flush=True)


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
                    b"INSERT INTO public.pending VALUES (1);\nSELECT pg_sleep(360);\nCOMMIT;\n"
                )
                session.stdin.flush()
                until(lambda: cluster.sql(ACTIVE) == b"1", time.monotonic() + 30)
                with pending_commit(cluster) as evidence:
                    with RECORD.open("x") as stream:
                        json.dump(dict(host=host, epoch=run.name, commit=evidence), stream)
                    os.sync()
                    print("FINRECOVER_ACTIVE_TRANSACTION", flush=True)
                    os.kill(os.getpid(), signal.SIGSTOP)
                    raise RuntimeError("Guest supervisor unexpectedly resumed.")
            finally:
                session.kill()


def observe(authority_pid):
    # Independent evidence that stopping the supervisor leaves a live writer.
    run = interrupted_run(ROOT)
    sealed = interrupted_run(SEALED)
    reader = f"""SELECT a.usename FROM pg_stat_activity a
                JOIN pg_database d ON d.oid=a.datid
                JOIN pg_roles r ON r.rolname=a.usename
                WHERE d.datname='drill_{sealed.name}' AND NOT d.datallowconn
                AND NOT r.rolcanlogin AND a.state='idle in transaction'"""
    while True:
        status = Path(f"/proc/{authority_pid}/status").read_text()
        if "State:\tT (stopped)" not in status:
            raise RuntimeError("Interrupted authority resumed.")
        count = subprocess.check_output(
            ["psql", "-XqAtw", "-d", "postgres", "-c", ACTIVE + ";" + WAITING],
            env=client_env(run),
            timeout=5,
        )
        if count.splitlines() != [b"1", b"1"]:
            raise RuntimeError("Lost the active transaction before power removal.")
        role = subprocess.check_output(
            ["psql", "-XqAtw", "-d", "postgres", "-c", reader],
            env=client_env(sealed),
            timeout=5,
        )
        if role.strip() != b"verifier":
            raise RuntimeError("Lost the sealed reader before power removal.")
        print("FINRECOVER_WRITER_ACTIVE_COMMIT_WAITING", flush=True)
        time.sleep(2)


def reject_old_boot(record, machine, boot, now):
    _validate(record, machine, record["boot_id"], now)
    try:
        _validate(record, machine, boot, now)
    except OperationError:
        return
    raise RuntimeError("Old boot binding survived.")


def second_boot(machine, boot):
    previous = json.loads(RECORD.read_bytes())
    host = previous["host"]
    now = int(time.time())
    registration = json.loads(Path("/etc/finrecover/recovery.json").read_bytes())
    if registration["boot_id"] != host["boot_id"]:
        raise RuntimeError("Unexpected enrolled boot identity.")
    if boot == host["boot_id"] or interrupted_run(ROOT).name != previous["epoch"]:
        raise RuntimeError("Expected a new boot with the same quarantined epoch.")
    # Check the actual signed-drill registration as well as the writer fixture.
    # Expiry, a different machine or malformed data must not satisfy this test.
    for record in (host, registration):
        reject_old_boot(record, machine, boot, now)
    confirm_local_commit(interrupted_run(ROOT), previous["commit"])
    check_restart(ROOT)
    check_restart(SEALED)
    check_restart(Path("/bridge/lost_owner/runs"))
    print("FINRECOVER_CLOSED_AFTER_REBOOT", flush=True)


def check_restart(root):
    original = interrupted_run(root)
    if root != ROOT:
        check_trial_history(root.parent)
        attempt = json.loads((original / "attempt.json").read_bytes())
        if attempt["restore_id"] != original.name:
            raise RuntimeError("Interrupted restore identity changed across reboot.")
    restart(root)
    # Even a second admission attempt after the restart check must fail.
    try:
        with exclusive_epoch(root):
            raise RuntimeError("Uncertain operation admitted a retry.")
    except OperationError:
        if interrupted_run(root) != original:
            raise
    if [entry for entry in root.iterdir() if entry.is_dir()] != [original]:
        raise RuntimeError("Unexpected replacement allocation.")


if __name__ == "__main__":
    if "finrecover_trial=1" not in Path("/proc/cmdline").read_text().split():
        raise RuntimeError("Disposable guest required.")
    if os.getpid() == 1:
        env = {"PATH": "/usr/lib/postgresql/15/bin:/usr/sbin:/usr/bin:/bin", "LC_ALL": "C"}
        Path("/dev/shm").mkdir(exist_ok=True)
        subprocess.run(
            ["mount", "-t", "tmpfs", "tmpfs", "/dev/shm"], env=env, check=True, timeout=5
        )
        if "finrecover_changed=1" in Path("/proc/cmdline").read_text().split():
            if Path("/bridge/changed_attempt").exists():
                subprocess.run(
                    [sys.executable, __file__, "check_changed"],
                    env=env,
                    user="postgres",
                    group="postgres",
                    extra_groups=[],
                    check=True,
                    timeout=90,
                )
                print("FINRECOVER_CHANGED_CLOSED", flush=True)
            else:
                trial_env = prepare_guest(env)
                for case in HANDOFF_FAILURES:
                    drill(case, trial_env)
                os.sync()
                print("FINRECOVER_HANDOFF_GUARDS", flush=True)
                print("FINRECOVER_CHANGED_DENIED", flush=True)
            signal.pause()
            raise RuntimeError("Unexpected return from guest wait.")
        if not RECORD.exists():
            interrupted_authority = integrated(env)
        with subprocess.Popen(
            [sys.executable, __file__],
            env=env,
            user="postgres",
            group="postgres",
            extra_groups=[],
        ) as supervisor:
            state = os.waitid(os.P_PID, supervisor.pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT)
            if state.si_code == os.CLD_STOPPED and state.si_status == signal.SIGSTOP:
                print("FINRECOVER_SUPERVISOR_STOPPED", flush=True)
                subprocess.run(
                    [sys.executable, __file__, "observe", str(interrupted_authority.pid)],
                    env=env,
                    user="postgres",
                    group="postgres",
                    extra_groups=[],
                    check=True,
                    timeout=300,
                )
            if supervisor.wait(timeout=300) != 0:
                raise RuntimeError("Guest supervisor failed.")
        time.sleep(30)
    elif sys.argv[1:] == ["check_changed"]:
        registration = json.loads(Path("/etc/finrecover/recovery.json").read_bytes())
        machine = Path("/etc/machine-id").read_text().strip()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        reject_old_boot(registration, machine, boot, int(time.time()))
        for case in HANDOFF_FAILURES:
            check_restart(Path("/bridge") / case / "runs")
    elif sys.argv[1:2] == ["observe"]:
        observe(int(sys.argv[2]))
    else:
        machine = Path("/etc/machine-id").read_text().strip()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        (second_boot if RECORD.exists() else first_boot)(machine, boot)
