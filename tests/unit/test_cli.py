"""Test the public CLI contract; no infrastructure is required."""

import os
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import pytest
from rich.text import Text
from typer.testing import CliRunner

from finrecover.cli import app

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
