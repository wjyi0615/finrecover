"""Command-line entry point and safe public diagnostics."""

import json
import os
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import typer

from finrecover.config import ConfigError, create_config, load_config, validate_environment
from finrecover.doctor import inspect_environment

app = typer.Typer(
    add_completion=False,
    pretty_exceptions_enable=False,
    help="FinRecover — recovery readiness. Experimental CLI and configuration checks.",
)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    show_version: Annotated[
        bool, typer.Option("--version", help="Show the installed version and exit.", is_eager=True)
    ] = False,
) -> None:
    """Show help or version without performing an operation."""
    if show_version:
        typer.echo(version("finrecover"))
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())


def report(command: str, success: bool, messages: list[str], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps({"command": command, "ok": success, "messages": messages}))
    else:
        for message in messages:
            typer.echo(message, err=not success)


def run() -> None:
    """Keep parser errors from echoing secret-bearing command-line arguments."""
    try:
        exit_code = app(standalone_mode=False)
    except typer.TyperException as exc:
        report(
            "cli",
            False,
            ["Invalid command or option; run finrecover --help or finrecover COMMAND --help."],
            "--json" in sys.argv[1:],
        )
        raise SystemExit(exc.exit_code) from None
    except typer.Abort:
        report("cli", False, ["Operation interrupted."], "--json" in sys.argv[1:])
        raise SystemExit(1) from None
    raise SystemExit(exit_code if isinstance(exit_code, int) else 0)


@app.command()
def init(
    config: Annotated[Path, typer.Option("--config", "-c", help="Destination YAML file.")] = Path(
        "finrecover.yaml"
    ),
    as_json: Annotated[bool, typer.Option("--json", help="Emit a JSON result.")] = False,
) -> None:
    """Create a private template without overwriting an existing file."""
    try:
        create_config(config)
    except FileExistsError:
        report(
            "init",
            False,
            ["Destination exists; choose a new --config path. Nothing overwritten."],
            as_json,
        )
        raise typer.Exit(2) from None
    except OSError:
        report(
            "init",
            False,
            ["Cannot create configuration; check the parent directory and permissions."],
            as_json,
        )
        raise typer.Exit(1) from None
    report(
        "init",
        True,
        ["Configuration created. Set the referenced environment variables, then run validate."],
        as_json,
    )


@app.command()
def validate(
    config: Annotated[Path, typer.Option("--config", "-c", help="YAML configuration file.")] = Path(
        "finrecover.yaml"
    ),
    as_json: Annotated[bool, typer.Option("--json", help="Emit a JSON result.")] = False,
) -> None:
    """Validate schema and required environment variables without connecting to services."""
    try:
        settings = load_config(config)
        validate_environment(settings, os.environ)
    except ConfigError as exc:
        report("validate", False, exc.messages, as_json)
        raise typer.Exit(2) from None
    report(
        "validate",
        True,
        ["Configuration and environment references are valid. Connectivity was not tested."],
        as_json,
    )


@app.command()
def doctor(
    as_json: Annotated[
        bool, typer.Option("--json", help="Emit structured readiness checks.")
    ] = False,
) -> None:
    """Check Python/platform and backup tools; Docker/Compose are optional demo tools."""
    checks = inspect_environment()
    ready = all(check["status"] == "ok" for check in checks if check["required"])
    if as_json:
        typer.echo(json.dumps({"command": "doctor", "ok": ready, "checks": checks}))
    else:
        for check in checks:
            requirement = "required" if check["required"] else "optional"
            detail = check.get("version", check.get("detail", ""))
            typer.echo(f"{check['name']} ({requirement}): {check['status']} — {detail}")
        typer.echo(
            "Version probes only; database connectivity, tool compatibility "
            "and recovery safety were not tested."
        )
    raise typer.Exit(0 if ready else 1)
