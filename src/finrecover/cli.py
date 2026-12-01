"""Phase 0 command-line entry point."""

from importlib.metadata import version
from typing import Annotated

import typer

app = typer.Typer(
    add_completion=False,
    pretty_exceptions_enable=False,
    help="FinRecover — recovery readiness. Experimental development scaffold.",
)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    show_version: Annotated[
        bool, typer.Option("--version", help="Show the installed version and exit.", is_eager=True)
    ] = False,
) -> None:
    """Show help until operational commands are implemented."""
    if show_version:
        typer.echo(version("finrecover"))
    else:
        typer.echo(ctx.get_help())
