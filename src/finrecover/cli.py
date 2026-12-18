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


def controller_state(state_dir: Path | None) -> Path:
    return (state_dir or Path.home() / ".local/state/finrecover").absolute()


def execute_backup_command(
    command: str,
    service_name: str,
    config: Path,
    state_dir: Path | None,
    timeout: float,
    as_json: bool,
    check_profile: bool = False,
    capture_evidence: bool = False,
    sign_receipt: bool = False,
) -> None:
    import math
    import signal

    from finrecover.backup import backup_service, list_snapshots
    from finrecover.history import HistoryError
    from finrecover.process import OperationError

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        if not math.isfinite(timeout):
            raise ConfigError(["Timeout must be a finite number of seconds."])
        settings = load_config(config)
        service = next((s for s in settings.services if s.name == service_name), None)
        if service is None:
            raise ConfigError(
                ["Unknown service; select a service name declared in the configuration."]
            )
        state = controller_state(state_dir)
        if command == "backup":
            result = backup_service(
                settings,
                service,
                state,
                timeout,
                check_profile=check_profile,
                capture_evidence=capture_evidence,
                sign_receipt=sign_receipt,
            )
        else:
            result = list_snapshots(settings, service, state, timeout)
        ok = not sign_receipt or result["evidence"] == "signed"
        if as_json:
            typer.echo(json.dumps({"command": command, "ok": ok, "result": result}))
        else:
            # Only curated output, never repository paths/credentials/raw tool messages.
            typer.echo(json.dumps(result, indent=2))
        if not ok:
            raise typer.Exit(1)
    except ConfigError as exc:
        report(command, False, exc.messages, as_json)
        raise typer.Exit(2) from None
    except (OperationError, HistoryError) as exc:
        report(command, False, [str(exc)], as_json)
        raise typer.Exit(1) from None
    except OSError:
        report(
            command,
            False,
            ["Local I/O failed; check private state permissions and free disk space."],
            as_json,
        )
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        report(command, False, ["Operation interrupted; backup success is unconfirmed."], as_json)
        raise typer.Exit(1) from None
    finally:
        signal.signal(signal.SIGTERM, previous)


@app.command()
def backup(
    service: str,
    sign_receipt: Annotated[
        bool,
        typer.Option(
            "--sign-receipt",
            help="Capture and sign with the enrolled producer. Blocks writes. No restore approval.",
        ),
    ] = False,
    capture_evidence: Annotated[
        bool,
        typer.Option(
            "--capture-evidence",
            help="Include profile checks and save private unsigned observations. Blocks writes.",
        ),
    ] = False,
    check_profile: Annotated[
        bool,
        typer.Option(
            "--check-profile",
            help="Check PG15 integer tables. Blocks writes. No restore approval.",
        ),
    ] = False,
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("finrecover.yaml"),
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=0.1, max=86400, help="Seconds per external process.")
    ] = 3600,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Back up a PostgreSQL service to an already initialized Restic repository."""
    execute_backup_command(
        "backup",
        service,
        config,
        state_dir,
        timeout,
        as_json,
        check_profile,
        capture_evidence,
        sign_receipt,
    )


@app.command()
def snapshots(
    service: str,
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("finrecover.yaml"),
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=0.1, max=86400, help="Seconds per external process.")
    ] = 60,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List curated snapshot IDs and timestamps for one configured service."""
    execute_backup_command("snapshots", service, config, state_dir, timeout, as_json)


def show_jobs(service: str | None, state_dir: Path | None, limit: int, as_json: bool) -> None:
    from finrecover.history import RECOVERY_FIELDS, HistoryError, read_jobs, valid_service

    command = "status" if service is None else "history"
    if service is not None and not valid_service(service):
        report(command, False, ["Invalid service name."], as_json)
        raise typer.Exit(2)
    try:
        state = controller_state(state_dir)
        jobs, truncated = read_jobs(state, service, limit)
    except HistoryError as exc:
        report(command, False, [str(exc)], as_json)
        raise typer.Exit(1) from None
    except OSError:
        report(command, False, ["Cannot access local state."], as_json)
        raise typer.Exit(1) from None
    if as_json:
        result = {"jobs": jobs, "truncated": truncated}
        typer.echo(json.dumps({"command": command, "ok": True, "result": result}))
        return
    if not jobs:
        typer.echo("No matching jobs recorded.")
    for job in jobs:
        typer.echo(
            f"{job['started_at']}  {job['service']}  {job['operation']}  "
            f"{job['status']}  job_id={job['job_id']}"
        )
        for key in (
            "finished_at",
            "elapsed_ms",
            "failure_code",
            "snapshot_id",
            "archive_bytes",
            "archive_sha256",
            *RECOVERY_FIELDS,
        ):
            if job.get(key) is not None:
                typer.echo(f"  {key}={job[key]}")
    if any(job["status"] == "running" for job in jobs):
        typer.echo("Running is the last recorded state. Worker activity is unknown.")
    if truncated:
        typer.echo("More records exist beyond this limit.")


@app.command()
def history(
    service: str,
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=100, help="Maximum jobs to return.")] = 20,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Read recorded jobs for SERVICE, newest first. No credentials required."""
    show_jobs(service, state_dir, limit, as_json)


@app.command()
def status(
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    limit: Annotated[int, typer.Option(min=1, max=100, help="Maximum services to return.")] = 20,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show the latest recorded job per service by name. Running does not prove liveness."""
    show_jobs(None, state_dir, limit, as_json)


def execute_recovery(
    command: str,
    service_name: str,
    snapshot: str | None,
    image: str | None,
    keep: bool,
    config: Path,
    state_dir: Path | None,
    timeout: float,
    report_path: Path | None,
    as_json: bool,
) -> None:
    import math
    import signal

    from finrecover.docker_recovery import STEPS, new_report, recover, write_report
    from finrecover.history import HistoryError
    from finrecover.process import OperationError

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    result = new_report(service_name)
    code = 0
    try:
        if not math.isfinite(timeout):
            raise ConfigError(["Timeout must be a finite number of seconds."])
        settings = load_config(config)
        service = next((s for s in settings.services if s.name == service_name), None)
        if service is None:
            raise ConfigError(
                ["Unknown service; select a service name declared in the configuration."]
            )
        recover(
            settings,
            service,
            controller_state(state_dir),
            snapshot=snapshot,
            image=image,
            keep=keep,
            timeout=timeout,
            report=result,
        )
    except ConfigError as exc:
        result["failure"] = "; ".join(exc.messages)
        code = 2
    except (OperationError, HistoryError) as exc:
        result.setdefault("failure", str(exc))
        code = 1
    except OSError:
        result["failure"] = "Local I/O failed; check private state permissions and free disk space."
        code = 1
    except KeyboardInterrupt:
        result["failure"] = "Interrupted; the recovery drill did not complete."
        code = 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    if result["status"] != "passed" and not any(
        check["status"] == "failed" for check in result["checks"].values()
    ):
        step = next((n for n in STEPS if result["checks"][n]["status"] == "not_run"), None)
        if step:
            result["checks"][step] = {"status": "failed"}
    if report_path is not None:
        try:
            write_report(result, report_path)
        except OSError:
            typer.echo("Could not write the report file.", err=True)
            code = code or 1
    if as_json:
        typer.echo(json.dumps({"command": command, "ok": code == 0, "result": result}))
    else:
        for name, check in result["checks"].items():
            typer.echo(f"{name:<25} {check['status'].upper().replace('_', ' ')}")
        if result["status"] == "passed":
            typer.echo(
                f"Restore {result['restore_total_seconds']}s, "
                f"verification {result['verification_seconds']}s "
                f"(snapshot {result['snapshot_id'][:12]}, image {result['image']})."
            )
        if "failure" in result:
            typer.echo(result["failure"], err=True)
        container = result.get("container")
        if container:
            typer.echo(f"Container kept: {container['name']}")
            typer.echo(f"  connect: {container['connect']}")
            typer.echo(f"  remove:  {container['remove']}")
        elif result.get("container_removed") is False:
            typer.echo(
                "Could not remove the disposable container; "
                "run: docker ps -a --filter label=io.finrecover.disposable=true",
                err=True,
            )
    raise typer.Exit(code if code else (0 if result["status"] == "passed" else 1))


SnapshotOption = Annotated[
    str | None,
    typer.Option("--snapshot", help="Full 64-hex snapshot ID. Default: latest for the service."),
]
ImageOption = Annotated[
    str | None,
    typer.Option(
        "--image", help="PostgreSQL Docker image. Default: postgres:<major of the dumped server>."
    ),
]
ReportOption = Annotated[
    Path | None, typer.Option("--report", help="Also write the JSON report to this file.")
]


@app.command()
def verify(
    service: str,
    snapshot: SnapshotOption = None,
    image: ImageOption = None,
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("finrecover.yaml"),
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=1, max=86400, help="Seconds for the whole drill.")
    ] = 3600,
    report_path: ReportOption = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Restore a snapshot into a disposable Docker container, verify it, then remove it."""
    execute_recovery(
        "verify", service, snapshot, image, False, config, state_dir, timeout, report_path, as_json
    )


@app.command()
def restore(
    service: str,
    snapshot: SnapshotOption = None,
    image: ImageOption = None,
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("finrecover.yaml"),
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=1, max=86400, help="Seconds for the whole drill.")
    ] = 3600,
    report_path: ReportOption = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Restore and verify like `verify`, but keep the container for inspection.

    Only a new, network-less Docker container is ever written to. Existing
    databases, including the backup source, are never a restore target.
    """
    execute_recovery(
        "restore", service, snapshot, image, True, config, state_dir, timeout, report_path, as_json
    )
