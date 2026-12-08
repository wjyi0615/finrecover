"""Narrow PostgreSQL 15 capture checks. A match grants no restore authority."""

import json
import os
import re
import selectors
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

from finrecover.observations import IDENTIFIER, SNAPSHOT, observe_tables, parse_row, valid_source
from finrecover.process import OperationError, ToolTimeout, run_tool

ERROR = "Cannot establish the PostgreSQL 15 recovery object profile."
MAX_METADATA = 1024 * 1024


def require(condition):
    if not condition:
        raise OperationError(ERROR)


def identifier(value):
    require(isinstance(value, str) and IDENTIFIER.fullmatch(value))
    return value


def catalog(raw, *, sealed_oid=None):
    try:
        payload = json.loads(raw)
        require(isinstance(payload, list))
        snapshot, rows, source = payload
        if sealed_oid is None:
            require(isinstance(snapshot, str) and SNAPSHOT.fullmatch(snapshot))
        else:
            require(snapshot is None and type(source) is int and source == sealed_oid)
        require(isinstance(rows, list) and rows)
        tables = {}
        for row in rows:
            require(isinstance(row, list))
            name, constraint, key, columns = row
            require(identifier(name) not in tables and isinstance(columns, list))
            fields = {}
            for pair in columns:
                require(isinstance(pair, list))
                column, required = pair
                require(identifier(column) not in fields and type(required) is bool)
                fields[column] = required
            require(fields.get(identifier(key)))
            tables[name] = (identifier(constraint), key, fields)
        return snapshot, tables, source
    except (ValueError, TypeError, RecursionError):
        raise OperationError(ERROR) from None


def response_chunks(process, deadline):
    """Read one psql response. Neither catalog JSON nor integer COPY ends in END."""
    tail = b""
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise ToolTimeout("Profile inspection timed out.")
            chunk = os.read(process.stdout.fileno(), 65536)
            require(chunk)
            data = tail + chunk
            if data.endswith(b"END\n"):
                yield data[:-4]
                return
            yield data[:-4]
            tail = data[-4:]


def read_catalog(process, deadline, *, sealed_oid=None):
    data = bytearray()
    for chunk in response_chunks(process, deadline):
        require(len(data) + len(chunk) <= MAX_METADATA)
        data.extend(chunk)
    return catalog(data, sealed_oid=sealed_oid)


@contextmanager
def capture_catalog(env, work, timeout, lock_fd, *, capture_identity=False):
    # The second input keeps the transaction alive until the dump has exited.
    script = Path(__file__).with_name("profile.sql")
    with subprocess.Popen(
        [
            "psql",
            "-XqAtw",
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            "sealed_reader=false",
            "-v",
            f"capture_identity={int(capture_identity)}",
            "-f",
            str(script),
            "-f",
            "-",
        ],
        cwd=work,
        env={
            **env,
            "PGOPTIONS": f"-c search_path=pg_catalog -c statement_timeout={int(timeout * 1000)}",
        },
        pass_fds=(lock_fd,),
        start_new_session=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as process:
        try:
            yield read_catalog(process, time.monotonic() + timeout)
            output, _ = process.communicate(b"SELECT 1; ROLLBACK;\n", timeout=timeout)
            require(process.returncode == 0 and output == b"1\n")
        except subprocess.TimeoutExpired:
            raise ToolTimeout("Profile inspection timed out.") from None
        finally:
            if process.poll() is None:
                process.kill()


HEADER = """SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;
SET default_tablespace = '';
SET default_table_access_method = heap;""".splitlines()


class ArchiveCheck:
    """Consume only the exact PG15 rendering and integer COPY records. Never execute SQL."""

    def __init__(self, tables):
        self.blocks = {}
        self.counts = {}
        self.phase = 0
        for name, (constraint, key, fields) in tables.items():
            columns = [
                f"    {col} integer" + (" NOT NULL" if required else "")
                for col, required in fields.items()
            ]
            self.blocks[f"CREATE TABLE public.{name} ("] = (
                ",\n".join(columns).splitlines() + [");"],
                None,
            )
            self.blocks[f"COPY public.{name} ({', '.join(fields)}) FROM stdin;"] = (
                [],
                (name, list(fields.values())),
            )
            self.blocks[f"ALTER TABLE ONLY public.{name}"] = (
                [f"    ADD CONSTRAINT {constraint} PRIMARY KEY ({key});"],
                None,
            )
        self.pending = []
        self.copy = None
        self.token = None
        self.done = False
        self.tail = b""

    def feed(self, chunk):
        lines = (self.tail + chunk).split(b"\n")
        self.tail = lines.pop()
        require(len(self.tail) <= MAX_METADATA)
        for line in lines:
            try:
                self.line(line.decode("ascii"))
            except UnicodeError:
                raise OperationError(ERROR) from None

    def line(self, line):
        if self.copy is not None:
            if line == r"\.":
                self.copy = None
                return
            try:
                name, required = self.copy
                parse_row(line, required)
                self.counts["public." + name] += 1
            except OperationError:
                raise OperationError(ERROR) from None
            return
        require("\r" not in line and "\0" not in line)
        if not line or line.startswith("--"):
            return
        require(not self.done)
        if self.token is None:
            require(re.fullmatch(r"\\restrict [a-zA-Z0-9]+", line))
            self.token = line.split()[1]
            self.pending = HEADER.copy()
        elif self.pending:
            require(line == self.pending.pop(0))
        elif self.blocks:
            require(line in self.blocks)
            phase = {"CREATE": 0, "COPY": 1, "ALTER": 2}[line.split()[0]]
            require(phase >= self.phase)
            self.phase = phase
            self.pending, self.copy = self.blocks.pop(line)
            if self.copy is not None:
                self.counts["public." + self.copy[0]] = 0
        else:
            require(line == r"\unrestrict " + self.token)
            self.done = True

    def finish(self):
        require(self.done and not self.tail)


def _local_env(env):
    return {key: env[key] for key in ("PATH", "LANG", "LC_ALL", "HOME", "TMPDIR")}


def _check_tool(tool, env, work, timeout, lock_fd):
    version = run_tool(
        [tool, "--version"], _local_env(env), work, timeout, "profile tool version", lock_fd
    )
    match = re.fullmatch(tool.encode() + rb" \(PostgreSQL\) 15\.(\d{1,4})(?: [^\r\n]+)?\n", version)
    require(match and int(match[1]) >= 20)


def checked_dump(command, env, work, timeout, lock_fd, *, capture_evidence=False):
    for tool in ("psql", "pg_dump", "pg_restore"):
        _check_tool(tool, env, work, timeout, lock_fd)
    observations = None
    with capture_catalog(env, work, timeout, lock_fd, capture_identity=capture_evidence) as (
        snapshot,
        tables,
        source,
    ):
        if capture_evidence:
            require(valid_source(source) and source["database_name"] == env["PGDATABASE"])
            observations = {
                "source": source,
                "expected": observe_tables(snapshot, tables, env, work, timeout, lock_fd),
            }
        run_tool([*command, "--snapshot", snapshot], env, work, timeout, "pg_dump", lock_fd)
    inspect_archive(tables, env, work, timeout, lock_fd)
    return observations


def inspect_archive(tables, env, work, timeout, lock_fd, *, archive=None):
    if archive is not None:
        # A separate reader may have different tools from the capture host.
        _check_tool("pg_restore", env, work, timeout, lock_fd)
    check = ArchiveCheck(tables)
    # Render locally without a database connection or source credentials.
    run_tool(
        ["pg_restore", "--no-owner", "--file=-"] + (["database.dump"] if archive is None else []),
        _local_env(env),
        work,
        timeout,
        "archive profile inspection",
        lock_fd,
        stdin_file=archive,
        stdout_chunk=check.feed,
    )
    check.finish()
    return check.counts
