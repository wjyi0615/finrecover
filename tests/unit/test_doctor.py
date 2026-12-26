"""Readiness probes must not connect to services or disclose raw tool output."""

import subprocess

import pytest

from finrecover import doctor

CANARY = "synthetic-private-output"
PATTERN = r"^restic (\d{1,3}\.\d{1,3}\.\d{1,3})(?=\s|$)"


def test_absent_tool(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    result = doctor.check_tool("restic", ("restic", "version"), PATTERN, True)
    assert result["status"] == "missing"


@pytest.mark.parametrize(
    "failure,status",
    [
        (subprocess.TimeoutExpired(["restic"], 5, output=CANARY), "timeout"),
        (OSError(CANARY), "error"),
        (subprocess.CompletedProcess([], 1, CANARY.encode(), CANARY.encode()), "error"),
        (subprocess.CompletedProcess([], 0, CANARY.encode(), b""), "error"),
    ],
)
def test_failed_probe_masks_output(monkeypatch, failure, status):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: f"/{CANARY}/restic")

    def run(*args, **kwargs):
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(doctor.subprocess, "run", run)
    result = doctor.check_tool("restic", ("restic", "version"), PATTERN, True)
    assert result["status"] == status
    assert CANARY not in str(result)


def test_fixed_arguments_timeout_and_numeric_version_only(monkeypatch):
    monkeypatch.setattr(doctor.shutil, "which", lambda _: f"/{CANARY}/restic")

    def run(args, **kwargs):
        assert args == [f"/{CANARY}/restic", "version"]
        assert kwargs["timeout"] == 5
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs.get("shell", False) is False
        return subprocess.CompletedProcess(
            args, 0, f"restic 0.18.1 {CANARY}".encode(), CANARY.encode()
        )

    monkeypatch.setattr(doctor.subprocess, "run", run)
    result = doctor.check_tool("restic", ("restic", "version"), PATTERN, True)
    assert result == {"name": "restic", "required": True, "status": "ok", "version": "0.18.1"}


def test_complete_readiness_and_optional_tools(monkeypatch):
    outputs = {
        "pg_dump": b"pg_dump (PostgreSQL) 17.2\n",
        "pg_restore": b"pg_restore (PostgreSQL) 17.2\n",
        "psql": b"psql (PostgreSQL) 17.2\n",
        "restic": b"restic 0.18.1 compiled with go\n",
        "docker": b"Docker version 28.0.1, build example\n",
    }
    monkeypatch.setattr(doctor.shutil, "which", lambda name: name)

    engine = {"answer": b"28.0.1\n"}

    def run(args, **kwargs):
        if args[:2] == ["docker", "version"]:
            return subprocess.CompletedProcess(
                args, 0 if engine["answer"] else 1, engine["answer"], b""
            )
        return subprocess.CompletedProcess(args, 0, outputs[args[0]], b"")

    monkeypatch.setattr(doctor.subprocess, "run", run)
    checks = doctor.inspect_environment()
    assert all(c["status"] == "ok" for c in checks)
    assert [c["name"] for c in checks if not c["required"]] == ["docker", "docker-engine"]
    engine["answer"] = b""
    stopped = doctor.inspect_environment()[-1]
    assert stopped["status"] == "not running" and "Start Docker" in stopped["detail"]


def test_unsupported_platform_is_safe(monkeypatch):
    monkeypatch.setattr(doctor.platform, "system", lambda: CANARY)
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    checks = doctor.inspect_environment()
    assert checks[1]["status"] == "error"
    assert CANARY not in str(checks)
