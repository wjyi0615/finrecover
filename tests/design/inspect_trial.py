"""Exercise the restricted worker on the disposable offline host."""

import os
from pathlib import Path

from finrecover.enrollment import REGISTRATION, STATE, inspect_once


def require_denied(path):
    try:
        path.stat()
    except PermissionError:
        return
    raise AssertionError("Worker could traverse a private authority directory.")


if __name__ == "__main__":
    print("trial: checking worker isolation", flush=True)
    assert (
        not {"DATABASE_URL", "RESTIC_PASSWORD", "RESTIC_REPOSITORY", "PGPASSWORD"}
        & os.environ.keys()
    )
    require_denied(Path("/handoff/archive"))
    assert not os.access(REGISTRATION, os.W_OK)
    assert STATE.is_dir() and not os.access(STATE, os.X_OK)
    print("trial: starting enrolled inspection", flush=True)
    inspect_once("example-postgres", "trial")
    require_denied(STATE / "runs")
    print("trial: inspection completed with private state inaccessible", flush=True)
