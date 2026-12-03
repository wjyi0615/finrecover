# CLI and configuration — Phase 1

The init/validate/doctor commands create/check configuration and probe local tools.
They do not connect to databases or repositories and do not prove recovery safety.
Phase 2 backup/snapshots commands are documented separately in [backup.md](backup.md).

## Quick start

```sh
uv sync --locked --group dev
uv run --locked finrecover init
uv run --locked finrecover validate
uv run --locked finrecover doctor
```

`init` creates `finrecover.yaml` in the current directory. Before `validate`, set
the four referenced environment variables using your normal secret-management
workflow. Never put credentials in YAML or pass connection URLs as CLI arguments.
FinRecover does not automatically read `.env` files or expand `${...}` strings.
Until those variables are set, `validate` correctly exits with code 2.

```yaml
version: 1
services:
  - name: example-postgres
    type: postgresql
    connection_env: DATABASE_URL
    recovery:
      target_env: RECOVERY_DATABASE_URL
storage:
  type: restic
  repository_env: RESTIC_REPOSITORY
  password_env: RESTIC_PASSWORD
```

## Command contracts

| Command | Behavior |
| --- | --- |
| `finrecover` / `--help` | Display available commands without executing them |
| `finrecover --version` | Print installed version and exit, even before a supplied subcommand |
| `finrecover init [-c PATH] [--json]` | Write a complete template with private permissions; never overwrite an existing filesystem entry |
| `finrecover validate [-c PATH] [--json]` | Check YAML, schema, unique names and nonempty environment references |
| `finrecover doctor [--json]` | Probe local Python/platform and installed executable versions |

`-c` is short for `--config`; it belongs after `init` or `validate`.
There is no `--force` option. `init` needs an existing writable parent directory
on a filesystem supporting hard links. A private temporary file is flushed before
an atomic link publishes it; normal failures clean up the temporary file. A hard
process kill can leave a `.finrecover-*` temporary file, containing only the public
template. Existing files, directories and symlinks are never replaced.

Loading requires a regular UTF-8 file and rejects a final symlink or special file.
Parent directories and the local filesystem are trusted; this is not a sandbox
against a hostile host administrator. Output omits absolute paths and user data.

## Schema rules

- Required top-level fields: `version`, `services`, `storage`. Version is integer
  `1`; strings, floats and booleans are not silently converted.
- One to 100 services. Each requires `name`, `type`, `connection_env`, and
  `recovery.target_env`. Service type is exactly `postgresql`.
- Service names are unique, 1–63 characters, start with a lowercase ASCII letter,
  and contain only lowercase letters, digits, `_` and `-`.
- Storage requires `type: restic`, `repository_env`, and `password_env`.
- Environment references are names, 1–128 characters, matching
  `[A-Z_][A-Z0-9_]*`. Every referenced variable must exist and contain non-whitespace
  text. Values are not printed, stored in the model, or checked as connection URLs.
- All unknown fields at every level are rejected, including plaintext `password`,
  connection URLs, schedules and retention policies. These are not Phase 1 settings.
- Safe YAML parsing rejects duplicate keys, aliases, merge keys, unsafe tags,
  non-string mapping keys and multiple documents. Limit: 64 KiB and 16 nesting levels.

YAML syntax errors include line/column when available. Schema errors use known
field paths such as `services.0.connection_env`; arbitrary keys appear as
`<unknown>`. Raw input, Pydantic context and raw parser exceptions are never echoed.
The console entry point also replaces parser errors that could echo arbitrary
CLI arguments with a safe usage hint.

## Doctor

Required readiness checks: Python 3.12+, Linux/macOS ARM64 or AMD64, `pg_dump`,
`pg_restore`, `psql`, and `restic`. Docker and Docker Compose are optional demo
tools; their absence does not fail overall readiness. macOS is a development host.
Git, gh, uv, pytest and Ruff are developer tools, not installed-CLI requirements.

Each executable is found on the operator's trusted `PATH` and run with fixed
version arguments, no shell and a five-second timeout. Only a bounded numeric
version is displayed; stdout/stderr, paths, hostname and arbitrary OS information
are not exposed. Status is `ok`, `missing`, `timeout`, or `error`.

Checks are sequential (at most six five-second external probes). The executable
itself and its environment are trusted. No Docker daemon readiness or version
compatibility with a database server is inferred from a successful version probe.
Installed commands can pass while an actual database/repository is unreachable.

Install PostgreSQL client tools and Restic separately when needed, and add their
executables to `PATH`. Docker/Compose are only needed for later demo integration.
Use the [PostgreSQL](https://www.postgresql.org/download/),
[Restic](https://restic.readthedocs.io/en/stable/020_installation.html), and
[Docker](https://docs.docker.com/get-started/get-docker/) installation instructions.

## Automation and exit codes

| Code | Meaning |
| --- | --- |
| 0 | Command succeeded; optional doctor failures may still be listed |
| 1 | Operational failure, including inaccessible history, interruption or a failed required doctor check |
| 2 | Invalid command/options, invalid/missing configuration/env, or init destination exists |

Text validation/init errors go to stderr. With `--json`, command results and
handled errors are a single JSON object on stdout; scripts must still inspect the
exit code. Help/version remain text. Parser errors use `command: "cli"`.

```json
{"command":"validate","ok":false,"messages":["services.0.connection_env: Referenced environment variable is missing or blank."]}
```

`init`/`validate` return `command`, `ok`, `messages`. `doctor` returns `command`,
`ok`, `checks`; each check has `name`, `required`, `status`, and `detail` or `version`.
See [local job queries](backup.md#query-local-jobs) for history and status output.
Messages are for humans, not stable error identifiers. No resolved secrets or
service connection details are serialized. The interface remains experimental.

Doctor currently buffers stdout/stderr in memory. The five-second timeout limits
execution time, not output bytes or peak memory. With trusted local executables
and fixed version probes, Phase 1 keeps the simple subprocess implementation.
A faulty executable can still exhaust memory. Before accepting untrusted tools or
long-running commands, introduce bounded streaming with termination and cleanup;
truncating output after capture would not provide that protection.
