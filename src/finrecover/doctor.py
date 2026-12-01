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
            check_tool(
                "docker-compose",
                ("docker", "compose", "version"),
                rf"^Docker Compose version v?{numeric}",
                False,
            ),
        ]
    )
    return checks
