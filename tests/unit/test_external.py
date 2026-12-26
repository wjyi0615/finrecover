import gzip
import io
import json
import os
import tarfile

import pytest
from typer.testing import CliRunner

from finrecover import cli
from finrecover.config import ConfigError
from finrecover.external import (
    CUSTOM,
    PLAIN,
    TAR,
    DamagedDump,
    RowCounter,
    UncountableDump,
    check_tar,
    choose_snapshot,
    compare_counts,
    copy_local,
    decompress,
    detect_format,
    plain_contents,
    restic_environment,
    table_key,
)
from finrecover.process import OperationError

A, B = "a" * 64, "b" * 64
SNAPSHOTS = [
    {"id": A, "time": "2026-12-25T01:00:00Z", "paths": ["/shop.dump"]},
    {"id": B, "time": "2026-12-26T01:00:00Z", "paths": ["/var/backups"]},
]


def test_newest_snapshot_that_holds_the_file_is_chosen():
    assert choose_snapshot(SNAPSHOTS, None, "/shop.dump")["snapshot_id"] == A
    assert choose_snapshot(SNAPSHOTS, None, "/var/backups/db/x.sql")["snapshot_id"] == B
    with pytest.raises(OperationError):
        choose_snapshot(SNAPSHOTS, None, "/var/backupsX/x.sql")
    assert choose_snapshot(SNAPSHOTS, "bbbbbbbb", "/anything")["snapshot_id"] == B
    with pytest.raises(ConfigError):
        choose_snapshot(SNAPSHOTS, "latest", "/shop.dump")


def test_newest_snapshot_is_chosen_across_time_zones():
    seoul = {"id": A, "time": "2026-12-26T10:00:00.123456789+09:00", "paths": ["/shop.dump"]}
    later = {"id": B, "time": "2026-12-26T02:00:00Z", "paths": ["/shop.dump"]}
    for records in ([seoul, later], [later, seoul]):
        assert choose_snapshot(records, None, "/shop.dump")["snapshot_id"] == B
    for bad in ("yesterday", "2026-12-26T02:00:00"):
        with pytest.raises(OperationError):
            choose_snapshot([seoul, {**later, "time": bad}], None, "/shop.dump")


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("public.orders", ("public", "orders")),
        ('billing."Invoice Lines"', ("billing", "Invoice Lines")),
        ('"we""ird".t', ('we"ird', "t")),
    ],
)
def test_reads_quoted_table_names(name, key):
    assert table_key(name) == key


def test_counts_rows_across_chunks_and_detects_truncation():
    stream = (
        b"COPY public.orders (id, note) FROM stdin;\n1\tline\\nbreak\n2\t\\N\n\\.\n"
        b'COPY billing."Invoice Lines" (id) FROM stdin;\n\\.\n'
    )
    counter = RowCounter()
    for start in range(0, len(stream), 5):
        counter.feed(stream[start : start + 5])
    assert counter.finish() == {("public", "orders"): 2, ("billing", "Invoice Lines"): 0}
    counter = RowCounter()
    counter.feed(b"COPY public.orders (id) FROM stdin;\n1\n")
    with pytest.raises(DamagedDump):
        counter.finish()


PLAIN_DUMP = """--
-- PostgreSQL database dump
--

-- Dumped from database version 16.4
-- Dumped by pg_dump version 16.4

SET client_encoding = 'UTF8';
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;
CREATE TABLE public.orders (id integer);
ALTER TABLE public.orders OWNER TO producer;
COPY public.orders (id) FROM stdin;
1
2
\\.
GRANT SELECT ON TABLE public.orders TO reader, "Report Team";
ALTER DEFAULT PRIVILEGES FOR ROLE app IN SCHEMA public GRANT SELECT ON TABLES TO PUBLIC;
--
-- PostgreSQL database dump complete
--
"""


def test_plain_dump_contents(tmp_path):
    dump = tmp_path / "d.sql"
    dump.write_text(PLAIN_DUMP)
    assert detect_format(dump) == PLAIN
    with plain_contents(dump) as found:
        assert found["major"] == 16
        assert found["extensions"] == {"pgcrypto"}
        assert found["roles"] == ["Report Team", "app", "producer", "reader"]
        assert found["counts"] == {("public", "orders"): 2}


def test_plain_dump_cut_between_statements_is_damaged(tmp_path):
    dump = tmp_path / "d.sql"
    dump.write_text(PLAIN_DUMP.partition("GRANT")[0])
    with pytest.raises(DamagedDump), plain_contents(dump):
        pass


DATA = "-- Data for Name: orders; Type: TABLE DATA; Schema: public; Owner: producer\n"


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO public.orders VALUES (1);",
        "INSERT INTO public.orders (id) VALUES\n\t(1),\n\t(2);",
        "COPY public.orders (id) FROM stdin;\r",
    ],
)
def test_rows_that_cannot_be_counted_are_not_judged(statement):
    counter = RowCounter()
    counter.feed(f"{DATA}\n{statement}\n".encode())
    with pytest.raises(UncountableDump):
        counter.finish()


def test_insert_in_a_function_body_is_not_table_data():
    function = "-- Name: f(); Type: FUNCTION; Schema: public; Owner: producer\n"
    body = "INSERT INTO public.orders VALUES (1);\n"
    counter = RowCounter()
    rows = "COPY public.orders (id) FROM stdin;\n1\n\\.\n"
    counter.feed(f"{function}{body}{DATA}\n{rows}{function}{body}".encode())
    assert counter.finish() == {("public", "orders"): 1}


def test_plain_dump_that_switches_database_is_refused(tmp_path):
    dump = tmp_path / "d.sql"
    dump.write_text(PLAIN_DUMP + "\\connect other\n")
    with pytest.raises(ConfigError), plain_contents(dump):
        pass


def test_gzip_is_unpacked_and_formats_detected(tmp_path):
    packed = tmp_path / "dump"
    packed.write_bytes(gzip.compress(PLAIN_DUMP.encode()))
    assert detect_format(decompress(packed)) == PLAIN
    custom = tmp_path / "c"
    custom.write_bytes(b"PGDMP\x01\x0f\x00" + b"\x00" * 100)
    assert detect_format(custom) == CUSTOM
    tar = tmp_path / "t"
    tar.write_bytes(b"toc.dat".ljust(257, b"\x00") + b"ustar" + b"\x00" * 300)
    assert detect_format(tar) == TAR
    other = tmp_path / "o"
    other.write_bytes(b"not a dump")
    with pytest.raises(ConfigError):
        detect_format(other)


def test_tar_cut_anywhere_is_damaged(tmp_path):
    whole = io.BytesIO()
    with tarfile.open(fileobj=whole, mode="w") as archive:
        for name, size in (("toc.dat", 700), ("1.dat", 512), ("restore.sql", 100)):
            info = tarfile.TarInfo(name)
            info.size = size
            archive.addfile(info, io.BytesIO(b"x" * size))
    data = whole.getvalue()
    dump = tmp_path / "d.tar"
    dump.write_bytes(data)
    check_tar(dump)
    # Inside data, between members, inside a header, and just before the empty blocks.
    for length in (600, 1536, 1700, 2560, 3000, 3584):
        dump.write_bytes(data[:length])
        with pytest.raises(DamagedDump):
            check_tar(dump)


def test_count_differences():
    expected = {("public", "a"): 3, ("public", "b"): 1}
    observed = [["public", "a", 3, "h"], ["public", "c", 9, "h"]]
    assert compare_counts(expected, observed) == ["table public.b: missing after restore"]
    observed = [["public", "a", 2, "h"], ["public", "b", 1, "h"]]
    assert compare_counts(expected, observed) == ["table public.a: 3 rows in the dump, 2 restored"]


def test_restic_settings_come_from_restic_variables(monkeypatch, tmp_path):
    for name in ("RESTIC_REPOSITORY", "RESTIC_REPOSITORY_FILE", "RESTIC_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("RESTIC_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("RESTIC_PASSWORD_COMMAND", raising=False)
    with pytest.raises(ConfigError):
        restic_environment(tmp_path)
    monkeypatch.setenv("RESTIC_REPOSITORY", "s3:s3.amazonaws.com/bucket")
    with pytest.raises(ConfigError):
        restic_environment(tmp_path)
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", "/secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("PGPASSWORD", "must-not-pass")
    env = restic_environment(tmp_path)
    assert env["AWS_ACCESS_KEY_ID"] == "x" and "PGPASSWORD" not in env


@pytest.mark.parametrize(
    "args",
    [
        ["verify"],
        ["verify", "shop", "--file", "/shop.dump"],
        ["verify", "shop", "--host", "db1"],
        ["verify", "--file", "relative.dump"],
        ["verify", "shop", "--local", "shop.dump"],
        ["verify", "--local", "shop.dump", "--file", "/shop.dump"],
        ["verify", "--local", "shop.dump", "--snapshot", "aaaaaaaa"],
        ["verify", "--local", "/"],
    ],
)
def test_verify_argument_combinations_are_rejected(args, tmp_path):
    result = CliRunner().invoke(cli.app, [*args, "--json", "--state-dir", str(tmp_path)])
    assert result.exit_code == 2
    assert json.loads(result.output)["ok"] is False


def test_local_file_is_copied_and_never_changed(tmp_path):
    source, work = tmp_path / "shop.sql.gz", tmp_path / "work"
    work.mkdir()
    source.write_bytes(gzip.compress(PLAIN_DUMP.encode()))
    source.chmod(0o400)
    before = source.read_bytes()
    copy, modified = copy_local(source, work)
    assert modified.startswith("20")
    assert copy.stat().st_mode & 0o777 == 0o600
    assert detect_format(decompress(copy)) == PLAIN
    assert source.read_bytes() == before


def test_unusable_local_files_are_reported(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "empty").touch()
    os.mkfifo(tmp_path / "pipe")
    for name in ("absent", "empty"):
        with pytest.raises(OperationError):
            copy_local(tmp_path / name, work)
    for name in ("work", "pipe"):
        with pytest.raises(ConfigError):
            copy_local(tmp_path / name, work)


def test_damaged_gzip_fails_without_restic_or_docker(tmp_path, monkeypatch):
    monkeypatch.delenv("RESTIC_REPOSITORY", raising=False)
    source = tmp_path / "shop.sql.gz"
    packed = gzip.compress(PLAIN_DUMP.encode())
    source.write_bytes(packed[: len(packed) // 2])
    args = ["verify", "--local", str(source), "--state-dir", str(tmp_path / "state")]
    result = CliRunner().invoke(cli.app, [*args, "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["result"]["outcome"] == "FAILED"
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 1 and "Read local file" in result.output


def test_dump_without_table_data_is_not_judged(tmp_path):
    source = tmp_path / "schema.sql"
    head, _, tail = PLAIN_DUMP.partition("COPY")
    source.write_text(head + tail.partition("\\.\n")[2])
    args = ["verify", "--local", str(source), "--state-dir", str(tmp_path / "state"), "--json"]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 3
    assert json.loads(result.output)["result"]["outcome"] == "UNSUPPORTED"
