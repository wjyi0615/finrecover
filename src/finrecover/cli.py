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
    help="FinRecover — is restored or migrated data the same as the original? Experimental.",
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
    """Check Python/platform and backup tools; Docker is needed only by verify."""
    checks = inspect_environment()
    ready = all(check["status"] == "ok" for check in checks if check["required"])
    if as_json:
        typer.echo(json.dumps({"command": "doctor", "ok": ready, "checks": checks}))
    else:
        for check in checks:
            requirement = "required" if check["required"] else "for verify"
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
    fingerprint: bool = True,
    snapshot: str | None = None,
    into: str = "",
    server: str | None = None,
) -> None:
    import math
    import signal

    from finrecover.backup import backup_service, list_snapshots
    from finrecover.history import HistoryError
    from finrecover.process import OperationError
    from finrecover.recheck import VERIFIED, verify_backup
    from finrecover.restore import RESTORED, restore_backup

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
            result = backup_service(settings, service, state, timeout, fingerprint=fingerprint)
        elif command == "verify":
            result = verify_backup(settings, service, state, timeout, snapshot)
        elif command == "restore":
            result = restore_backup(settings, service, state, timeout, into, server, snapshot)
        else:
            result = list_snapshots(settings, service, state, timeout)
        ok = True
        if command in ("verify", "restore"):
            ok = result["outcome"] in (VERIFIED, RESTORED)
        if as_json:
            typer.echo(json.dumps({"command": command, "ok": ok, "result": result}))
        elif command == "verify":
            show_verification(result)
        elif command == "restore":
            show_restore(result)
        else:
            # Only curated output, never repository paths/credentials/raw tool messages.
            typer.echo(json.dumps(result, indent=2))
        if not ok:
            # 3 means that the backup could not be judged, not that it is bad.
            inconclusive = result.get("outcome") in ("RESTORED_ONLY", "UNSUPPORTED")
            raise typer.Exit(3 if inconclusive else 1)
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
        report(command, False, [f"Operation interrupted; {command} is unconfirmed."], as_json)
        raise typer.Exit(1) from None
    finally:
        signal.signal(signal.SIGTERM, previous)


def show_verification(result: dict) -> None:
    def step(name: str, status: str, detail: str = "") -> None:
        typer.echo(f"{name:<24} {status:<6} {detail}".rstrip())

    outcome = result["outcome"]
    typer.echo(f"{result['service']}  {result['snapshot_id'][:12]}  {result['snapshot_time']}\n")
    step("Backup integrity", "PASS")
    if "restore_seconds" in result:
        major, seconds = result["postgres_major"], result["restore_seconds"]
        step("Restore in container", "PASS", f"PostgreSQL {major}, {seconds:.1f}s")
        if outcome == "VERIFIED":
            detail = f"{result['tables']} tables, {result['rows']:,} rows"
            step("Compare with backup", "PASS", detail)
        else:
            step("Compare with backup", "FAIL" if outcome == "FAILED" else "SKIP")
    else:
        step("Restore in container", "FAIL" if outcome == "FAILED" else "SKIP")
    for difference in result["differences"]:
        typer.echo(f"  - {difference}")
    typer.echo(f"\n{outcome}")
    if "message" in result:
        typer.echo(result["message"])


def show_comparison(first: str, second: str, result: dict) -> None:
    for table in result["tables"]:
        left, right = table["rows"]
        counts = f"{left:,} rows" if left == right else f"{left} vs {right} rows"
        typer.echo(f"{'same' if table['same'] else 'DIFFERENT':<10} {table['table']}  {counts}")
        if table.get("skipped"):
            typer.echo(f"           not compared: {', '.join(table['skipped'])}")
        if table["same"]:
            continue
        if table["note"]:
            typer.echo(f"           {table['note']}")
        for kind, text in (
            ("only_first", f"only in {first}"),
            ("only_second", f"only in {second}"),
            ("changed", "contents differ"),
        ):
            for key in table[kind]:
                typer.echo(f"           {text}: {key}")
    for difference in result["schema"]:
        typer.echo(f"note: {difference}")
    different = sum(not table["same"] for table in result["tables"])
    total = len(result["tables"])
    typer.echo("")
    if different:
        typer.echo(f"DIFFERENT ({different} of {total} tables)")
    elif result["complete"]:
        typer.echo(f"SAME ({total} tables)")
    else:
        typer.echo("INCOMPLETE: no difference found, but some columns were not compared")


@app.command()
def compare(
    first: Annotated[str, typer.Argument(help="Environment variable with the first URI.")],
    second: Annotated[str, typer.Argument(help="Environment variable with the second URI.")],
    limit: Annotated[int, typer.Option(min=0, max=1000, help="Rows to list per table.")] = 10,
    schema: Annotated[
        str | None,
        typer.Option(help="PostgreSQL schema to use when the other side is MySQL or MariaDB."),
    ] = None,
    timezone: Annotated[
        str | None,
        typer.Option(help="Zone of date and time columns that became zoned, e.g. Asia/Seoul."),
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=0.1, max=86400, help="Seconds per query or snapshot.")
    ] = 3600,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check that two databases hold the same rows. Read-only.

    Works with PostgreSQL, MySQL and MariaDB, in any combination.

    Takes the NAMES of environment variables, so passwords stay out of the process list.
    Stop writes, or let replication catch up, before comparing. Prints primary keys.
    """
    from finrecover.compare import compare_databases
    from finrecover.process import OperationError

    try:
        result = compare_databases(first, second, timeout, limit, schema, timezone)
    except ConfigError as exc:
        report("compare", False, exc.messages, as_json)
        raise typer.Exit(2) from None
    except (OperationError, OSError) as exc:
        message = str(exc) if isinstance(exc, OperationError) else "Local I/O failed."
        report("compare", False, [message], as_json)
        # Never 1, which means that the data differs.
        raise typer.Exit(3) from None
    if as_json:
        ok = result["same"] and result["complete"]
        typer.echo(json.dumps({"command": "compare", "ok": ok, "result": result}))
    else:
        show_comparison(first, second, result)
    if not result["same"]:
        raise typer.Exit(1)
    raise typer.Exit(0 if result["complete"] else 3)


def show_restore(result: dict) -> None:
    typer.echo(f"{result['service']}  {result['snapshot_id'][:12]}  {result['snapshot_time']}\n")
    typer.echo(f"Restored into {result['database']}  {result['restore_seconds']:.1f}s")
    if "rows" in result:
        typer.echo(f"Compared with backup  {result['tables']} tables, {result['rows']:,} rows")
    for difference in result["differences"]:
        typer.echo(f"  - {difference}")
    typer.echo(f"\n{result['outcome']}")
    for note in (result["message"], *result["warnings"]):
        typer.echo(note)


@app.command()
def restore(
    service: str,
    into: Annotated[str, typer.Option(help="Name of the new database. It must not exist.")],
    server: Annotated[
        str | None,
        typer.Option(help="Environment variable with the server URI. Default: the source server."),
    ] = None,
    snapshot: Annotated[
        str | None, typer.Option(help="Snapshot ID or unique prefix. Default: the newest.")
    ] = None,
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("finrecover.yaml"),
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=0.1, max=86400, help="Seconds per external process.")
    ] = 3600,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Restore a backup into a NEW database on a server and compare it with the original.

    Never overwrites: it stops if the database exists. You switch the application over yourself.
    The backup's SQL runs on the server, so use only repositories that you trust.
    """
    execute_backup_command(
        "restore",
        service,
        config,
        state_dir,
        timeout,
        as_json,
        snapshot=snapshot,
        into=into,
        server=server,
    )


@app.command()
def verify(
    service: Annotated[
        str | None,
        typer.Argument(help="Service in finrecover.yaml. Omit when using --local or --file."),
    ] = None,
    local: Annotated[
        str | None,
        typer.Option(
            "--local",
            metavar="PATH",
            help="Verify a pg_dump file on this machine, e.g. ./shop.dump. Needs neither Restic "
            "nor a configuration file. The file itself is only read.",
        ),
    ] = None,
    file: Annotated[
        str | None,
        typer.Option(
            "--file",
            help="Verify a pg_dump file that another tool stored with Restic: its absolute "
            "path inside the snapshot, e.g. /shop.dump for `restic backup --stdin "
            "--stdin-filename shop.dump`. Uses RESTIC_REPOSITORY and RESTIC_PASSWORD* "
            "like restic itself; no configuration file is needed.",
        ),
    ] = None,
    host: Annotated[
        str | None, typer.Option(help="With --file: only snapshots from this host.")
    ] = None,
    tag: Annotated[
        str | None, typer.Option(help="With --file: only snapshots with this tag.")
    ] = None,
    track: Annotated[
        str | None,
        typer.Option(
            metavar="NAME",
            help="With --local or --file: remember row counts under this name and exit 4 when a "
            "later dump lost a table or many rows. Use the same name for every run.",
        ),
    ] = None,
    max_drop: Annotated[
        float | None,
        typer.Option(
            metavar="PERCENT",
            help="With --track: how far a table may shrink since the last accepted dump. "
            "Default: 20.",
        ),
    ] = None,
    ignore_table: Annotated[
        list[str] | None,
        typer.Option(
            metavar="PATTERN",
            help="With --track: a table that may shrink or disappear, e.g. 'public.sessions' or "
            "'public.events_*'. Repeatable.",
        ),
    ] = None,
    accept: Annotated[
        bool,
        typer.Option("--accept", help="With --track: take this dump as the new reference."),
    ] = False,
    snapshot: Annotated[
        str | None, typer.Option(help="Snapshot ID or unique prefix. Default: the newest.")
    ] = None,
    config: Annotated[Path, typer.Option("--config", "-c")] = Path("finrecover.yaml"),
    state_dir: Annotated[
        Path | None, typer.Option(help="Private controller state directory.")
    ] = None,
    timeout: Annotated[
        float, typer.Option(min=0.1, max=86400, help="Seconds per external process.")
    ] = 3600,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Restore a backup into a disposable local container and compare it with the original.

    Never connects to the source database or any existing server. Requires Docker.
    May download the official postgres image. With --file, Restic is used read-only.
    With --local, a dump file on this machine is checked and Restic is not used.
    With --track, the dump is also compared with the last accepted one of that name.
    """
    if track is None and (max_drop is not None or ignore_table or accept):
        message = "--max-drop, --ignore-table and --accept apply only with --track."
        report("verify", False, [message], as_json)
        raise typer.Exit(2)
    if track is not None and local is None and file is None:
        report("verify", False, ["--track applies only with --local or --file."], as_json)
        raise typer.Exit(2)
    tracking = None if track is None else (track, max_drop, ignore_table, accept)
    if local is not None:
        if any(value is not None for value in (service, file, host, tag, snapshot)):
            message = "--local takes no SERVICE, --file, --host, --tag or --snapshot."
            report("verify", False, [message], as_json)
            raise typer.Exit(2)
        execute_external(
            local, None, None, None, state_dir, timeout, as_json, local=True, tracking=tracking
        )
        return
    if file is not None:
        if service is not None:
            report("verify", False, ["Give either SERVICE or --file, not both."], as_json)
            raise typer.Exit(2)
        execute_external(file, snapshot, host, tag, state_dir, timeout, as_json, tracking=tracking)
        return
    if service is None or host is not None or tag is not None:
        message = "Give a SERVICE, or --local or --file for a backup made by another tool."
        if service is not None:
            message = "--host and --tag apply only with --file."
        report("verify", False, [message], as_json)
        raise typer.Exit(2)
    execute_backup_command(
        "verify", service, config, state_dir, timeout, as_json, snapshot=snapshot
    )


def execute_external(
    file, snapshot, host, tag, state_dir, timeout, as_json, local=False, tracking=None
) -> None:
    import math
    import signal

    from finrecover.external import RESTORABLE, verify_external, verify_local
    from finrecover.process import OperationError
    from finrecover.track import DEFAULT_MAX_DROP, SHRUNK, Track

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    try:
        if not math.isfinite(timeout):
            raise ConfigError(["Timeout must be a finite number of seconds."])
        state = controller_state(state_dir)
        track = None
        if tracking:
            name, max_drop, ignore, accept = tracking
            limit = DEFAULT_MAX_DROP if max_drop is None else max_drop
            track = Track(name, limit, tuple(ignore or ()), accept)
        if local:
            result = verify_local(file, state, timeout, track)
        else:
            result = verify_external(file, state, timeout, snapshot, host, tag, track)
        ok = result["outcome"] == RESTORABLE
        if as_json:
            typer.echo(json.dumps({"command": "verify", "ok": ok, "result": result}))
        else:
            show_external(result)
        if not ok:
            raise typer.Exit({"UNSUPPORTED": 3, SHRUNK: 4}.get(result["outcome"], 1))
    except ConfigError as exc:
        report("verify", False, exc.messages, as_json)
        raise typer.Exit(2) from None
    except OperationError as exc:
        report("verify", False, [str(exc)], as_json)
        raise typer.Exit(1) from None
    except OSError:
        report(
            "verify",
            False,
            ["Local I/O failed; check private state permissions and free disk space."],
            as_json,
        )
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        report("verify", False, ["Operation interrupted; verify is unconfirmed."], as_json)
        raise typer.Exit(1) from None
    finally:
        signal.signal(signal.SIGTERM, previous)


def show_external(result: dict) -> None:
    def step(name: str, status: str, detail: str = "") -> None:
        typer.echo(f"{name:<24} {status:<6} {detail}".rstrip())

    outcome = result["outcome"]
    if "snapshot_id" in result:
        source = "Read from Restic"
        origin = f"{result['snapshot_id'][:12]}  {result['snapshot_time']}"
    else:
        source, origin = "Read local file", result["modified"]
    typer.echo(f"{result['file']}  {origin}\n")
    step(source, "PASS", f"{result['format']} dump" if "format" in result else "")
    if "restore_seconds" in result:
        major, seconds = result["postgres_major"], result["restore_seconds"]
        step("Restore in container", "PASS", f"PostgreSQL {major}, {seconds:.1f}s")
        if outcome in ("RESTORABLE", "SHRUNK"):
            detail = f"{result['tables']} tables, {result['rows']:,} rows"
            step("Compare with dump", "PASS", detail)
        else:
            step("Compare with dump", "FAIL")
    elif "postgres_major" not in result:
        step("Read dump", "FAIL" if outcome == "FAILED" else "SKIP")
    else:
        step("Restore in container", "FAIL" if outcome == "FAILED" else "SKIP")
    for difference in result["differences"]:
        typer.echo(f"  - {difference}")
    if "track" in result:
        track = result["track"]
        if track["previous"] is None:
            detail = f"not compared; row counts saved as '{track['name']}'"
            step("Compare with last dump", "SKIP", detail)
        else:
            status = "FAIL" if track["drops"] else "PASS"
            step("Compare with last dump", status, track["previous"])
        for drop in track["drops"]:
            typer.echo(f"  - {drop}")
    typer.echo(f"\n{outcome}")
    typer.echo(result["message"])


@app.command()
def backup(
    service: str,
    fingerprint: Annotated[
        bool,
        typer.Option(
            "--fingerprint/--no-fingerprint",
            help="Record row counts and hashes for later comparison. Reads each table once more.",
        ),
    ] = True,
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
        fingerprint,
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
