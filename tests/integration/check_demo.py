"""Independently check the public report from the documented launcher."""

import json
import re
from pathlib import Path


def check_report(path):
    raw = path.read_text()
    assert "private-canary" not in raw and "postgresql://" not in raw
    report = json.loads(raw)
    assert report["demo"] == "finrecover-synthetic-v1"
    assert report["status"] == "passed" and report["production_authorized"] is False
    assert report["finished_at"] >= report["started_at"]
    checks = report["checks"]
    assert len(checks) == 6 and all(item["status"] == "passed" for item in checks.values())
    backup = checks["PostgreSQL backup"]
    snapshot = checks["Encrypted snapshot"]
    restore = checks["Isolated restore"]
    data = checks["Data hash verification"]
    assert backup["archive_bytes"] > 0 and re.fullmatch("[a-f0-9]{64}", backup["archive_sha256"])
    assert snapshot["signed_readback"] and re.fullmatch("[a-f0-9]{64}", snapshot["snapshot_id"])
    assert restore["separate_cluster"] and not restore["target_tcp"]
    assert 0 < restore["database_restore_ns"] <= restore["restore_total_ns"]
    assert checks["Schema verification"]["tables"] == ["items", "movements"]
    ids = {backup["backup_id"], restore["restore_id"], data["verification_id"]}
    assert len(ids) == 3 and all(re.fullmatch("[a-f0-9]{32}", value) for value in ids)
    assert data["linked_history"] and data["verification_ns"] > 0
    assert backup["snapshot_units"] == data["restored_units"] == 13
    for name, count in (("public.items", 1), ("public.movements", 2)):
        table = data["tables"][name]
        assert table["row_count"] == count
        assert table["sha256"] == table["signed_sha256"]
        assert re.fullmatch("[a-f0-9]{64}", table["sha256"])
    source = checks["Source preservation"]
    assert source["source_units"] == 20 and source["post_backup_change_preserved"]


if __name__ == "__main__":
    check_report(Path("recovery-report.json"))
