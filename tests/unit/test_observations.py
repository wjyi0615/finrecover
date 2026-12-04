import hashlib
import tracemalloc

import pytest

from finrecover.observations import TableDigest
from finrecover.process import OperationError


def test_canonical_int4_across_chunk_boundaries():
    digest = TableDigest({"a": False, "id": True}, "id")
    for byte in b"\\N\t-2147483648\n0\t2147483647\nCOUNT 2\n":
        digest.feed(bytes([byte]))
    encoded = bytes.fromhex("00 01 80000000 01 00000000 01 7fffffff")
    assert digest.finish() == {"row_count": 2, "sha256": hashlib.sha256(encoded).hexdigest()}


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"COUNT 1\n",
        b"COUNT 0",
        b"COUNT 0\nCOUNT 0\n",
        b"COUNT 0\n1\n",
        b"1\n",
        b"1\nCOUNT 2\n",
        b"1\n1\nCOUNT 2\n",
        b"2\n1\nCOUNT 2\n",
        b"1\t2\n",
        b"\\N\n",
        b"-2147483649\n",
        b"2147483648\n",
        b"\xff\n",
        b"private-canary\n",
        b"1" * 128,
    ],
)
def test_invalid_or_incomplete_copy(raw):
    digest = TableDigest({"id": True}, "id")
    with pytest.raises(OperationError) as error:
        digest.feed(raw)
        digest.finish()
    assert "private-canary" not in str(error.value)


def test_digest_memory_does_not_grow_with_rows():
    # A retained list of 100,000 Python ints alone would exceed this budget.
    tracemalloc.start()
    try:
        digest = TableDigest({"id": True}, "id")
        for first in range(0, 100000, 500):
            digest.feed(b"".join(f"{i}\n".encode() for i in range(first, first + 500)))
        digest.feed(b"COUNT 100000\n")
        assert digest.finish()["row_count"] == 100000
        assert tracemalloc.get_traced_memory()[1] < 1024 * 1024
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(("snapshot", "table"), [("unknown", "items"), ("A-B-1", "bad name")])
def test_sql_tokens_checked_before_execution(snapshot, table, tmp_path):
    from finrecover.observations import observe_tables

    with pytest.raises(OperationError, match="invalid PostgreSQL observations"):
        observe_tables(snapshot, {table: ("pk", "id", {"id": True})}, {}, tmp_path, 1, None)
