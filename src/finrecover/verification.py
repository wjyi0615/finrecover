"""Compare an authenticated receipt with an already sealed PostgreSQL reader."""

import os
import selectors
import time
from pathlib import Path

from finrecover.observations import TableDigest, copy_query, expected_schema
from finrecover.process import OperationError, ToolTimeout
from finrecover.profile import read_catalog, response_chunks


class VerificationMismatch(OperationError):
    """The sealed database disagrees with authenticated expectations."""


def _send(reader, script, deadline):
    # The authority owns this idle psql session. Bound writes even if it stalls.
    fd = reader.stdin.fileno()
    with selectors.DefaultSelector() as ready:
        ready.register(fd, selectors.EVENT_WRITE)
        while script:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not ready.select(remaining):
                raise ToolTimeout("Verification timed out.")
            try:
                written = os.write(fd, script[:512])
            except BrokenPipeError:
                raise OperationError("Verification reader disconnected.") from None
            script = script[written:]


def verify_tables(reader, database_oid, expected, deadline):
    """Leave the original transaction open for the authority's final seal check."""
    tables = verify_schema(reader, database_oid, expected, deadline)
    verify_rows(reader, tables, expected, deadline)


def verify_schema(reader, database_oid, expected, deadline):
    schema = expected_schema(expected)
    script = Path(__file__).with_name("profile.sql").read_bytes()
    _send(reader, b"\\set sealed_reader true\n" + script, deadline)
    _, tables, _ = read_catalog(reader, deadline, sealed_oid=database_oid)
    if tables != schema or any(
        list(fields) != list(schema[name][2]) for name, (_, _, fields) in tables.items()
    ):
        raise VerificationMismatch("Restored schema differs from the signed profile.")
    return tables


def verify_rows(reader, tables, expected, deadline):
    matched = {}
    for name, (_, key, fields) in tables.items():
        digest = TableDigest(fields, key)
        _send(reader, copy_query(name, key, fields).encode("ascii") + b"\\echo END\n", deadline)
        for chunk in response_chunks(reader, deadline):
            digest.feed(chunk)
        observed = digest.finish()
        signed = expected[f"public.{name}"]
        if any(signed[field] != value for field, value in observed.items()):
            raise VerificationMismatch("Restored data differs from the signed profile.")
        matched[f"public.{name}"] = observed
    return matched
