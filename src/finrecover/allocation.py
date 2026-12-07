"""Closed PostgreSQL allocation qualification. No loader admission or restore authority."""

import hashlib
import json
import math
import os
import pwd
import re
import signal
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from finrecover.backup import private_directory, tool_environment
from finrecover.enrollment import STATE, authority_check, worker_check
from finrecover.issuance import authenticated_copy, check_directory_chain
from finrecover.process import OperationError, ToolTimeout, run_tool
from finrecover.profile import _check_tool


def require(ok):
    if not ok:
        raise OperationError(
            "Closed allocation could not be established. Keep the run quarantined."
        )


def identity(path, kind):
    info = path.lstat()
    require(kind(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)
    return info.st_dev, info.st_ino


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def exclusive_epoch(root):
    """Serialize the local authority. Never adopt an old cluster, even after a crash."""
    check_directory_chain(root.parent)
    private_directory(root)
    run = root / uuid.uuid4().hex
    marker = root / "active"
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise OperationError(
            "Active or interrupted allocation requires authority review."
        ) from None
    try:
        require(os.write(fd, run.name.encode()) == len(run.name))
        os.fsync(fd)
        _sync_directory(root)
        run.mkdir(mode=0o700)
        (run / "QUARANTINED").touch(mode=0o600, exist_ok=False)
        yield run
        # An exception or dead controller leaves the marker in place.
        require(os.path.samestat(os.fstat(fd), marker.lstat()))
        marker.unlink()
    finally:
        os.close(fd)


def _match_private(path, expected):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        require(info.st_uid == os.getuid() and not info.st_mode & 0o077)
        require(stream.read(len(expected) + 1) == expected)
        require(os.path.samestat(info, path.lstat()))


def _attempt_reference(run, target, binding, signed):
    # Inputs come from allocate(), authority_check() and authenticated_copy().
    # Only the live authority holds the original evidence and the sealed reader.
    check_directory_chain(run.parent.parent)
    identity(run.parent, stat.S_ISDIR)
    identity(run, stat.S_ISDIR)
    _match_private(run.parent / "active", run.name.encode())
    _match_private(run / "QUARANTINED", b"")
    require(re.fullmatch("[a-f0-9]{32}", run.name))
    require(target["database_name"] == "drill_" + run.name)
    require(target["loader"] == "loader_" + run.name)
    require(re.fullmatch("[a-z][a-z0-9_-]{0,62}", signed["service"]))
    for digest in (binding, signed["snapshot_id"], signed["archive_sha256"]):
        require(re.fullmatch("[a-f0-9]{64}", digest))
    evidence = json.dumps([run.name, binding, target, signed], sort_keys=True).encode()
    return json.dumps(
        dict(
            service=signed["service"],
            restore_id=run.name,
            snapshot_id=signed["snapshot_id"],
            binding=hashlib.sha256(evidence).hexdigest(),
        ),
        sort_keys=True,
    ).encode()


def reserve_attempt(run, target, binding, signed):
    """Record intent once in the private epoch before opening loader access."""
    try:
        ticket = _attempt_reference(run, target, binding, signed)
        fd = os.open(run / "attempt.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(ticket)
            stream.flush()
            os.fsync(fd)
        # Persist the record, epoch and possibly newly created runs directory.
        for directory in (run, run.parent, run.parent.parent.resolve(strict=True)):
            _sync_directory(directory)
        return ticket
    except OSError:
        # Leave partial state and the active marker for quarantine.
        raise OperationError("Cannot reserve restore attempt. Keep it quarantined.") from None


def check_attempt(ticket, run, target, binding, signed):
    """Compare with the original live reference. Never adopt a saved attempt."""
    try:
        require(ticket == _attempt_reference(run, target, binding, signed))
        _match_private(run / "attempt.json", ticket)
    except OSError:
        raise OperationError("Cannot confirm restore attempt. Keep it quarantined.") from None


class WorkerUnconfirmed(OperationError):
    """The worker may have committed without delivering a usable result."""


def receive_duration(channel, archive_sha256):
    """Accept one bounded worker acknowledgement for the exact archive."""
    try:
        # Read one extra byte so an oversized seqpacket cannot pass by truncation.
        ack = channel.recv(64 + 1 + 19 + 1)
    except ConnectionError:
        raise WorkerUnconfirmed("Worker disconnected.") from None
    return restore_duration(ack, archive_sha256)


def restore_duration(ack, archive_sha256):
    match = re.fullmatch(rb"([a-f0-9]{64}) ([1-9][0-9]{0,18})", ack)
    if match is None or match[1] != archive_sha256.encode("ascii"):
        raise WorkerUnconfirmed("Missing or invalid worker acknowledgement.")
    return int(match[2])


def sealed_result(ticket, run, target, binding, signed, started_ns, database_ns):
    """Called by the live authority only after it confirms the read-only seal."""
    check_attempt(ticket, run, target, binding, signed)
    total_ns = time.monotonic_ns() - started_ns
    require(type(database_ns) is int and 0 < database_ns <= total_ns)
    return {
        **json.loads(ticket),
        "status": "restored_pending_verification",
        "database_restore_ns": database_ns,
        "restore_total_ns": total_ns,
    }


def interrupted_result(restore_id):
    """Report only the quarantined epoch when completion cannot be confirmed."""
    require(re.fullmatch("[a-f0-9]{32}", restore_id))
    return {
        "restore_id": restore_id,
        "status": "indeterminate",
        "database_restore_ns": None,
        "restore_total_ns": None,
    }


class RestoreInterrupted(OperationError):
    def __init__(self, result):
        super().__init__("Restore interrupted. Keep the allocation quarantined.")
        self.result = result


@contextmanager
def restore_attempt(root):
    """Only this live epoch can establish that loader admission never began."""
    admission_started = False

    def begin_admission():
        nonlocal admission_started
        require(not admission_started)
        admission_started = True

    with exclusive_epoch(root) as run:
        try:
            yield run, begin_admission
        except WorkerUnconfirmed:
            result = interrupted_result(run.name)
            result["failure_code"] = "worker_unconfirmed"
            raise RestoreInterrupted(result) from None
        except (KeyboardInterrupt, TimeoutError, subprocess.TimeoutExpired, ToolTimeout) as error:
            result = interrupted_result(run.name)
            result["failure_code"] = (
                "cancelled" if isinstance(error, KeyboardInterrupt) else "timeout"
            )
            if not admission_started:
                result["status"] = "failed"
            # Propagate through exclusive_epoch so its active marker survives.
            raise RestoreInterrupted(result) from None


class ClosedCluster:
    """Own only the foreground postmaster started in a new private epoch."""

    def __init__(self, run, lifetime):
        self.run = run
        require(math.isfinite(lifetime) and 0 < lifetime <= 300)
        self.deadline = time.monotonic() + lifetime
        self.data = run / "data"
        self.socket = run / "s"
        self.endpoint = self.socket / ".s.PGSQL.5432"
        self.database = "drill_" + run.name
        self.loader = "loader_" + run.name
        self.owner = "owner_" + run.name
        self.user = pwd.getpwuid(os.getuid()).pw_name
        require(
            re.fullmatch("[a-f0-9]{32}", run.name) and re.fullmatch("[a-z_][a-z0-9_-]*", self.user)
        )
        self.env = {
            **tool_environment(run),
            "PGHOST": str(self.socket),
            "PGPORT": "5432",
            "PGUSER": self.user,
            "PGCONNECT_TIMEOUT": "3",
            "PGPASSFILE": os.devnull,
            "PGSERVICEFILE": os.devnull,
            "PGOPTIONS": "-c search_path=pg_catalog",
        }
        self.server = None
        self.consumed = False

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise ToolTimeout("Allocation deadline expired. Keep the run quarantined.")
        return min(seconds, 30)

    def route(self):
        require(self.server.poll() is None)
        pid = (self.data / "postmaster.pid").read_text().splitlines()
        require(pid and pid[0] == str(self.server.pid))
        return (
            identity(self.run, stat.S_ISDIR),
            identity(self.data, stat.S_ISDIR),
            identity(self.socket, stat.S_ISDIR),
            identity(self.endpoint, stat.S_ISSOCK),
        )

    @contextmanager
    def started(self):
        require(os.getuid() != 0 and self.server is None)
        require(self.run.is_absolute() and len(os.fsencode(self.endpoint)) < 103)
        require(re.fullmatch(r"[/A-Za-z0-9_.-]+", str(self.run)))
        identity(self.run, stat.S_ISDIR)
        self.socket.mkdir(mode=0o700)
        for tool in ("initdb", "postgres", "psql"):
            _check_tool(tool, self.env, self.run, self.remaining(), None)
        run_tool(
            [
                "initdb",
                "-D",
                str(self.data),
                "--no-locale",
                "-E",
                "UTF8",
                "--auth-local=reject",
                "--auth-host=reject",
            ],
            self.env,
            self.run,
            self.remaining(),
            "private initdb",
        )
        # The on-disk default rejects every connection on ordinary restart.
        with (self.data / "postgresql.conf").open("a") as stream:
            stream.write(
                f"\nlisten_addresses = ''\nunix_socket_directories = '{self.socket}'\n"
                "unix_socket_permissions = 0700\n"
            )
        bootstrap = self.run / "bootstrap.hba"
        bootstrap.touch(mode=0o600, exist_ok=False)
        bootstrap.write_text(
            f'local postgres,{self.database} "{self.user}" peer\nlocal all all reject\n'
        )
        self.server = subprocess.Popen(
            ["postgres", "-D", str(self.data), "-c", f"hba_file={bootstrap}"],
            env=self.env,
            cwd=self.run,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            while True:
                require(self.server.poll() is None)
                self.remaining()
                pid = self.data / "postmaster.pid"
                if pid.exists() and pid.read_text().rstrip().endswith("ready"):
                    break
                time.sleep(0.05)
            # Loaded peer rules remain in memory. A restart with the same
            # options now fails, and a normal restart uses reject-only HBA.
            bootstrap.unlink()
            self.pinned = self.route()
            yield self
            require(self.server.poll() is None and self.route() == self.pinned)
        finally:
            # Signal only our child, never a PID read from a replaceable path.
            if self.server.poll() is None:
                self.server.send_signal(signal.SIGINT)
            try:
                self.server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait(timeout=5)
                raise OperationError(
                    "Allocation shutdown was uncertain. Keep quarantine."
                ) from None
        require(self.server.returncode == 0)

    def sql(self, statement, database="postgres"):
        require(database in ("postgres", self.database))
        require(self.route() == self.pinned)
        raw = run_tool(
            [
                "psql",
                "-XqAtw",
                "-v",
                "ON_ERROR_STOP=1",
                "-d",
                f"dbname={database} requirepeer={self.user}",
                "-c",
                statement,
            ],
            self.env,
            self.run,
            self.remaining(),
            "closed bootstrap",
        )
        require(self.route() == self.pinned)
        self.remaining()
        return raw.strip()

    def live(self, source_id):
        row = json.loads(
            self.sql("""SELECT json_build_array(system_identifier::text,
            current_setting('data_directory'),current_setting('unix_socket_directories'),
            current_setting('listen_addresses'),inet_server_addr(),current_user,
            pg_postmaster_start_time(),current_setting('server_version_num')::int,
            (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend'
             AND pid<>pg_backend_pid())) FROM pg_control_system()""")
        )
        system, data, route, listen, address, user, start, version, others = row
        require(
            isinstance(source_id, str)
            and re.fullmatch("[1-9][0-9]{0,19}", source_id)
            and int(source_id) < 2**64
            and system != source_id
        )
        require(Path(data).samefile(self.data) and route == str(self.socket) and listen == "")
        require(
            address is None and user == self.user and 150020 <= version < 160000 and others == 0
        )
        return system, start

    def pristine(self, database):
        # Compare the bootstrap catalogs in the same fresh cluster. Also reject
        # post-bootstrap objects even if both databases happened to contain them.
        catalogs = (
            "pg_namespace",
            "pg_class",
            "pg_proc",
            "pg_type",
            "pg_extension",
            "pg_constraint",
            "pg_rewrite",
            "pg_trigger",
            "pg_policy",
            "pg_collation",
            "pg_operator",
            "pg_default_acl",
            "pg_event_trigger",
            "pg_publication",
            "pg_foreign_server",
        )
        parts = [f"(SELECT count(*) FROM {name} WHERE oid>=16384)" for name in catalogs]
        parts += [
            "(SELECT count(*) FROM pg_largeobject_metadata)",
            "(SELECT count(*) FROM pg_depend WHERE objid>=16384 OR refobjid>=16384)",
        ]
        require(
            json.loads(self.sql("SELECT json_build_array(" + ",".join(parts) + ")", database))
            == [0] * len(parts)
        )
        return self.sql(
            """SELECT json_build_array(
            (SELECT json_agg(nspname ORDER BY oid) FROM pg_namespace),
            (SELECT json_agg(extname ORDER BY oid) FROM pg_extension),
            (SELECT count(*) FROM pg_class),(SELECT count(*) FROM pg_proc),
            (SELECT count(*) FROM pg_type))""",
            database,
        )

    def allocate(self, source_id):
        require(not self.consumed)
        self.consumed = True
        before = self.live(source_id)
        baseline = self.pristine("postgres")
        self.sql(f"CREATE ROLE {self.owner} NOLOGIN; CREATE ROLE {self.loader} NOLOGIN")
        db = self.database
        self.sql(
            f"CREATE DATABASE {db} OWNER {self.owner} TEMPLATE template0 "
            "ALLOW_CONNECTIONS false CONNECTION LIMIT 0"
        )
        self.sql(f"REVOKE ALL ON DATABASE {db} FROM PUBLIC")
        oid = self.sql(f"SELECT oid FROM pg_database WHERE datname='{db}' AND NOT datallowconn")
        require(oid.isdigit())
        # The private peer-only bootstrap is the sole possible client. No worker
        # receives LOGIN, CONNECT, a password or a route, even during inspection.
        self.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS true")
        try:
            require(self.pristine(db) == baseline)
        finally:
            self.sql(f"ALTER DATABASE {db} ALLOW_CONNECTIONS false")
        require(self.live(source_id) == before)
        loader_oid = self.sql(f"""SELECT r.oid FROM pg_database d, pg_roles r, pg_roles owner_role
            WHERE d.oid={int(oid)} AND d.datname='{db}' AND NOT d.datallowconn
            AND d.datconnlimit=0 AND d.datdba='{self.owner}'::regrole
            AND owner_role.oid=d.datdba AND NOT owner_role.rolcanlogin
            AND r.rolname='{self.loader}' AND NOT (r.rolcanlogin OR r.rolsuper OR r.rolcreatedb
                OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls)
            AND NOT has_database_privilege(r.oid,d.oid,'CONNECT')
            AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid)
            AND NOT EXISTS (SELECT FROM pg_stat_activity WHERE datid=d.oid)""")
        require(loader_oid.isdigit())
        return dict(
            system_id=before[0],
            started=before[1],
            database_oid=int(oid),
            database_name=db,
            loader=self.loader,
            loader_oid=int(loader_oid),
            postmaster_pid=self.server.pid,
            route=self.pinned,
        )


def qualify_closed(service, snapshot, incoming, bundle):
    """Observe a stopped allocation. No record can authorize a restore."""
    selector = os.environ.get(service.recovery.target_env, "")
    host, policy, binding = authority_check(service.name, selector)
    identity(STATE, stat.S_ISDIR)
    with exclusive_epoch(STATE / "runs") as run:
        with authenticated_copy(service.name, snapshot, run, bundle, policy, incoming) as (
            archive,
            signed,
            _,
        ):
            require(authority_check(service.name, selector)[2] == binding)
            with ClosedCluster(run, 120).started() as cluster:
                target = cluster.allocate(signed["source"]["system_id"])
                worker_check(archive, signed, binding, selector, host["worker"])
                require(
                    cluster.live(signed["source"]["system_id"])
                    == (target["system_id"], target["started"])
                )
        cluster.remaining()
        require(authority_check(service.name, selector)[2] == binding)
        record = dict(
            epoch=run.name,
            enrollment_sha256=binding,
            authority=host["authority"],
            worker=host["worker"],
            target=target,
            service=service.name,
            snapshot_id=snapshot,
            run_id=signed["run_id"],
            source=signed["source"],
            archive_sha256=signed["archive_sha256"],
            bundle_sha256=hashlib.sha256(bundle).hexdigest(),
            disposition="stopped_quarantined",
            recovery_authorized=False,
        )
        path = run / "closed.json"
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps(record, sort_keys=True))
        return record
