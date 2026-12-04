"""Exercise the restricted worker on the disposable offline host."""

import os
from pathlib import Path

from finrecover.enrollment import REGISTRATION, STATE, inspect_once

if __name__ == "__main__":
    assert (
        not {"DATABASE_URL", "RESTIC_PASSWORD", "RESTIC_REPOSITORY", "PGPASSWORD"}
        & os.environ.keys()
    )
    assert not Path("/handoff/archive").exists()
    assert not os.access(REGISTRATION, os.W_OK)
    assert STATE.is_dir() and not os.access(STATE, os.X_OK)
    inspect_once("example-postgres", "trial")
    try:
        (STATE / "runs").stat()
    except PermissionError:
        pass
    else:
        raise AssertionError("Worker could traverse the private authority state.")
