"""Read-only executable readiness checks; no database or repository connection."""

import platform
import re
import shutil
import subprocess
import sys


def check_tool(name: str, command: tuple[str, ...], pattern: str, required: bool) -> dict:
    result = {"name": name, "required": required}
    executable = shutil.which(command[0])
    if executable is None:
        return {**result, "status": "missing", "detail": "Install the tool and add it to PATH."}
    try:
        completed = subprocess.run(
            [executable, *command[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {**result, "status": "timeout", "detail": "Version probe exceeded 5 seconds."}
    except OSError:
        return {**result, "status": "error", "detail": "Cannot execute the version probe."}
    if completed.returncode != 0:
        return {
            **result,
            "status": "error",
            "detail": "Version probe returned a nonzero exit code.",
        }
    match = re.match(pattern, completed.stdout.decode("utf-8", errors="replace"))
    if match is None:
        return {**result, "status": "error", "detail": "Version output was not recognized."}
    # Only the bounded numeric version is returned, never raw stdout/stderr or executable paths.
    return {**result, "status": "ok", "version": match[1]}


def inspect_environment() -> list[dict]:
    supported_python = sys.version_info >= (3, 12)
    supported_platform = platform.system() in {"Linux", "Darwin"} and platform.machine() in {
        "x86_64",
        "amd64",
        "aarch64",
        "arm64",
    }
    checks = [
        {
            "name": "python",
            "required": True,
            "status": "ok" if supported_python else "error",
            "detail": "Python 3.12+ required.",
        },
        {
            "name": "platform",
            "required": True,
            "status": "ok" if supported_platform else "error",
            "detail": "Linux/macOS ARM64 or AMD64 required; macOS is a development environment.",
        },
    ]
    numeric = r"(\d{1,3}(?:\.\d{1,3}){0,2})(?=[\s,+-]|$)"
    for tool in ("pg_dump", "pg_restore", "psql"):
        checks.append(
            check_tool(tool, (tool, "--version"), rf"^{tool} \(PostgreSQL\) {numeric}", True)
        )
    checks.extend(
        [
            check_tool("restic", ("restic", "version"), rf"^restic {numeric}", True),
            check_tool("docker", ("docker", "--version"), rf"^Docker version {numeric}", False),
        ]
    )
    checks.append(check_engine(checks[-1]["status"] == "ok"))
    return checks


def check_engine(installed: bool) -> dict:
    """Whether the Docker engine answers. verify needs it; the CLI alone is not enough."""
    result = {"name": "docker-engine", "required": False}
    if not installed:
        return {**result, "status": "missing", "detail": "Install Docker to use verify."}
    try:
        completed = subprocess.run(
            [shutil.which("docker"), "version", "--format", "{{.Server.Version}}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        completed = None
    match = completed and re.fullmatch(rb"(\d{1,3}(?:\.\d{1,3}){0,2})\S*\s*", completed.stdout)
    if completed is None or completed.returncode != 0 or not match:
        return {
            **result,
            "status": "not running",
            "detail": "Start Docker Desktop or the Docker service; verify needs it.",
        }
    return {**result, "status": "ok", "version": match[1].decode()}
