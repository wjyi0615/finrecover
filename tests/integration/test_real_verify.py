"""The installed verify command against real PostgreSQL, Restic and Docker."""

import hashlib
import json
import os
import signal
import subprocess

import pytest
from test_real_backup import command, execute, history_rows, safe_result, setup, wait_for  # noqa: F401
from test_real_fingerprint import SCHEMA, database, sql, stored  # noqa: F401

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("FINRECOVER_DOCKER") != "1", reason="requires a local Docker engine"
    ),
]


def containers(env, root):
    listing = ["docker", "ps", "-aq", "--filter", "label=finrecover.verify"]
    return execute(listing, env, root).split()


def verify(setup_, env, expected=0, *extra):
    raw = execute([*command(setup_, "verify"), *extra], env, setup_[0], expected=expected)
    return safe_result(raw, env)


@pytest.fixture
def backed_up(database):  # noqa: F811
    create, setup_ = database
    source = create()
    sql(source, setup_[0], SCHEMA)
    result = safe_result(execute(command(setup_), source, setup_[0]), source)["result"]
    yield source, setup_, result
    assert containers(source, setup_[0]) == []


def replace_snapshot(env, root, result, change_manifest, change_dump=lambda data: data):
    """Store an altered copy as this run's only snapshot, as a damaged backup would be."""
    folder = root / "altered"
    folder.mkdir()
    dump = change_dump(stored(env, root, result, "database.dump"))
    manifest = json.loads(stored(env, root, result, "manifest.json"))
    manifest["archive_sha256"] = hashlib.sha256(dump).hexdigest()
    manifest["archive_bytes"] = len(dump)
    change_manifest(manifest)
    (folder / "database.dump").write_bytes(dump)
    (folder / "manifest.json").write_text(json.dumps(manifest))
    execute(["restic", "forget", result["snapshot_id"]], env, root)
    tags = f"finrecover,service:{result['service']},run:{result['run_id']}"
    backup = ["restic", "backup", "--tag", tags, "--", "database.dump", "manifest.json"]
    execute(backup, env, folder)
    # The altered copy has its own identity. Start from an empty local history.
    (root / "state/history.sqlite3").unlink()


def test_verified_backup_ignores_later_source_changes(backed_up):
    source, setup_, backup = backed_up
    root = setup_[0]
    sql(source, root, 'DROP SCHEMA "Shop\'s" CASCADE')
    # Verification needs neither the source nor its credentials.
    offline = {
        key: value for key, value in source.items() if not key.startswith(("PG", "DATABASE"))
    }
    raw = execute(
        [*command(setup_, "verify"), "--snapshot", backup["snapshot_id"][:12]], offline, root
    )
    report = safe_result(raw, source)
    result = report["result"]
    assert report["ok"] and result["outcome"] == "VERIFIED" and result["differences"] == []
    assert result["snapshot_id"] == backup["snapshot_id"]
    assert (result["tables"], result["rows"]) == (8, 5510)
    assert result["restore_seconds"] > 0 and result["verification_seconds"] > 0
    assert b"secret-row-canary" not in raw
    jobs = {row["operation"]: row for row in history_rows(root)}
    assert jobs["backup"]["status"] == "succeeded"
    assert jobs["restore"]["status"] == "restored_pending_verification"
    assert jobs["verify"]["status"] == "verified"
    assert jobs["verify"]["backup_id"] == backup["run_id"]
    text = execute([part for part in command(setup_, "verify") if part != "--json"], offline, root)
    assert text.rstrip().endswith(b"VERIFIED") and b"8 tables, 5,510 rows" in text
    # The migrated history still accepts backups and queries.
    sql(source, root, "CREATE TABLE later(id int)")
    execute(command(setup_), source, root)


def test_difference_names_the_table_and_fails(backed_up):
    source, setup_, backup = backed_up
    root = setup_[0]

    def lose_a_row(manifest):
        [row] = [row for row in manifest["fingerprint"]["tables"] if row[1] == "orders"]
        row[2] += 1

    replace_snapshot(source, root, backup, lose_a_row)
    report = verify(setup_, source, 1)
    assert not report["ok"] and report["result"]["outcome"] == "FAILED"
    assert report["result"]["differences"] == [
        "table Shop's.orders: 5001 rows expected, 5000 found"
    ]
    jobs = {row["operation"]: row for row in history_rows(root)}
    assert (jobs["verify"]["status"], jobs["verify"]["failure_code"]) == ("failed", "mismatch")


def test_rejected_dump_fails(backed_up):
    source, setup_, backup = backed_up
    root = setup_[0]

    def truncate(data):
        # Keep the table of contents. Lose the end of the row data.
        return data[: len(data) * 2 // 3]

    replace_snapshot(source, root, backup, lambda manifest: None, truncate)
    report = verify(setup_, source, 1)
    assert report["result"]["outcome"] == "FAILED"
    [job] = history_rows(root)
    assert (job["operation"], job["status"], job["failure_code"]) == (
        "restore",
        "failed",
        "tool_failed",
    )


def test_backup_without_fingerprint_is_inconclusive(backed_up):
    source, setup_, _ = backed_up
    execute([*command(setup_), "--no-fingerprint"], source, setup_[0])
    report = verify(setup_, source, 3)
    assert not report["ok"] and report["result"]["outcome"] == "RESTORED_ONLY"


def test_remote_engine_and_unknown_snapshot_are_refused(backed_up):
    source, setup_, _ = backed_up
    remote = {**source, "DOCKER_HOST": "tcp://127.0.0.1:2375"}
    assert "local Docker engine" in verify(setup_, remote, 2)["messages"][0]
    assert (
        "No matching snapshot" in verify(setup_, source, 1, "--snapshot", "0" * 64)["messages"][0]
    )


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_interruption_leaves_nothing_after_the_next_run(backed_up, how):
    source, setup_, _ = backed_up
    root = setup_[0]
    process = subprocess.Popen(
        command(setup_, "verify"),
        env=source,
        cwd=root,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    wait_for(lambda: any(row["operation"] == "restore" for row in history_rows(root)), 60)
    process.send_signal(how)
    process.communicate(timeout=60)
    assert process.returncode != 0
    if how == signal.SIGTERM:
        assert containers(source, root) == []
    # A scheduled backup is not blocked by an unfinished verification.
    execute(command(setup_), source, root)

    def finished():
        run = subprocess.run(command(setup_, "verify"), env=source, cwd=root, capture_output=True)
        return run.returncode == 0

    wait_for(finished, 60)
    assert not [row for row in history_rows(root) if row["status"] == "running"]


def test_archive_code_cannot_reach_out(setup):  # noqa: F811
    """Run commands as the restored database's superuser, as hostile SQL could."""
    from finrecover.sandbox import sandbox

    root, env, _, _ = setup
    version = int(execute(["psql", "-XAtc", "SHOW server_version_num"], env, root)) // 10000
    with (root / "lock").open("w") as lock:
        with sandbox(version, root, root, 60, lock.fileno()) as target:
            state = json.loads(execute(["docker", "inspect", target.container], env, root))[0]
            assert state["Mounts"] == [] or all(m["Type"] == "volume" for m in state["Mounts"])
            assert state["HostConfig"]["Binds"] is None and not state["HostConfig"]["Privileged"]

            def shell(script):
                query = f"CREATE TEMP TABLE o(l text); COPY o FROM PROGRAM $$ {script} $$; TABLE o"
                return target.run("probe", "psql", "-XAtqc", query).decode()

            read = 'while read -r line; do echo "$line"; done < '
            status = shell(read + "/proc/self/status | while read -r a b; do echo $a$b; done")
            assert "CapEff:0000000000000000" in status and "NoNewPrivs:1" in status
            interfaces = shell(read + "/proc/net/dev")
            assert "lo:" in interfaces and "eth" not in interfaces
            assert env["RESTIC_PASSWORD"] not in json.dumps(state["Config"]["Env"])
        assert containers(env, root) == []
