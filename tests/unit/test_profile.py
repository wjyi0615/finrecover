import json

import pytest

from finrecover.process import OperationError
from finrecover.profile import HEADER, ArchiveCheck, catalog

TABLE = ["items", "items_pkey", "id", [["id", True], ["stock", False]]]
SNAP = "00000003-00000001-1"


@pytest.mark.parametrize(
    "payload",
    [
        [],
        [SNAP, []],
        ["bad", [TABLE]],
        [SNAP, [TABLE, TABLE]],
        [SNAP, [["Items", "pk", "id", [["id", True]]]]],
        [SNAP, [["items", "pk", "id", [["id", 1]]]]],
        [SNAP, [["items", "pk", "id", [["id", False]]]]],
        [SNAP, [["items", "pk", "id", [["id", True], ["id", True]]]]],
        [SNAP, [["items", "pk", "missing", [["id", True]]]]],
    ],
)
def test_ambiguous_catalog(payload):
    with pytest.raises(OperationError):
        catalog(json.dumps([*payload, None]))


def rendering():
    return (
        "-- fixture\n\\restrict token\n"
        + "\n".join(HEADER)
        + """
CREATE TABLE public.items (
    id integer NOT NULL,
    stock integer
);
COPY public.items (id, stock) FROM stdin;
1\t\\N
2\t-2147483648
\\.
ALTER TABLE ONLY public.items
    ADD CONSTRAINT items_pkey PRIMARY KEY (id);
\\unrestrict token
"""
    ).encode()


def check(raw):
    _, tables, _ = catalog(json.dumps([SNAP, [TABLE], None]))
    parser = ArchiveCheck(tables)
    for offset in range(0, len(raw), 7):
        parser.feed(raw[offset : offset + 7])
    parser.finish()


def test_streamed_rendering():
    check(rendering())


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("stock integer", "stock integer DEFAULT 1"),
        ("id integer NOT NULL", "id integer"),
        ("PRIMARY KEY (id)", "PRIMARY KEY (stock)"),
        ("public.items", "public.other"),
        ("1\t\\N", "\\N\t1"),
        ("1\t\\N", "1\t2147483648"),
        ("1\t\\N", "1\t2\t3"),
        ("1\t\\N", "-- hidden"),
        ("1\t\\N", "1\tprivate-canary"),
        ("\\.", ""),
        ("\\unrestrict token", "\\unrestrict other"),
        ("\\unrestrict token", ""),
        ("CREATE TABLE", "SELECT 1;\nCREATE TABLE"),
        ("CREATE TABLE", "\\connect other\nCREATE TABLE"),
        ("-- fixture", "-- fixture\rSELECT 1;"),
    ],
)
def test_reject_unapproved_sql_or_data(before, after):
    with pytest.raises(OperationError) as error:
        check(rendering().replace(before.encode(), after.encode()))
    assert "private-canary" not in str(error.value)


@pytest.mark.parametrize("version", [b"15.19", b"16.1", b"15.20\nextra", b"unknown"])
def test_unsupported_tool_stops_before_capture(tmp_path, monkeypatch, version):
    from finrecover import profile
    from finrecover.backup import tool_environment

    def output(command, env, *args):
        assert command == ["psql", "--version"]
        assert "PGPASSWORD" not in env
        return b"psql (PostgreSQL) " + version + b"\n"

    monkeypatch.setattr(profile, "run_tool", output)
    env = {**tool_environment(tmp_path), "PGPASSWORD": "private-canary"}
    with pytest.raises(OperationError, match="object profile"):
        profile.checked_dump([], env, tmp_path, 1, None)


def test_stalled_catalog_is_reaped(tmp_path):
    import os
    from pathlib import Path

    from finrecover.process import ToolTimeout
    from finrecover.profile import capture_catalog

    client = tmp_path / "psql"
    client.write_text("#!/bin/sh\necho $$ > pid\nexec /bin/sleep 30\n")
    client.chmod(0o700)
    with client.open() as lock, pytest.raises(ToolTimeout):
        with capture_catalog({"PATH": str(tmp_path)}, tmp_path, 1, lock.fileno()):
            pytest.fail("stalled inspection accepted")
    with pytest.raises(ProcessLookupError):
        os.kill(int(Path(tmp_path, "pid").read_text()), 0)
