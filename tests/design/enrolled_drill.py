"""Disposable Linux fixture only. No caller-selected database, route or archive."""

import errno
import hashlib
import json
import os
import re
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import guest_handoff
from fence_namespace import interrupted_run, restart, until

from finrecover.allocation import (
    ClosedCluster,
    RestoreInterrupted,
    WorkerUnconfirmed,
    check_attempt,
    interrupted_result,
    receive_duration,
    reserve_attempt,
    restore_attempt,
    sealed_result,
)
from finrecover.backup import tool_environment
from finrecover.enrollment import SOCKET, _enrolled, _peer, authority_check, inspected_archive
from finrecover.history import HistoryError, open_history, read_jobs
from finrecover.issuance import authenticated_copy
from finrecover.process import OperationError
from finrecover.verification import VerificationMismatch, verify_tables

SERVICE = "example-postgres"
INTERRUPTIONS = ("before_timeout", "before_cancel", "during_timeout", "during_cancel")


def interrupt(channel, case):
    # The worker is waiting for its descriptor or blocked on a real catalog lock.
    print(f"INTERRUPT {case}", flush=True)
    if case.endswith("_cancel"):
        signal.signal(signal.SIGINT, signal.default_int_handler)
        signal.raise_signal(signal.SIGINT)
    else:
        channel.settimeout(0.25)
        channel.recv(1)
    raise RuntimeError("Expected an interruption while the worker was blocked.")


def checkpoint(root, stage):
    if root.name == stage:
        (root / "interrupt").touch(exist_ok=False)
        time.sleep(90)
        raise RuntimeError("External deadline did not terminate the trial.")


def worker(root, endpoint):
    host, _, binding = _enrolled("worker", SERVICE, "trial")
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(endpoint))
        endpoint.chmod(0o622)
        listener.listen(1)
        listener.settimeout(60)
        channel, _ = listener.accept()
        with channel, tempfile.TemporaryDirectory() as tmp:
            channel.settimeout(60)
            _peer(channel, host["authority"])
            channel.sendall(binding.encode())
            with inspected_archive(channel, host["authority"]["uid"]) as (archive, digest):
                epoch = (root / "epoch").read_text()
                assert re.fullmatch("[0-9a-f]{32}", epoch)
                assert not os.access(root, os.W_OK) and not os.access(root / "runs", os.X_OK)
                try:
                    os.link(root / ".s.PGSQL.5432", root / "alternate")
                except OSError as exc:
                    assert exc.errno in (errno.EROFS, errno.EACCES, errno.EPERM)
                else:
                    raise AssertionError("Worker could publish another route.")
                assert _enrolled("worker", SERVICE, "trial")[2] == binding
                env = tool_environment(Path(tmp))
                started_ns = time.monotonic_ns()
                result = subprocess.run(
                    [
                        "pg_restore",
                        "--single-transaction",
                        "--exit-on-error",
                        "--no-owner",
                        "--no-privileges",
                        "--no-password",
                        "--dbname",
                        f"host={root} port=5432 dbname=drill_{epoch} user=loader_{epoch} "
                        "requirepeer=postgres connect_timeout=3",
                    ],
                    env=env,
                    cwd=tmp,
                    stdin=archive,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=60,
                )
                database_ns = time.monotonic_ns() - started_ns
                if result.returncode and root.name in ("restore", "guard_dead"):
                    sys.exit(72)
                result.check_returncode()
                if root.name == "worker_lost":
                    os._exit(81)  # Lose only the worker after commit, before acknowledgement.
                if root.name == "lost_ack":
                    # Withhold completion even after pg_restore reports success.
                    assert channel.recv(1) == b""
                    sys.exit(73)
                channel.sendall(f"{digest} {database_ns}".encode("ascii"))
                if root.name in guest_handoff.CASES or root.name in INTERRUPTIONS:
                    report = channel.recv(guest_handoff.LIMIT + 1)
                    if not 0 < len(report) <= guest_handoff.LIMIT:
                        raise OperationError("Missing or invalid sealed result.")
                    sys.stdout.buffer.write(report)


def configure_peers(cluster, begin_admission):
    # Even a partially applied admission change makes rollback uncertain.
    cluster.remaining()
    begin_admission()
    # Only this fixture changes the running peer map. Ordinary restart retains
    # the reject-only default. Remove temporary rules before enabling LOGIN.
    db, loader = cluster.database, cluster.loader
    hba = cluster.run / "bootstrap.hba"
    ident = cluster.data / "pg_ident.conf"
    ident.write_text(f"trial frworker {loader}\ntrial postgres verifier\n")
    hba.write_text(
        f"local postgres,{db} postgres peer\n"
        f"local {db} {loader},verifier peer map=trial\nlocal all all reject\n"
    )
    previous = cluster.sql("SELECT pg_conf_load_time()")
    assert cluster.sql("SELECT pg_reload_conf()") == b"t"
    until(lambda: cluster.sql("SELECT pg_conf_load_time()") != previous, cluster.deadline)
    hba.unlink()
    # The bootstrap lock holder also counts toward the database connection limit.
    cluster.sql(f"ALTER DATABASE {db} CONNECTION LIMIT 2")
    cluster.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS true")
    cluster.sql(f"GRANT CREATE ON SCHEMA public TO {loader}", db)
    cluster.sql(f"GRANT CONNECT ON DATABASE {db} TO {loader}")
    cluster.sql(f"ALTER ROLE {loader} LOGIN CONNECTION LIMIT 1")


@contextmanager
def session(cluster, role):
    with subprocess.Popen(
        [
            "psql",
            "-XqAtw",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            f"dbname={cluster.database} user={role} requirepeer=postgres",
        ],
        env=cluster.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()


def scalar(holder, sql):
    holder.stdin.write(sql.encode() + b";\n")
    holder.stdin.flush()
    with selectors.DefaultSelector() as ready:
        ready.register(holder.stdout, selectors.EVENT_READ)
        assert ready.select(3)
    line = holder.stdout.readline()
    assert line
    return line


def send_archive(channel, archive, signed):
    packet = json.dumps(dict(expected=signed["expected"], sha256=signed["archive_sha256"])).encode()
    assert socket.send_fds(channel, [packet], [archive.fileno()]) == len(packet)


def private_restore(root, cluster, channel, archive, signed, binding):
    # Only the one worker and authority mount this allocation. Test the
    # outsider while login is open, before giving the worker its descriptor.
    route = root / cluster.endpoint.name
    os.link(cluster.endpoint, route)
    try:
        route.chmod(0o722)
        (root / "published").touch(exist_ok=False)
        until((root / "denied").exists, time.monotonic() + 12)
        assert route.samefile(cluster.endpoint)
        assert authority_check(SERVICE, "trial")[2] == binding
        send_archive(channel, archive, signed)
        database_ns = receive_duration(channel, signed["archive_sha256"])
    finally:
        cluster.endpoint.chmod(0o700)
        route.unlink()
    cluster.sql(f"ALTER ROLE {cluster.loader} NOLOGIN")
    cluster.sql(f"ALTER DATABASE {cluster.database} ALLOW_CONNECTIONS false")
    until(
        lambda: (
            cluster.sql(f"SELECT count(*) FROM pg_stat_activity WHERE datname='{cluster.database}'")
            == b"0"
        ),
        time.monotonic() + 3,
    )
    return database_ns


def restore(root, cluster, channel, archive, signed, binding):
    # Hold a synthetic catalog conflict until the real loader has connected.
    # Publishing a hard link avoids resolving a mutable alias. The worker mount
    # is read-only and the private socket directory remains inaccessible.
    db, loader = cluster.database, cluster.loader
    with session(cluster, "postgres") as holder:
        holder.stdin.write(b"BEGIN; CREATE TABLE public.items(id int);\n")
        holder.stdin.flush()
        until(
            lambda: (
                cluster.sql(
                    f"SELECT count(*) FROM pg_stat_activity WHERE datname='{db}' "
                    "AND state='idle in transaction'"
                )
                == b"1"
            ),
            cluster.deadline,
        )
        route = root / cluster.endpoint.name
        os.link(cluster.endpoint, route)
        try:
            route.chmod(0o722)
            assert route.samefile(cluster.endpoint)
            assert authority_check(SERVICE, "trial")[2] == binding
            send_archive(channel, archive, signed)

            # Observe on the already connected bootstrap session so no client
            # resolves a new path during the temporary publication interval.
            def admitted():
                return (
                    scalar(
                        holder,
                        "DO $$ BEGIN PERFORM pg_stat_clear_snapshot(); END $$; "
                        f"SELECT count(*) FROM pg_stat_activity WHERE datname='{db}' "
                        f"AND usename='{loader}' AND wait_event_type='Lock' "
                        "AND backend_xid IS NOT NULL",
                    )
                    == b"1\n"
                )

            until(admitted, time.monotonic() + 15)
        finally:
            cluster.endpoint.chmod(0o700)
            route.unlink()
        cluster.sql(f"ALTER ROLE {loader} NOLOGIN")
        cluster.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS false")
        if root.name in ("during_timeout", "during_cancel"):
            interrupt(channel, root.name)
        checkpoint(root, "restore")
        checkpoint(root, "guard_dead")
        if root.name in ("lost_ack", "worker_lost"):
            # Release the synthetic conflict. Observe committed data through
            # the existing session without reopening admission or retrying.
            holder.stdin.write(b"ROLLBACK;\n")
            until(
                lambda: scalar(holder, "SELECT to_regclass('public.items') IS NOT NULL") == b"t\n",
                time.monotonic() + 10,
            )
            assert scalar(holder, "SELECT array_agg(id) FROM public.items") == b"{1}\n"
            if root.name == "worker_lost":
                print("PASS committed row visible after load", flush=True)
                return receive_duration(channel, signed["archive_sha256"])
            with selectors.DefaultSelector() as ready:
                ready.register(channel, selectors.EVENT_READ)
                assert not ready.select(0)
            print("PASS committed row visible before acknowledgement", flush=True)
            checkpoint(root, "lost_ack")
        holder.communicate(b"ROLLBACK;\n", timeout=5)
        assert holder.returncode == 0
        return receive_duration(channel, signed["archive_sha256"])


@contextmanager
def sealed_reader(cluster, case):
    db = cluster.database
    cluster.sql(f"ALTER DATABASE {db} CONNECTION LIMIT 1")
    cluster.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS true")
    if case == "changed_rows":
        # Synthetic fault before sealing. Preserve the table shape and count.
        cluster.sql("UPDATE public.items SET id=2 WHERE id=1", db)
    cluster.sql("CREATE ROLE verifier NOLOGIN CONNECTION LIMIT 1")
    cluster.sql("GRANT SELECT ON public.items, public.empty TO verifier", db)
    cluster.sql(f"GRANT CONNECT ON DATABASE {db} TO verifier")
    cluster.sql("ALTER ROLE verifier LOGIN")
    with session(cluster, "verifier") as reader:
        reader.stdin.write(b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n")
        reader.stdin.flush()
        until(
            lambda: (
                cluster.sql(
                    f"SELECT usename FROM pg_stat_activity WHERE datname='{db}' "
                    "AND state='idle in transaction'"
                )
                == b"verifier"
            ),
            cluster.deadline,
        )
        cluster.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS false")
        cluster.sql("ALTER ROLE verifier NOLOGIN")
        assert (
            cluster.sql(f"SELECT usename FROM pg_stat_activity WHERE datname='{db}'") == b"verifier"
        )
        yield reader


def check_seal(root, cluster, reader, target, binding):
    cluster.remaining()
    assert authority_check(SERVICE, "trial")[2] == binding
    assert (cluster.run.parent / "active").read_text() == cluster.run.name
    assert (cluster.run / "QUARANTINED").is_file()
    if os.path.lexists(root / cluster.endpoint.name):
        sys.exit(78)  # The withdrawn route reappeared. Quarantine the allocation.
    assert cluster.server.poll() is None and cluster.route() == target["route"]
    assert scalar(reader, "SHOW transaction_read_only") == b"on\n"
    assert scalar(reader, "SELECT current_user") == b"verifier\n"
    assert (
        cluster.sql(
            f"SELECT a.pid FROM pg_stat_activity a JOIN pg_database d ON d.oid=a.datid "
            f"WHERE d.oid={target['database_oid']} AND d.datname='{cluster.database}' "
            "AND NOT d.datallowconn AND a.usename='verifier' AND a.state='idle in transaction' "
            "AND NOT EXISTS (SELECT FROM pg_roles WHERE rolcanlogin AND rolname IN "
            f"('verifier','{cluster.loader}')) "
            "AND (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' "
            "AND pid<>pg_backend_pid())=1"
        )
        == scalar(reader, "SELECT pg_backend_pid()").strip()
    )


def verify(root, cluster, reader, target, binding, expected):
    checkpoint(root, "verify")
    if root.name == "sealed":
        os.kill(os.getpid(), signal.SIGSTOP)
        raise RuntimeError("Interrupted reader must never resume.")
    started = time.monotonic_ns()
    verify_tables(reader, target["database_oid"], expected, cluster.deadline)
    check_seal(root, cluster, reader, target, binding)
    output, _ = reader.communicate(b"COMMIT;\n", timeout=cluster.remaining())
    assert reader.returncode == 0 and not output
    elapsed = time.monotonic_ns() - started
    assert elapsed > 0
    return elapsed


def fixture_expectations():
    return {
        f"public.{name}": dict(
            columns=[dict(name="id", type="int4", nullable=False)],
            primary_key=dict(name=name + "_pkey", column="id"),
            row_count=count,
            sha256=hashlib.sha256(data).hexdigest(),
        )
        for name, count, data in (("empty", 0, b""), ("items", 1, b"\x01\0\0\0\x01"))
    }


def expose_without_conflict(root, cluster):
    # Negative control. No archive is handed out and no catalog lock orders clients.
    route = root / cluster.endpoint.name
    os.link(cluster.endpoint, route)
    try:
        route.chmod(0o722)
        until((root / "connected").exists, time.monotonic() + 25)
    finally:
        cluster.endpoint.chmod(0o700)
        route.unlink()
    cluster.sql(f"ALTER ROLE {cluster.loader} NOLOGIN")
    cluster.sql(f"ALTER DATABASE {cluster.database} ALLOW_CONNECTIONS false")
    assert (
        cluster.sql(
            f"SELECT usename FROM pg_stat_activity WHERE datname='{cluster.database}' "
            "AND state='idle in transaction' AND backend_xid IS NOT NULL"
        )
        == cluster.loader.encode()
    )
    checkpoint(root, "shared")


class TrialLog:
    """Track only the job started by this authority. Never resume from SQLite."""

    def __init__(self, store):
        self.store = store
        self.active = None

    def finish(self, status, **fields):
        self.store.finish_recovery(self.active, status, **fields)
        self.active = None


def run_authority(root, endpoint):
    root.mkdir(mode=0o755)
    with open_history(root / "history") as store:
        store.migrate_recovery()
        log = TrialLog(store)
        try:
            with ExitStack() as clients:
                authority(root, endpoint, clients, log)
        except RestoreInterrupted as error:
            if log.active is not None:
                log.finish(error.result["status"], failure_code=error.result["failure_code"])
            raise
        except VerificationMismatch:
            log.finish("failed", failure_code="mismatch")
            raise
        except (OperationError, OSError):
            if log.active is not None:
                log.finish("indeterminate", failure_code="outcome_unknown")
            raise


def authority(root, endpoint, clients, log):
    requester = None
    host, policy, binding = authority_check(SERVICE, "trial")
    incoming = Path("/handoff")
    until((root / "armed").exists, time.monotonic() + 30)
    started_ns = time.monotonic_ns()
    with (
        restore_attempt(root / "runs") as (run, begin_admission),
        (incoming / "archive").open("rb") as stream,
    ):
        (root / "epoch").write_text(run.name)
        with authenticated_copy(
            SERVICE,
            (incoming / "snapshot").read_text(),
            run,
            (incoming / "bundle").read_bytes(),
            policy,
            stream,
        ) as (archive, signed, _):
            assert signed["expected"] == fixture_expectations()
            source = signed["source"]["system_id"]
            with ClosedCluster(run, 120).started() as cluster:
                target = cluster.allocate(source)
                ticket = reserve_attempt(run, target, binding, signed)
                # The actual reference can be redeemed by the guest requester.
                # Keep only its digest in history, even in this disposable trial.
                reference = hashlib.sha256(ticket).hexdigest()
                log.store.start_restore(
                    SERVICE,
                    run.name,
                    signed["run_id"],
                    signed["snapshot_id"],
                    signed["archive_sha256"],
                    reference,
                )
                log.active = run.name
                check_attempt(ticket, run, target, authority_check(SERVICE, "trial")[2], signed)
                cluster.remaining()
                if root.name == "shared":
                    configure_peers(cluster, begin_admission)
                    expose_without_conflict(root, cluster)
                    raise RuntimeError("Negative control must never reach verification.")
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
                    channel.settimeout(60)
                    channel.connect(str(endpoint))
                    _peer(channel, host["worker"])
                    assert channel.recv(65) == binding.encode()
                    if root.name in ("before_timeout", "before_cancel"):
                        assert (
                            cluster.sql(
                                "SELECT NOT datallowconn AND NOT rolcanlogin "
                                "FROM pg_database, pg_roles "
                                f"WHERE datname='{cluster.database}' AND rolname='{cluster.loader}'"
                            )
                            == b"t"
                        )
                        interrupt(channel, root.name)
                    check_attempt(ticket, run, target, authority_check(SERVICE, "trial")[2], signed)
                    configure_peers(cluster, begin_admission)
                    load = (
                        private_restore
                        if root.name == "private" or root.name in guest_handoff.CASES
                        else restore
                    )
                    load_started_ns = time.monotonic_ns()
                    database_ns = load(root, cluster, channel, archive, signed, binding)
                    if database_ns > time.monotonic_ns() - load_started_ns:
                        raise WorkerUnconfirmed(
                            "Worker duration exceeds the observed load interval."
                        )
                    assert cluster.live(source) == (target["system_id"], target["started"])
                    assert authority_check(SERVICE, "trial")[2] == binding
                    with sealed_reader(cluster, root.name) as reader:
                        check_seal(root, cluster, reader, target, binding)
                        report = sealed_result(
                            ticket, run, target, binding, signed, started_ns, database_ns
                        )
                        log.finish(
                            "restored_pending_verification",
                            database_restore_ns=database_ns,
                            restore_total_ns=report["restore_total_ns"],
                        )
                        check_seal(root, cluster, reader, target, binding)
                        check_attempt(ticket, run, target, binding, signed)
                        cluster.remaining()
                        if root.name in guest_handoff.CASES:
                            requester = clients.enter_context(
                                guest_handoff.verifier_request(
                                    root, cluster, channel, ticket, report
                                )
                            )
                            check_seal(root, cluster, reader, target, binding)
                            try:
                                check_attempt(ticket, run, target, binding, signed)
                            except OperationError:
                                sys.exit(79)  # Refuse the request before reading restored rows.
                            cluster.remaining()
                        log.active = log.store.start_verify(run.name, reference)
                        check_seal(root, cluster, reader, target, binding)
                        check_attempt(ticket, run, target, binding, signed)
                        verification_ns = verify(
                            root, cluster, reader, target, binding, signed["expected"]
                        )
                assert cluster.live(source) == (target["system_id"], target["started"])
                assert authority_check(SERVICE, "trial")[2] == binding
        cluster.remaining()
        assert authority_check(SERVICE, "trial")[2] == binding
        assert (run.parent / "active").read_text() == run.name
        check_attempt(ticket, run, target, binding, signed)
        log.finish("verified", verification_ns=verification_ns)
        if requester is not None:
            assert authority_check(SERVICE, "trial")[2] == binding
            check_attempt(ticket, run, target, binding, signed)
            cluster.remaining()
            result = dict(json.loads(ticket), status="verified", verification_ns=verification_ns)
            requester.sendall(json.dumps(result, sort_keys=True).encode())
    print("PASS synthetic signed drill, closed reader handoff and stopped allocation", flush=True)


def check_trial_history(root):
    """A fresh observer checks records without using them to recover access."""
    rows, more = read_jobs(root / "history", SERVICE, 3)
    assert not more
    jobs = {row["operation"]: row for row in rows}
    restore = jobs["restore"]
    epoch = (root / "epoch").read_text()
    assert restore["job_id"] == restore["restore_id"] == epoch
    receipt = json.loads(json.loads(Path("/handoff/bundle").read_bytes())["receipt"])
    assert restore["backup_id"] == receipt["run_id"]
    assert restore["snapshot_id"] == receipt["snapshot_id"]
    assert restore["archive_sha256"] == receipt["archive_sha256"]
    if root.name != "changed_attempt":
        ticket = (root / "runs" / epoch / "attempt.json").read_bytes()
        assert restore["allocation_ref"] == hashlib.sha256(ticket).hexdigest()
        assert restore["snapshot_id"] == json.loads(ticket)["snapshot_id"]
    pending = "restored_pending_verification"
    expected = {
        "complete": (pending, "verified"),
        "private": (pending, "verified"),
        "handoff": (pending, "verified"),
        "changed_rows": (pending, "failed"),
        "verify": (pending, "running"),
        "sealed": (pending, "running"),
        "restore": ("running", None),
        "guard_dead": ("running", None),
        "lost_ack": ("running", None),
        "worker_lost": ("indeterminate", None),
        "before_cancel": ("failed", None),
        "before_timeout": ("failed", None),
        "during_cancel": ("indeterminate", None),
        "during_timeout": ("indeterminate", None),
        "expired": (pending, None),
        "lost_owner": (pending, None),
        "substituted": (pending, None),
        "changed_attempt": (pending, None),
        "busy_history": (pending, None),
    }
    load, check = expected[root.name]
    assert restore["status"] == load and len(rows) == (2 if check else 1)
    if check:
        verification = jobs["verify"]
        assert verification["status"] == check and verification["job_id"] != epoch
        for key in ("backup_id", "restore_id", "snapshot_id", "archive_sha256", "allocation_ref"):
            assert verification[key] == restore[key]
        if check == "failed":
            assert verification["failure_code"] == "mismatch"
    print(f"PASS history {root.name} restore={load} verify={check}", flush=True)


if __name__ == "__main__":
    action, case = sys.argv[1:]
    if (
        not __debug__
        or os.environ.get("FINRECOVER_CLOSED_TRIAL") != "1"
        or case
        not in (
            "complete",
            "restore",
            "verify",
            "guard_dead",
            "lost_ack",
            "worker_lost",
            "shared",
            "private",
            *INTERRUPTIONS,
            *guest_handoff.CASES,
        )
    ):
        raise RuntimeError("Disposable Linux trial required.")
    root = Path("/bridge") / case
    endpoint = SOCKET.with_name(case)
    if action == "worker":
        try:
            worker(root, endpoint)
        except (
            OperationError,
            BrokenPipeError,
            ConnectionResetError,
            subprocess.CalledProcessError,
        ):
            print("Worker could not confirm completion.", file=sys.stderr)
            sys.exit(80)
    elif action == "authority":
        try:
            run_authority(root, endpoint)
        except HistoryError:
            sys.exit("Cannot confirm trial history. Keep the allocation quarantined.")
        except VerificationMismatch:
            if case == "changed_rows":
                sys.exit(82)
            raise
        except RestoreInterrupted as error:
            print(json.dumps(error.result), flush=True)
            sys.exit(1)
    elif action == "check" and case in guest_handoff.CASES:
        guest_handoff.request(root)
    elif action == "history":
        check_trial_history(root)
    elif action == "restart":
        runs = root / "runs"
        outcome = interrupted_result(interrupted_run(runs).name)
        assert outcome["restore_id"] == (root / "epoch").read_text()
        restart(runs)
        print(json.dumps(outcome))
    else:
        raise ValueError("Unknown action.")
