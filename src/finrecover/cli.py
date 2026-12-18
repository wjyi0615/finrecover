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


class RecoveryCancelled(ConfigError):
    """The operator declined the confirmation prompt."""


def execute_recovery(
    command: str,
    service_name: str,
    config: Path,
    state_dir,
    timeout: float,
    report_path: Path | None,
    as_json: bool,
    runner,
    steps,
    target: str,
    confirm=None,
) -> None:
    import math
    import signal

    from finrecover.docker_recovery import mark_failed, new_report, write_report
    from finrecover.history import HistoryError
    from finrecover.process import OperationError

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    result = new_report(service_name, steps, target)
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
        if confirm is not None:
            confirm(service)
        runner(settings, service, controller_state(state_dir), timeout=timeout, report=result)
    except RecoveryCancelled as exc:
        result["status"] = "cancelled"
        result["failure"] = "; ".join(exc.messages)
        code = 1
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
        result["failure"] = "Interrupted; recovery did not complete."
        code = 1
    finally:
        signal.signal(signal.SIGTERM, previous)
    if result["status"] == "failed":
        mark_failed(result)
    if report_path is not None:
        try:
            write_report(result, report_path)
        except OSError:
            typer.echo("Could not write the report file.", err=True)
            code = code or 1
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "command": command,
                    "ok": code == 0 and result["status"] == "passed",
                    "result": result,
                }
            )
        )
    else:
        for name, check in result["checks"].items():
            typer.echo(f"{name:<25} {check['status'].upper().replace('_', ' ')}")
        if result["status"] == "passed":
            where = result.get("image") or result.get("database", {}).get("location")
            typer.echo(
                f"Restore {result['restore_total_seconds']}s, "
                f"verification {result['verification_seconds']}s "
                f"(snapshot {result['snapshot_id'][:12]}, {where})."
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
        database = result.get("database") or {}
        if result["status"] == "passed" and database:
            typer.echo(f"Recovered into new database {database['location']}.")
            typer.echo(
                "Check it, then point your application at this database. "
                "The original database was not changed."
            )
        elif database.get("dropped"):
            typer.echo(f"Dropped the empty database {database['name']} created by this run.")
        elif database and "verification_id" in result:
            typer.echo(
                f"Restored data was kept in {database['location']} for inspection.", err=True
            )
    raise typer.Exit(code if code else (0 if result["status"] == "passed" else 1))


SnapshotOption = Annotated[
    str | None,
    typer.Option("--snapshot", help="Full 64-hex snapshot ID. Default: latest for the service."),
]
BeforeOption = Annotated[
    str | None,
    typer.Option(
        "--before",
        help="Use the latest snapshot taken before this ISO time, e.g. 2026-12-18T09:00 "
        "(local time unless an offset is given). Useful to pick a point before an incident.",
    ),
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
ConfigOption = Annotated[Path, typer.Option("--config", "-c")]
StateOption = Annotated[Path | None, typer.Option(help="Private controller state directory.")]
TimeoutOption = Annotated[
    float, typer.Option(min=1, max=86400, help="Seconds for the whole operation.")
]
JsonOption = Annotated[bool, typer.Option("--json")]


def _docker(
    command,
    service,
    snapshot,
    before,
    image,
    keep,
    config,
    state_dir,
    timeout,
    report_path,
    as_json,
):
    from finrecover.docker_recovery import STEPS, recover

    def runner(settings, svc, state, **kwargs):
        recover(
            settings, svc, state, snapshot=snapshot, before=before, image=image, keep=keep, **kwargs
        )

    execute_recovery(
        command,
        service,
        config,
        state_dir,
        timeout,
        report_path,
        as_json,
        runner,
        STEPS,
        "disposable-docker",
    )


@app.command()
def verify(
    service: str,
    snapshot: SnapshotOption = None,
    before: BeforeOption = None,
    image: ImageOption = None,
    config: ConfigOption = Path("finrecover.yaml"),
    state_dir: StateOption = None,
    timeout: TimeoutOption = 3600,
    report_path: ReportOption = None,
    as_json: JsonOption = False,
) -> None:
    """Restore a snapshot into a disposable Docker container, verify it, then remove it."""
    _docker(
        "verify",
        service,
        snapshot,
        before,
        image,
        False,
        config,
        state_dir,
        timeout,
        report_path,
        as_json,
    )


@app.command()
def restore(
    service: str,
    snapshot: SnapshotOption = None,
    before: BeforeOption = None,
    image: ImageOption = None,
    config: ConfigOption = Path("finrecover.yaml"),
    state_dir: StateOption = None,
    timeout: TimeoutOption = 3600,
    report_path: ReportOption = None,
    as_json: JsonOption = False,
) -> None:
    """Restore and verify like `verify`, but keep the container for inspection.

    Only a new, network-less Docker container is written to.
    """
    _docker(
        "restore",
        service,
        snapshot,
        before,
        image,
        True,
        config,
        state_dir,
        timeout,
        report_path,
        as_json,
    )


@app.command()
def recover(
    service: str,
    database: Annotated[
        str | None,
        typer.Option(
            "--database",
            help="Name of the NEW database to create. Default: <service>_restored_<UTC time>.",
        ),
    ] = None,
    snapshot: SnapshotOption = None,
    before: BeforeOption = None,
    keep_owners: Annotated[
        bool,
        typer.Option(
            "--keep-owners",
            help="Restore original owners and grants (those roles must exist on the target).",
        ),
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
    config: ConfigOption = Path("finrecover.yaml"),
    state_dir: StateOption = None,
    timeout: TimeoutOption = 3600,
    report_path: ReportOption = None,
    as_json: JsonOption = False,
) -> None:
    """Recover a snapshot into a NEW database on the server in the recovery target_env.

    Existing databases are never written to: the run refuses if the database
    name already exists. Point your application at the new database afterwards.
    """
    from finrecover.server_recovery import STEPS, recover_to_server

    def confirm(svc):
        if yes:
            return
        if as_json:
            raise ConfigError(["Use --yes with --json; recover asks for confirmation."])
        target = database or "a new <service>_restored_<time> database"
        point = (
            f"snapshot {snapshot[:12]}"
            if snapshot
            else (f"latest snapshot before {before}" if before else "latest snapshot")
        )
        typer.echo(
            f"Recover {point} of {svc.name} into {target} on the server in "
            f"${svc.recovery.target_env}. Existing databases are not changed."
        )
        if not typer.confirm("Continue?", default=False):
            raise RecoveryCancelled(["Recovery cancelled; nothing was changed."])

    def runner(settings, svc, state, **kwargs):
        recover_to_server(
            settings,
            svc,
            state,
            database=database,
            snapshot=snapshot,
            before=before,
            keep_owners=keep_owners,
            **kwargs,
        )

    execute_recovery(
        "recover",
        service,
        config,
        state_dir,
        timeout,
        report_path,
        as_json,
        runner,
        STEPS,
        "new-database",
        confirm,
    )
