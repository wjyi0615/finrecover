"""Test the public CLI contract; no infrastructure is required."""

import json
import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from rich.text import Text
from typer.testing import CliRunner

from finrecover.cli import app
from finrecover.config import TEMPLATE

runner = CliRunner()


@pytest.mark.parametrize("args", [[], ["--help"]])
@pytest.mark.parametrize("terminal", ["dumb", "xterm-256color"])
def test_help(args, terminal, tmp_path):
    executable = Path(sys.executable).parent / "finrecover"
    result = subprocess.run(
        [str(executable), *args],
        cwd=tmp_path,
        env={**os.environ, "TERM": terminal, "GITHUB_ACTIONS": "true"},
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    rendered = Text.from_ansi(result.stdout).plain
    assert "--version" in rendered
    assert "Experimental" in rendered
    assert result.stderr == ""


def test_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output == f"{version('finrecover')}\n"


@pytest.mark.parametrize("args", [["backup", "example"], ["--unknown"]])
def test_unsupported_operation_is_usage_error(args):
    result = runner.invoke(app, args)
    assert result.exit_code == 2


def test_installed_entry_point_from_another_directory(tmp_path):
    executable = Path(sys.executable).parent / "finrecover"
    result = subprocess.run(
        [str(executable), "--version"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert result.stdout == f"{version('finrecover')}\n"
    assert result.stderr == ""


@pytest.fixture
def configured(tmp_path, monkeypatch):
    path = tmp_path / "finrecover.yaml"
    path.write_text(TEMPLATE)
    for name in ("DATABASE_URL", "RECOVERY_DATABASE_URL", "RESTIC_REPOSITORY", "RESTIC_PASSWORD"):
        monkeypatch.setenv(name, "synthetic-sensitive-value")
    return path


def test_validate_json_and_no_parent_help(configured):
    result = runner.invoke(app, ["validate", "--config", str(configured), "--json"])
    assert result.exit_code == 0
    body = json.loads(result.stdout)
    assert body["command"] == "validate"
    assert body["ok"] is True
    assert "Connectivity was not tested" in body["messages"][0]
    assert "synthetic-sensitive-value" not in result.output
    assert str(configured) not in result.output
    assert result.stderr == ""


@pytest.mark.parametrize("as_json", [True, False])
def test_validate_missing_environment_exit_and_masking(configured, monkeypatch, as_json):
    monkeypatch.delenv("DATABASE_URL")
    args = ["validate", "-c", str(configured)] + (["--json"] if as_json else [])
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    assert "services.0.connection_env" in result.output
    assert "synthetic-sensitive-value" not in result.output
    assert str(configured) not in result.output
    if as_json:
        assert json.loads(result.stdout)["ok"] is False
        assert result.stderr == ""
    else:
        assert result.stdout == ""


def test_init_validate_installed_cli_round_trip(tmp_path):
    executable = Path(sys.executable).parent / "finrecover"
    result = subprocess.run(
        [str(executable), "init", "--json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert json.loads(result.stdout)["ok"] is True
    env = {
        **os.environ,
        **dict.fromkeys(
            ["DATABASE_URL", "RECOVERY_DATABASE_URL", "RESTIC_REPOSITORY", "RESTIC_PASSWORD"],
            "synthetic-only",
        ),
    }
    result = subprocess.run(
        [str(executable), "validate", "--json"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert json.loads(result.stdout)["ok"] is True


def test_init_refuses_overwrite_and_masks_path(configured):
    before = configured.read_bytes()
    result = runner.invoke(app, ["init", "--config", str(configured), "--json"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["ok"] is False
    assert configured.read_bytes() == before
    assert str(configured) not in result.output


def test_init_io_failure_is_exit_one(tmp_path):
    path = tmp_path / "missing-parent" / "private-name.yaml"
    result = runner.invoke(app, ["init", "-c", str(path), "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["ok"] is False
    assert str(path) not in result.output


def test_version_never_runs_subcommand(tmp_path):
    path = tmp_path / "unused.yaml"
    result = runner.invoke(app, ["--version", "init", "-c", str(path)])
    assert result.exit_code == 0
    assert result.stdout.strip() == version("finrecover")
    assert not path.exists()


@pytest.mark.parametrize("required,status,exit_code", [(True, "missing", 1), (False, "missing", 0)])
def test_doctor_optional_tools_do_not_fail_readiness(monkeypatch, required, status, exit_code):
    monkeypatch.setattr(
        "finrecover.cli.inspect_environment",
        lambda: [
            {
                "name": "example",
                "required": required,
                "status": status,
                "detail": "Install the tool.",
            }
        ],
    )
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == exit_code
    assert json.loads(result.stdout)["ok"] == (exit_code == 0)


def test_doctor_empty_path_is_actionable(monkeypatch):
    monkeypatch.setenv("PATH", "")
    result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == 1
    checks = json.loads(result.stdout)["checks"]
    assert {c["name"] for c in checks if c["status"] == "missing"} == {
        "pg_dump",
        "pg_restore",
        "psql",
        "restic",
        "docker",
        "docker-compose",
    }


def test_cli_invalid_yaml_hides_secret_and_path(tmp_path):
    path = tmp_path / "synthetic-private-path.yaml"
    path.write_text("password: [synthetic-sensitive-value")
    result = runner.invoke(app, ["validate", "-c", str(path), "--json"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["ok"] is False
    assert "synthetic-sensitive-value" not in result.output
    assert "synthetic-private-path" not in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["synthetic-sensitive-value"],
        ["validate", "--synthetic-sensitive-value", "--json"],
        ["init", "synthetic-sensitive-value", "--json"],
        ["validate", "--config"],
    ],
)
def test_installed_parser_errors_hide_arguments(tmp_path, args):
    executable = Path(sys.executable).parent / "finrecover"
    result = subprocess.run(
        [str(executable), *args], cwd=tmp_path, capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 2
    assert "synthetic-sensitive-value" not in result.stdout + result.stderr
    assert "--help" in result.stdout + result.stderr
    if "--json" in args:
        assert json.loads(result.stdout)["ok"] is False
        assert result.stderr == ""


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize(
    "scalar",
    [
        '!!int ""',
        '!!float ""',
        '!!timestamp ""',
        '!!int "+"',
        '!!int "_"',
        '!!bool ""',
        '!!timestamp "synthetic-sensitive-value"',
        '!!int "synthetic-sensitive-value"',
        '!!float "synthetic-sensitive-value"',
        '!!bool "synthetic-sensitive-value"',
    ],
)
def test_installed_scalar_errors_are_safe(tmp_path, scalar, as_json):
    source = f"version: {scalar}\n# synthetic-sensitive-value\n"
    path = tmp_path / "synthetic-private-path.yaml"
    path.write_text(source)
    executable = Path(sys.executable).parent / "finrecover"
    result = subprocess.run(
        [str(executable), "validate", "-c", str(path)] + (["--json"] if as_json else []),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    output = result.stdout + result.stderr
    for hidden in ("Traceback", "synthetic-sensitive-value", str(path), scalar, source):
        assert hidden not in output
    message = "Invalid or unsupported YAML."
    if as_json:
        assert json.loads(result.stdout) == {
            "command": "validate",
            "ok": False,
            "messages": [message],
        }
        assert result.stderr == ""
    else:
        assert result.stdout == ""
        assert result.stderr == message + "\n"
