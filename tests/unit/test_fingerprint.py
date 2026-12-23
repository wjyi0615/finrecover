import copy
import json
import os
import sys

import pytest

from finrecover.artifact import read_manifest
from finrecover.fingerprint import METHOD, capture, valid_fingerprint
from finrecover.process import OperationError
from finrecover.recheck import compare, read_contents

GOOD = {
    "method": METHOD,
    "server_version_num": 160004,
    "encoding": "UTF8",
    "large_objects": 0,
    "extensions": ["plpgsql"],
    "tables": [["public", "a", 2, "-57"], ["public", "b", 0, "0"]],
    "schema": {"relations": [2, "a" * 64]},
}


@pytest.mark.parametrize(
    "field,value",
    [
        ("method", "other"),
        ("server_version_num", True),
        ("large_objects", -1),
        ("extensions", [1]),
        ("tables", [["public", "a", 1, "1"], ["public", "a", 1, "1"]]),
        ("tables", [["public", "a", "1", "1"]]),
        ("tables", [["public", "a", 1, "1; DROP"]]),
        ("schema", {"unknown": [1, "a" * 64]}),
        ("schema", {"relations": [1, "short"]}),
        ("extra", 1),
    ],
)
def test_malformed_records_are_rejected(field, value):
    assert valid_fingerprint(GOOD)
    assert not valid_fingerprint({**GOOD, field: value})


def test_manifest_versions():
    manifest = dict(
        format_version=1,
        service="svc",
        run_id="c" * 32,
        archive_bytes=5,
        archive_sha256="a" * 64,
        recovery_point=None,
        started_at="2026-01-01T00:00:00Z",
        dump_completed_at="2026-01-01T00:00:01Z",
    )

    def read(value):
        return read_manifest(json.dumps(value).encode(), "svc", "c" * 32, 5)

    assert read(manifest) == ("a" * 64, None)
    assert read({**manifest, "format_version": 2, "fingerprint": GOOD}) == ("a" * 64, GOOD)
    for bad in (
        {**manifest, "fingerprint": GOOD},
        {**manifest, "format_version": 2},
        {**manifest, "format_version": 2, "fingerprint": {}},
        {**manifest, "format_version": 3, "fingerprint": GOOD},
    ):
        with pytest.raises(OperationError):
            read(bad)


def test_compare_names_each_difference():
    assert compare(GOOD, copy.deepcopy(GOOD)) == []
    other = copy.deepcopy(GOOD)
    other["tables"] = [["public", "a", 2, "9"], ["public", "c", 1, "1"]]
    other["schema"] = {}
    other["encoding"] = "LATIN1"
    assert compare(GOOD, other) == [
        "table public.a: row contents differ",
        "table public.b: missing after restore",
        "table public.c: not present in the backup record",
        "schema relations: differ",
        "encoding: differ",
    ]


def test_contents_use_the_newer_version():
    listing = b"""; Archive created at 2026-12-23
;     Dumped from database version: 15.20 (Debian)
;     Dumped by pg_dump version: 17.2
2; 3079 16385 EXTENSION - pgcrypto
3; 0 0 COMMENT - EXTENSION pgcrypto
9; 3256 1 POLICY public t only_mine owner
"""
    assert read_contents(listing) == (17, {"pgcrypto"}, True)
    with pytest.raises(OperationError):
        read_contents(b"; nothing useful")


@pytest.mark.parametrize(
    "script", ["pass", "print('not json'); print('END')", "import time; time.sleep(30)"]
)
def test_unusable_client_yields_nothing_and_is_reaped(tmp_path, script):
    with (tmp_path / "lock").open("w") as lock:
        command = [sys.executable, "-c", script]
        with capture(dict(os.environ), tmp_path, 1, lock.fileno(), command) as captured:
            assert captured is None
        with capture({}, tmp_path, 1, lock.fileno(), ["/nonexistent"]) as captured:
            assert captured is None
