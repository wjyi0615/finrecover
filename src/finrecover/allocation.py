"""Closed PostgreSQL allocation qualification. No loader admission or restore authority."""

import hashlib
import json
import math
import os
import pwd
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from finrecover.artifact import strict_json
from finrecover.backup import private_directory, tool_environment
from finrecover.issuance import _read_policy, check_directory_chain, staged_archive
from finrecover.process import OperationError, run_tool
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
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        run.mkdir(mode=0o700)
        (run / "QUARANTINED").touch(mode=0o600, exist_ok=False)
        yield run
        # An exception or dead controller leaves the marker in place.
        require(os.path.samestat(os.fstat(fd), marker.lstat()))
        marker.unlink()
    finally:
        os.close(fd)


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
        require(seconds > 0)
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


def _host_binding(enrollment, service, selector):
    """Necessary checks for the closed Linux trial. They cannot attest host exclusivity."""
    require(sys.platform == "linux" and os.getuid() != 0)
    require({name for _, name in socket.if_nameindex()} == {"lo"})
    require(re.fullmatch("[a-z][a-z0-9_-]{0,62}", selector))
    check_directory_chain(enrollment)
    identity(enrollment, stat.S_ISDIR)
    path = enrollment / "host.json"
    identity(path, stat.S_ISREG)
    require(path.stat().st_nlink == 1 and 0 < path.stat().st_size <= 4096)
    host = strict_json(path.read_bytes())
    require(
        isinstance(host, dict)
        and host.keys()
        == {"environment", "service", "boot_id", "authority_uid", "loader_uid", "expires_at"}
    )
    require(host["environment"] == selector and host["service"] == service)
    require(host["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    require(type(host["authority_uid"]) is int and host["authority_uid"] == os.getuid())
    uid = host["loader_uid"]
    require(type(uid) is int and 0 < uid < 2**31 and uid != os.getuid())
    try:
        pwd.getpwuid(uid)
    except KeyError:
        raise OperationError("Unknown recovery OS identity.") from None
    require(type(host["expires_at"]) is int and time.time() < host["expires_at"])
    return host


def qualify_closed(service, snapshot, incoming, bundle, enrollment, root):
    """Consume one offline trial. Return only a stopped, quarantined observation."""
    selector = os.environ.get(service.recovery.target_env, "")
    policy = enrollment / "policy.json"
    host = _host_binding(enrollment, service.name, selector)
    initial = _read_policy(policy, service.name)
    with exclusive_epoch(root) as run:
        with staged_archive(service.name, snapshot, run, bundle, policy, incoming) as (
            archive,
            signed,
        ):
            require(archive.tell() == 0)
            require(_host_binding(enrollment, service.name, selector) == host)
            require(_read_policy(policy, service.name) == initial)
            with ClosedCluster(run, 120).started() as cluster:
                target = cluster.allocate(signed["source"]["system_id"])
        cluster.remaining()
        require(_host_binding(enrollment, service.name, selector) == host)
        require(_read_policy(policy, service.name) == initial)
        record = dict(
            epoch=run.name,
            host=host,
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
