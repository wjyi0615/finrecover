"""Synthetic recovery drill: backup, a later change, restore into a new database.

Runs FinRecover's own commands against a throwaway PostgreSQL cluster and Restic
repository. No external database, network or credentials are involved.
"""

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from finrecover.config import TEMPLATE

DEMO = "finrecover-synthetic-v2"
STEPS = ("Backup", "Restore into a new database", "Compare with backup", "Source unchanged")
SEED = """
CREATE TABLE items(id int PRIMARY KEY, opening_units int NOT NULL);
CREATE TABLE movements(id int PRIMARY KEY, item_id int NOT NULL, delta int NOT NULL);
INSERT INTO items VALUES (1,10);
INSERT INTO movements VALUES (1,1,5),(2,1,-2);
"""
STOCK = "SELECT opening_units + coalesce(sum(delta), 0) FROM items LEFT JOIN movements ON true "
STOCK += "GROUP BY opening_units"
CLI = str(Path(sys.executable).with_name("finrecover"))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def run(args, env, **kwargs) -> bytes:
    return subprocess.run(
        args, env=env, check=True, capture_output=True, timeout=300, **kwargs
    ).stdout


def finrecover(env, *args) -> dict:
    result = subprocess.run([CLI, *args, "--json"], env=env, capture_output=True, timeout=600)
    report = json.loads(result.stdout)
    report["exit_code"] = result.returncode
    return report


def units(env, database: str) -> int:
    return int(run(["psql", "-XAtq", "-d", database, "-c", STOCK], env))


def step(report: dict, name: str, passed: bool, **details) -> bool:
    report["checks"][name] = {"status": "passed" if passed else "failed", **details}
    print(f"{name:<30} {'PASS' if passed else 'FAIL'}", file=sys.stderr)
    return passed


def drill(root: Path, report: dict) -> bool:
    password = secrets.token_hex(16)
    port = free_port()
    (root / "pw").write_text(password)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "LANG": "C.UTF-8",
        "PGHOST": "127.0.0.1",
        "PGPORT": str(port),
        "PGUSER": "demo",
        "PGPASSWORD": password,
        "DATABASE_URL": f"postgresql://demo:{password}@127.0.0.1:{port}/shop?sslmode=disable",
        "RESTIC_REPOSITORY": str(root / "repository"),
        "RESTIC_PASSWORD": secrets.token_hex(16),
    }
    data = root / "cluster"
    run(
        [
            "initdb",
            "-D",
            data,
            "-U",
            "demo",
            "-A",
            "scram-sha-256",
            f"--pwfile={root / 'pw'}",
            "-E",
            "UTF8",
            "--no-locale",
        ],
        env,
    )
    options = f"-c listen_addresses=127.0.0.1 -p {port} -k {root}"
    run(["pg_ctl", "-D", data, "-o", options, "-l", root / "server.log", "-w", "start"], env)
    try:
        # The application account owns the data and may create databases, nothing more.
        owner = secrets.token_hex(16)
        role = f"CREATE ROLE shop_owner LOGIN CREATEDB PASSWORD '{owner}'"
        run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", role], env)
        run(["createdb", "-O", "shop_owner", "shop"], env)
        env |= {
            "PGUSER": "shop_owner",
            "PGPASSWORD": owner,
            "DATABASE_URL": f"postgresql://shop_owner:{owner}@127.0.0.1:{port}/shop?sslmode=disable",
        }
        run(["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", "shop"], env, input=SEED.encode())
        run(["restic", "init"], env)
        config = root / "finrecover.yaml"
        config.write_text(TEMPLATE.replace("example-postgres", "shop"))
        config.chmod(0o600)
        common = ["-c", str(config), "--state-dir", str(root / "state")]

        backup = finrecover(env, "backup", "shop", *common)
        result = backup.get("result", {})
        if not step(
            report,
            "Backup",
            backup["exit_code"] == 0 and result.get("fingerprint") == "recorded",
            snapshot_id=result.get("snapshot_id"),
            archive_bytes=result.get("archive_bytes"),
            backed_up_units=units(env, "shop"),
        ):
            return False

        # A later receipt reaches only the source. A copy of the live source would show 20.
        run(["psql", "-XAtq", "-d", "shop", "-c", "INSERT INTO movements VALUES (3,1,7)"], env)

        restore = finrecover(env, "restore", "shop", "--into", "shop_restored", *common)
        result = restore.get("result", {})
        if not step(
            report,
            "Restore into a new database",
            restore["exit_code"] == 0,
            database=result.get("database"),
            restore_seconds=result.get("restore_seconds"),
        ):
            return False
        compared = result.get("outcome") == "RESTORED" and result.get("differences") == []
        restored = units(env, "shop_restored")
        if not step(
            report,
            "Compare with backup",
            compared and restored == 13,
            tables=result.get("tables"),
            rows=result.get("rows"),
            restored_units=restored,
        ):
            return False
        source = units(env, "shop")
        return step(report, "Source unchanged", source == 20, source_units=source)
    finally:
        subprocess.run(
            ["pg_ctl", "-D", data, "-m", "immediate", "stop"],
            env=env,
            capture_output=True,
            timeout=60,
        )


def main() -> int:
    report = {
        "demo": DEMO,
        "status": "failed",
        "started_at": datetime.now(UTC).isoformat(),
        "checks": {name: {"status": "not_run"} for name in STEPS},
    }
    root = Path(tempfile.mkdtemp(prefix="finrecover-demo-"))
    try:
        if drill(root, report):
            report["status"] = "passed"
            restored = report["checks"]["Compare with backup"]["restored_units"]
            source = report["checks"]["Source unchanged"]["source_units"]
            print(
                f"Restored stock: {restored} units   |   Source after later receipt: "
                f"{source} units",
                file=sys.stderr,
            )
    except (OSError, subprocess.SubprocessError, ValueError):
        print("The drill could not run. Raw tool output is not shown.", file=sys.stderr)
    finally:
        shutil.rmtree(root, ignore_errors=True)
        report["finished_at"] = datetime.now(UTC).isoformat()
    # The launcher looks for this exact two-space indented status line.
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
