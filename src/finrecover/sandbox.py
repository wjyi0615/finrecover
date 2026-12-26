"""One disposable PostgreSQL container per verification. Never an existing server.

The archive contains SQL that this process does not trust. It runs with no network,
no host mounts, no capabilities and none of the operator's credentials.
"""

import hashlib
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from finrecover.backup import tool_environment
from finrecover.config import ConfigError
from finrecover.process import OperationError, ToolTimeout, run_tool

ROOT = "/tmp/finrecover"
LABEL = "finrecover.verify"
# Bypass the image entrypoint so that the server never needs root or a network port.
# Durability settings are off because the data is discarded.
START = f"""umask 077; mkdir {ROOT} &&
initdb -D {ROOT}/data -U postgres -A trust -E UTF8 --locale=C.UTF-8 >/dev/null &&
exec postgres -D {ROOT}/data -k {ROOT} -c listen_addresses= -c fsync=off \
-c full_page_writes=off -c max_parallel_maintenance_workers=0 -c max_locks_per_transaction=1024"""


def docker_environment(work: Path, timeout: float, lock_fd: int) -> dict[str, str]:
    """Resolve the operator's engine, then drop their Docker configuration."""
    endpoint = os.environ.get("DOCKER_HOST", "")
    if not endpoint:
        names = ("PATH", "HOME", "DOCKER_CONFIG", "DOCKER_CONTEXT")
        command = ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
        env = {name: os.environ[name] for name in names if name in os.environ}
        raw = run_tool(command, env, work, timeout, "docker context", lock_fd)
        endpoint = raw.decode("utf-8", "replace").strip()
    if not re.fullmatch(r"unix:///[^\s\0]+", endpoint):
        raise ConfigError(["Verification requires a local Docker engine on a Unix socket."])
    return {**tool_environment(work), "DOCKER_HOST": endpoint}


class Sandbox:
    def __init__(self, env, work: Path, timeout: float, lock_fd: int, container: str, image: str):
        self.env, self.work, self.timeout, self.lock_fd = env, work, timeout, lock_fd
        self.container, self.image = container, image

    def command(self, tool: str, *args: str) -> list[str]:
        prefix = ["docker", "exec", "-i", "--user", "postgres", self.container]
        return [*prefix, tool, "-h", ROOT, "-U", "postgres", *args]

    def run(self, stage: str, tool: str, *args: str, stdin_file: BinaryIO | None = None) -> bytes:
        return run_tool(
            self.command(tool, *args),
            self.env,
            self.work,
            self.timeout,
            stage,
            self.lock_fd,
            stdin_file=stdin_file,
        )

    def alive(self) -> bool:
        """Tell a rejected restore apart from a container that died."""
        try:
            return self.run("sandbox check", "psql", "-XAtqc", "SELECT 1") == b"1\n"
        except OperationError:
            return False


def _remove(run, label: str) -> None:
    # The caller holds the verification lock, so every match belongs to a finished run.
    listing = ["docker", "ps", "-aq", "--no-trunc", "--filter", f"label={LABEL}={label}"]
    for container in run(listing, "sandbox listing").decode("ascii").split():
        run(["docker", "rm", "-f", "-v", container], "sandbox removal")


@contextmanager
def sandbox(
    major: int, directory: Path, work: Path, timeout: float, lock_fd: int
) -> Iterator[Sandbox]:
    env = docker_environment(work, timeout, lock_fd)
    label = hashlib.sha256(str(directory).encode()).hexdigest()
    image = f"postgres:{major}"

    def run(command, stage, limit=60.0):
        return run_tool(command, env, work, limit, stage, lock_fd)

    try:
        run(["docker", "version", "--format", "{{.Server.Version}}"], "docker engine check")
    except ToolTimeout:
        raise
    except OperationError:
        raise OperationError(
            "Docker is not running or not reachable. Start Docker Desktop or the Docker "
            "service, then try again."
        ) from None
    # Containers left behind by a killed run.
    _remove(run, label)
    inspect = ["docker", "image", "inspect", "--format", "{{.Id}}", image]
    try:
        found = run(inspect, "image lookup")
    except ToolTimeout:
        raise
    except OperationError:
        run(["docker", "pull", "-q", image], f"download of {image}", timeout)
        found = run(inspect, "image lookup")
    try:
        container = run(
            [
                "docker",
                "run",
                "--detach",
                "--init",
                "--pull=never",
                f"--label={LABEL}={label}",
                "--network=none",
                "--user=postgres",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--pids-limit=256",
                "--memory=2g",
                "--shm-size=256m",
                "--entrypoint=sh",
                image,
                "-c",
                START,
            ],
            "sandbox start",
        )
        identifier = container.decode("ascii", "replace").strip()
        if not re.fullmatch("[0-9a-f]{64}", identifier):
            raise OperationError("Docker returned an invalid container identifier.")
        target = Sandbox(env, work, timeout, lock_fd, identifier, found.decode("ascii").strip())
        deadline = time.monotonic() + 60
        running = ["docker", "inspect", "--format", "{{.State.Running}}", identifier]
        while not target.alive():
            if run(running, "sandbox state") != b"true\n" or time.monotonic() > deadline:
                raise OperationError("The disposable PostgreSQL container did not start.")
            time.sleep(0.2)
        yield target
    finally:
        _remove(run, label)
