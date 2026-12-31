"""verify --file and --local against dumps that another tool made."""

import gzip
import os
import subprocess

import pytest
from test_real_backup import execute, safe_result, setup  # noqa: F401
from test_real_fingerprint import SCHEMA, database, sql  # noqa: F401
from test_real_verify import containers

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_DOCKER") != "1", reason="requires a local Docker engine"
    ),
]


def stdin_backup(env, root, data: bytes, name: str, host: str = "db1") -> None:
    command = ["restic", "backup", "--stdin", "--stdin-filename", name, "--host", host]
    result = subprocess.run(command, env=env, cwd=root, input=data, capture_output=True)
    assert result.returncode == 0, "restic backup failed"


def verify_file(setup_, env, path: str, expected: int = 0, *extra: str) -> dict:
    root, _, cli, _ = setup_
    args = [*cli, "verify", "--file", path, "--state-dir", str(root / "state"), "--json", *extra]
    # Like a cron job: only the Restic variables, no database credentials.
    restic_only = {key: value for key, value in env.items() if not key.startswith("PG")}
    return safe_result(execute(args, restic_only, root, expected=expected, timeout=300), env)


@pytest.fixture
def source(database):  # noqa: F811
    create, setup_ = database
    env = create()
    sql(env, setup_[0], SCHEMA)
    yield env, setup_
    assert containers(env, setup_[0]) == []


def test_stdin_custom_dump_restores_with_every_row(source):
    env, setup_ = source
    dump = execute(["pg_dump", "-Fc"], env, setup_[0])
    stdin_backup(env, setup_[0], dump, "shop.dump")
    report = verify_file(setup_, env, "/shop.dump")
    result = report["result"]
    assert report["ok"] and result["outcome"] == "RESTORABLE"
    assert (result["format"], result["tables"], result["rows"]) == ("custom", 8, 5510)
    assert b"secret-row-canary" not in str(report).encode()


def test_gzipped_plain_file_in_a_directory_backup(source):
    env, setup_ = source
    root = setup_[0]
    folder = root / "backups"
    folder.mkdir()
    (folder / "shop.sql.gz").write_bytes(gzip.compress(execute(["pg_dump"], env, root)))
    execute(["restic", "backup", "--host", "db1", str(folder)], env, root)
    result = verify_file(setup_, env, str(folder / "shop.sql.gz"))["result"]
    assert (result["outcome"], result["format"], result["rows"]) == ("RESTORABLE", "plain", 5510)


def test_truncated_dump_fails_and_missing_file_is_reported(source):
    env, setup_ = source
    dump = execute(["pg_dump", "-Fc"], env, setup_[0])
    stdin_backup(env, setup_[0], dump[: len(dump) * 2 // 3], "cut.dump", host="db2")
    report = verify_file(setup_, env, "/cut.dump", 1, "--host", "db2")
    assert report["result"]["outcome"] == "FAILED"
    missing = verify_file(setup_, env, "/absent.dump", 1)
    assert not missing["ok"]


def test_plain_dump_cut_between_tables_fails(source):
    env, setup_ = source
    dump = execute(["pg_dump"], env, setup_[0])
    # Everything before the last table's data still restores without an error.
    cut = dump[: dump.rindex(b"\nCOPY ") + 1]
    stdin_backup(env, setup_[0], cut, "cut.sql")
    report = verify_file(setup_, env, "/cut.sql", 1)
    assert report["result"]["outcome"] == "FAILED"


@pytest.mark.parametrize("options", [["--inserts"], ["--rows-per-insert=100", "-Fc"]])
def test_insert_dump_is_not_judged(source, options):
    env, setup_ = source
    stdin_backup(env, setup_[0], execute(["pg_dump", *options], env, setup_[0]), "rows.dump")
    report = verify_file(setup_, env, "/rows.dump", 3)
    assert report["result"]["outcome"] == "UNSUPPORTED"


@pytest.mark.parametrize("options", [["-Fc"], ["-Ft"], []])
def test_local_dump_restores_without_restic(source, options):
    env, setup_ = source
    root, _, cli, _ = setup_
    dump = root / "local.dump"
    dump.write_bytes(execute(["pg_dump", *options], env, root))
    before = dump.read_bytes()
    bare = {k: v for k, v in env.items() if not k.startswith(("PG", "RESTIC_"))}
    args = [*cli, "verify", "--local", dump.name, "--state-dir", str(root / "state")]
    report = safe_result(execute([*args, "--json"], bare, root, timeout=300), env)
    result = report["result"]
    assert report["ok"] and result["outcome"] == "RESTORABLE"
    assert (result["tables"], result["rows"]) == (8, 5510)
    assert "snapshot_id" not in result and dump.read_bytes() == before
    # A cron job that writes the dump again must see the damage.
    dump.write_bytes(before[: len(before) * 2 // 3])
    report = safe_result(execute([*args, "--json"], bare, root, expected=1, timeout=300), env)
    assert report["result"]["outcome"] == "FAILED"


def test_track_follows_the_newest_snapshot(source):
    env, setup_ = source
    root = setup_[0]
    stdin_backup(env, root, execute(["pg_dump", "-Fc"], env, root), "shop.dump")
    first = verify_file(setup_, env, "/shop.dump", 0, "--track", "shop")["result"]
    assert first["track"]["previous"] is None
    dump = execute(["pg_dump", "-Fc", "--exclude-table-data=*.*"], env, root)
    stdin_backup(env, root, dump, "shop.dump")
    # No table data at all is not judged, and must not replace the saved counts.
    verify_file(setup_, env, "/shop.dump", 3, "--track", "shop")
    stdin_backup(env, root, execute(["pg_dump", "-Fc"], env, root), "shop.dump")
    again = verify_file(setup_, env, "/shop.dump", 0, "--track", "shop")["result"]
    assert again["track"]["previous"] == first["snapshot_time"]
