import json

import pytest
from typer.testing import CliRunner

from finrecover import cli
from finrecover.config import TEMPLATE
from finrecover.docker_recovery import (
    STEPS,
    ArchiveRowCounter,
    VerificationMismatch,
    _verify,
    archive_tables,
    default_image,
    dumped_server_version,
    load_evidence,
    missing_tables,
    new_report,
)
from finrecover.process import OperationError


def _int(value, size=4):
    return bytes([1 if value < 0 else 0]) + abs(value).to_bytes(size, "little")


def _str(text, size=4):
    data = text.encode()
    return _int(len(data), size) + data


def header(version=(1, 15, 0), remote="16.4 (Debian 16.4-1)", size=4):
    head = b"PGDMP" + bytes(version) + bytes([size, 8, 1])
    head += b"\x00" if version >= (1, 15, 0) else _int(-1, size)
    head += b"".join(_int(v, size) for v in (0, 10, 12, 18, 11, 126, 0))
    return head + _str("shop", size) + _str(remote, size) + _str("16.4", size)


@pytest.mark.parametrize(
    ("version", "remote", "image"),
    [
        ((1, 15, 0), "16.4 (Debian 16.4-1)", "postgres:16"),
        ((1, 14, 0), "15.20", "postgres:15"),
        ((1, 16, 0), "17.2", "postgres:17"),
        ((1, 13, 0), "9.6.24", "postgres:9.6"),
    ],
)
def test_reads_server_version_from_archive_header(version, remote, image):
    found = dumped_server_version(header(version, remote))
    assert found == remote
    assert default_image(found) == image


@pytest.mark.parametrize("raw", [b"", b"PGDMP", b"not an archive", header()[:30]])
def test_unreadable_header_requires_explicit_image(raw):
    assert dumped_server_version(raw) is None
    with pytest.raises(cli.ConfigError):
        default_image(None)


def test_counts_copy_rows_across_chunk_boundaries():
    stream = (
        b"SET client_encoding = 'UTF8';\n"
        b"COPY public.orders (id, note) FROM stdin;\n"
        b"1\tline\\nwith escaped newline\n2\t\\N\n\\.\n"
        b'COPY billing."Invoice Lines" (id) FROM stdin;\n\\.\n'
        b"COPY public.events_2026 FROM stdin;\n7\n\\.\n"
        b"SELECT pg_catalog.setval('public.orders_id_seq', 2, true);\n"
    )
    counter = ArchiveRowCounter()
    for start in range(0, len(stream), 7):
        counter.feed(stream[start : start + 7])
    assert counter.finish() == {
        "public.orders": 2,
        'billing."Invoice Lines"': 0,
        "public.events_2026": 1,
    }


def test_truncated_data_stream_fails():
    counter = ArchiveRowCounter()
    counter.feed(b"COPY public.orders (id) FROM stdin;\n1\n")
    with pytest.raises(OperationError):
        counter.finish()


def test_table_list_ignores_data_and_attach_entries():
    toc = (
        b";\n; Archive created at 2026-12-18\n"
        b"220; 1259 16410 TABLE billing Invoice Lines producer\n"
        b"217; 1259 16386 TABLE public customers producer\n"
        b"3265; 0 0 TABLE ATTACH public events_2026 producer\n"
        b"3420; 0 16386 TABLE DATA public customers producer\n"
        b"218; 1259 16390 SEQUENCE public customers_id_seq producer\n"
    )
    tables = archive_tables(toc)
    assert tables == ["billing Invoice Lines producer", "public customers producer"]
    assert missing_tables(tables, {"billing Invoice Lines", "public customers"}) == []
    assert missing_tables(tables, {"public customers"}) == ["billing Invoice Lines producer"]


def _evidence(tmp_path, **override):
    record = {
        "service": "shop",
        "run_id": "a" * 32,
        "snapshot_id": "b" * 64,
        "archive_sha256": "c" * 64,
        "expected": {
            "public.items": {
                "columns": [{"name": "id", "type": "int4", "nullable": False}],
                "primary_key": {"name": "items_pkey", "column": "id"},
                "row_count": 0,
                "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            }
        },
        **override,
    }
    (tmp_path / "shop").mkdir(exist_ok=True)
    (tmp_path / "shop" / ("a" * 32 + ".observations.json")).write_text(json.dumps(record))


def test_evidence_is_optional_and_must_match_the_snapshot(tmp_path):
    assert load_evidence(tmp_path, "shop", "a" * 32, "b" * 64, "c" * 64) is None
    _evidence(tmp_path)
    assert "public.items" in load_evidence(tmp_path, "shop", "a" * 32, "b" * 64, "c" * 64)
    _evidence(tmp_path, archive_sha256="d" * 64)
    with pytest.raises(OperationError):
        load_evidence(tmp_path, "shop", "a" * 32, "b" * 64, "c" * 64)


class FakeTarget:
    """Answers the queries _verify sends, with a configurable restored state."""

    def __init__(self, restored_tables, restored_counts):
        self.restored_tables = restored_tables
        self.restored_counts = restored_counts

    def exec(self, command, stage, stdin_file=None, stdout_chunk=None):
        if command[:2] == ["pg_restore", "--list"]:
            return b"217; 1259 16386 TABLE public customers producer\n"
        stdout_chunk(b"COPY public.customers (id) FROM stdin;\n1\n2\n3\n\\.\n")
        return b""

    def sql(self, script, stage, stdout_chunk=None):
        if "pg_class" in script:
            return "\n".join(self.restored_tables).encode()
        return "".join(f"{n}\t{c}\n" for n, c in self.restored_counts.items()).encode()


@pytest.fixture
def archive(tmp_path):
    handle = open(tmp_path / "a", "wb+")  # noqa: SIM115
    yield handle
    handle.close()


def test_verify_passes_when_restore_matches_archive(archive):
    report = new_report("shop")
    for step in STEPS[:3]:
        report["checks"][step] = {"status": "passed"}
    target = FakeTarget({"public customers"}, {"public.customers": 3})
    assert _verify(target, archive, None, report) > 0
    assert report["checks"]["Row count verification"]["rows"] == 3
    assert report["checks"]["Data hash verification"]["status"] == "skipped"


@pytest.mark.parametrize(
    ("tables", "counts"),
    [(set(), {"public.customers": 3}), ({"public customers"}, {"public.customers": 2})],
)
def test_verify_rejects_missing_tables_and_lost_rows(archive, tables, counts):
    report = new_report("shop")
    for step in STEPS[:3]:
        report["checks"][step] = {"status": "passed"}
    with pytest.raises(VerificationMismatch):
        _verify(FakeTarget(tables, counts), archive, None, report)


def test_cli_reports_failed_step_and_exit_code(monkeypatch, tmp_path):
    config = tmp_path / "finrecover.yaml"
    config.write_text(TEMPLATE)
    config.chmod(0o600)

    def fake_recover(settings, service, state, **kwargs):
        report = kwargs["report"]
        report["checks"]["Archive integrity"] = {"status": "passed"}
        raise OperationError("docker run: exited with code 125")

    monkeypatch.setattr("finrecover.docker_recovery.recover", fake_recover)
    result = CliRunner().invoke(
        cli.app,
        ["verify", "example-postgres", "-c", str(config), "--state-dir", str(tmp_path / "s")],
    )
    assert result.exit_code == 1
    assert "Disposable target         FAILED" in result.output
    out = CliRunner().invoke(
        cli.app,
        ["restore", "example-postgres", "-c", str(config), "--json"],
    )
    payload = json.loads(out.output)
    assert payload["command"] == "restore" and payload["ok"] is False
    assert payload["result"]["checks"]["Disposable target"]["status"] == "failed"
