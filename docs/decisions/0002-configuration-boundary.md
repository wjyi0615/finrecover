# ADR 0002: strict configuration and local readiness checks

Status: implemented in the Phase 1 proposal, tracked by
[Issue #3](https://github.com/wjyi0615/finrecover/issues/3).

## Decision

Keep the existing Typer app and add two concrete modules: `config.py` owns schema,
safe YAML loading, environment-reference checks and template creation; `doctor.py`
owns fixed executable version probes. CLI callbacks own output and exit codes.

An alternative generic configuration/provider framework would add indirection and
future engine contracts without a second implementation. Explicit models and
functions cover the present PostgreSQL/Restic configuration with less state.
The shared Pydantic base only centralizes strict/extra/frozen/error settings.

Pydantic is now a direct dependency for schema validation (previously transitive).
PyYAML is added for its SafeLoader; a small subclass rejects duplicate mapping
keys. A bounded parser-event pass rejects aliases and excessive depth before
object construction. SafeLoader handles tags and value construction. Unknown
settings fail instead of being ignored. No Pydantic Settings package is needed.

Credential values stay outside the model. Environment checks verify presence and
nonblank values only. Safe errors are built from known field names and fixed
messages; even arbitrary keys and validation error context may contain secrets.
The console entry point catches Typer parser errors before they can echo unknown
arguments, using Typer's public exception API available in the tested 0.29.3 version.

`init` writes a private temporary template in the destination directory, flushes
it, then hard-links it to the destination. Link creation fails if anything already
exists there. This avoids both overwrite races and partially published files;
the tradeoff is requiring a local filesystem with hard-link support.

Doctor checks installed executables with fixed arguments and timeouts, not a
generic subprocess framework. Docker/Compose are optional; PostgreSQL clients
and Restic are required for the planned local backup workflow. A successful probe
is not evidence of connectivity, compatibility or recovery safety.

## Limits

Local OS, parent directories, PATH executables and process environment are trusted.
Windows, YAML aliases/merge keys and automatic .env loading are unsupported.
No database connection or destructive operation is introduced. Recovery target
identity and isolation checks remain a prerequisite of the later restore feature.
