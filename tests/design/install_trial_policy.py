"""Install public synthetic inputs in an isolated, empty Compose volume only."""

import json
import os
import pwd
import time
from pathlib import Path


def account(name):
    entry = pwd.getpwnam(name)
    return {"uid": entry.pw_uid, "gid": entry.pw_gid}


if __name__ == "__main__":
    if os.getuid() != 0 or os.environ.get("FINRECOVER_CLOSED_TRIAL") != "1":
        raise RuntimeError("Requires the disposable enrollment fixture.")
    now = int(time.time())
    record = dict(
        environment="trial",
        machine_id=Path("/etc/machine-id").read_text().strip(),
        boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        authority=account("postgres"),
        worker=account("frworker"),
        valid_from=now - 1,
        expires_at=now + 600,
        producer=json.loads(Path("/public/policy.json").read_bytes()),
    )
    with Path("/etc/finrecover/recovery.json").open("x") as stream:
        json.dump(record, stream)
    for name, change in {
        "same-account": {"worker": record["authority"]},
        "old-boot": {"boot_id": "00000000-0000-0000-0000-000000000001"},
        "expired": {"valid_from": now - 100, "expires_at": now - 1},
        "wrong-service": {"producer": {**record["producer"], "service": "other"}},
        "writable": {},
    }.items():
        path = Path("/etc/finrecover") / name
        with path.open("x") as stream:
            json.dump({**record, **change}, stream)
        if name == "writable":
            path.chmod(0o666)
