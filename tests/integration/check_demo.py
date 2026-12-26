"""Independently check the public report from the documented launcher."""

import json
import re
from pathlib import Path


def check_report(path):
    raw = path.read_text()
    assert "postgresql://" not in raw and "PASSWORD" not in raw.upper()
    report = json.loads(raw)
    assert report["demo"] == "finrecover-synthetic-v2" and report["status"] == "passed"
    assert report["finished_at"] >= report["started_at"]
    checks = report["checks"]
    assert len(checks) == 4 and all(item["status"] == "passed" for item in checks.values())
    backup = checks["Backup"]
    assert re.fullmatch("[a-f0-9]{64}", backup["snapshot_id"]) and backup["archive_bytes"] > 0
    assert backup["backed_up_units"] == 13
    assert checks["Restore into a new database"]["database"] == "shop_restored"
    compared = checks["Compare with backup"]
    assert (compared["tables"], compared["rows"], compared["restored_units"]) == (2, 3, 13)
    assert checks["Source unchanged"]["source_units"] == 20


if __name__ == "__main__":
    check_report(Path("recovery-report.json"))
