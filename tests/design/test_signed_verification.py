"""Real PG15 mismatch checks on private synthetic clusters only."""

import hashlib
import os
import selectors
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import pytest
from probe_recovery import disposable_clusters, sql

from finrecover.process import OperationError, ToolTimeout
from finrecover.verification import VerificationMismatch, verify_tables

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_RESTORE_PROBE") != "1",
        reason="requires private disposable PostgreSQL tools",
    ),
]


@pytest.fixture(scope="module")
def admin():
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp, ExitStack() as stack:
        _, _, target = disposable_clusters(Path(tmp), stack)
        sql(target, "CREATE ROLE verifier LOGIN")
        yield target


def expectations():
    return {
        "public.stock": {
            "columns": [
                {"name": "qty", "type": "int4", "nullable": True},
                {"name": "sku", "type": "int4", "nullable": False},
            ],
            "primary_key": {"name": "stock_pkey", "column": "sku"},
            "row_count": 2,
            "sha256": hashlib.sha256(
                bytes.fromhex("00 01 ffffffff 01 00000004 01 00000002")
            ).hexdigest(),
        }
    }


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "large match",
        "missing expectation",
        "extra expectation",
        "wrong count",
        "column order",
        "nullability",
        "expired",
        "wrong database",
        "open admission",
        "read committed",
        "UPDATE stock SET qty=5 WHERE sku=2",
        "DELETE FROM stock WHERE sku=2",
        "ALTER TABLE stock RENAME COLUMN qty TO amount",
        "ALTER TABLE stock ALTER COLUMN qty TYPE bigint",
        "UPDATE stock SET qty=0; ALTER TABLE stock ALTER COLUMN qty SET NOT NULL",
        "ALTER TABLE stock RENAME CONSTRAINT stock_pkey TO another",
        "ALTER TABLE stock DROP CONSTRAINT stock_pkey",
        "ALTER TABLE stock ADD COLUMN extra int",
        "CREATE VIEW unexpected AS SELECT * FROM stock",
        "CREATE TABLE extra(id int PRIMARY KEY); GRANT SELECT ON extra TO verifier",
        "GRANT UPDATE ON stock TO verifier",
    ],
)
def test_signed_comparison(admin, fault):
    db = "trial_" + uuid4().hex
    sql(admin, f"CREATE DATABASE {db} TEMPLATE template0 ENCODING 'UTF8'")
    target = {**admin, "PGDATABASE": db}
    sql(
        target,
        "CREATE TABLE stock(qty int, sku int PRIMARY KEY); "
        "INSERT INTO stock VALUES (4,2),(NULL,-1); GRANT SELECT ON stock TO verifier",
    )
    oid = int(sql(admin, f"SELECT oid FROM pg_database WHERE datname='{db}'"))
    expected = expectations()
    isolation = "REPEATABLE READ"
    if fault == "large match":
        sql(target, "INSERT INTO stock SELECT NULL,i FROM generate_series(3,20002) i")
        digest = hashlib.sha256(bytes.fromhex("00 01 ffffffff 01 00000004 01 00000002"))
        for i in range(3, 20003):
            digest.update(b"\x00\x01" + i.to_bytes(4, "big"))
        expected["public.stock"].update(row_count=20002, sha256=digest.hexdigest())
    elif fault == "missing expectation":
        expected.clear()
    elif fault == "extra expectation":
        expected["public.extra"] = expected["public.stock"]
    elif fault == "wrong count":
        expected["public.stock"]["row_count"] += 1
    elif fault == "column order":
        expected["public.stock"]["columns"].reverse()
    elif fault == "nullability":
        expected["public.stock"]["columns"][0]["nullable"] = False
    elif fault == "wrong database":
        oid += 1
    elif fault == "read committed":
        isolation = "READ COMMITTED"
    elif fault and fault not in ("open admission", "expired"):
        sql(target, fault)
    with subprocess.Popen(
        ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1"],
        env={**target, "PGUSER": "verifier"},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as reader:
        try:
            begin = f"BEGIN ISOLATION LEVEL {isolation} READ ONLY; SHOW transaction_read_only;\n"
            reader.stdin.write(begin.encode())
            reader.stdin.flush()
            with selectors.DefaultSelector() as ready:
                ready.register(reader.stdout, selectors.EVENT_READ)
                assert ready.select(5) and reader.stdout.readline() == b"on\n"
            if fault != "open admission":
                sql(admin, f"ALTER DATABASE {db} ALLOW_CONNECTIONS false")
            deadline = time.monotonic() + 5
            if fault == "expired":
                with pytest.raises(ToolTimeout):
                    verify_tables(reader, oid, expected, time.monotonic() - 1)
            elif fault and fault != "large match":
                mismatch = fault in (
                    "wrong count",
                    "column order",
                    "nullability",
                    "extra expectation",
                ) or fault.startswith(("UPDATE stock SET qty=5", "DELETE"))
                with pytest.raises(VerificationMismatch if mismatch else OperationError) as caught:
                    verify_tables(reader, oid, expected, deadline)
                assert not isinstance(caught.value, ToolTimeout)
            else:
                verify_tables(reader, oid, expected, deadline)
                assert (
                    reader.communicate(b"SHOW transaction_read_only; COMMIT;\n", timeout=3)[0]
                    == b"on\n"
                )
                assert reader.returncode == 0
        finally:
            if reader.poll() is None:
                reader.kill()
