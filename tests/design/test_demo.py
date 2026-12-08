"""Check public demo evidence and inject damage only inside the synthetic fixture."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.integration
@pytest.mark.skipif(os.environ.get("FINRECOVER_RESTORE_PROBE") != "1", reason="real PG15 tools")
def test_balanced_tampering_fails_hash_comparison(tmp_path):
    # Preserve the schema, row count and final balance. Only the digest can catch this.
    script = """
import sys
sys.path.insert(0, sys.argv.pop())
import drill
original = drill.sealed_reader
def change(cluster):
    cluster.sql("UPDATE public.movements SET delta=delta+CASE id WHEN 1 THEN 1 ELSE -1 END",
                cluster.database)
    return original(cluster)
drill.sealed_reader = change
sys.exit(drill.main())
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, ROOT / "demo"],
        cwd=tmp_path,
        env={
            **os.environ,
            "DATABASE_URL": "private-canary",
            "RESTIC_PASSWORD": "private-canary",
            "RECOVERY_DATABASE_URL": "private-canary",
        },
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 1
    assert b"private-canary" not in result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "failed" and report["production_authorized"] is False
    assert report["checks"]["Schema verification"]["status"] == "passed"
    assert report["checks"]["Data hash verification"]["status"] == "failed"
    assert report["checks"]["Source preservation"]["status"] == "not_run"
