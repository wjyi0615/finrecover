# FinRecover

**Don't just back up. Be ready to recover.**

Lightweight, self-hosted, agentless-first infrastructure operations, focused on
recovery readiness. FinRecover aims to connect PostgreSQL tools and Restic into
one auditable backup and isolated recovery workflow without changing application code.

**Experimental — Phase 0.** This development scaffold supports only CLI help and
version output. Backup, restore, configuration validation and job history are
planned, not implemented. Do not use this version to protect production data.

[한국어](README.ko.md) · [Roadmap](ROADMAP.md) · [Architecture](docs/architecture.md)

## Development quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
From a checkout of this branch:

```sh
uv sync --locked --group dev
uv run --locked finrecover --help
uv run --locked finrecover --version
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
uv build --no-sources
```

No PostgreSQL server, Docker, credentials or Restic repository is needed for Phase 0.
The bare `finrecover` command displays help. Help/version exit with 0; unsupported
commands/options exit with 2. This version does not offer operational JSON output.
The package is not published to PyPI. Do not assume `pip install finrecover`
installs this project.

## v0.1.0 target

- Strict YAML configuration using environment references for credentials.
- PostgreSQL logical dumps, encrypted Restic snapshots and snapshot listing.
- Restoration into a proven isolated, empty test database with post-restore checks.
- SQLite job history and single-controller, per-service operation locking.
- Synthetic PostgreSQL/Restic integration tests in Docker Compose.

See [testable requirements](docs/requirements-v0.1.md) and the
[recovery safety design](docs/recovery.md). Restic snapshot integrity does not
prove that a database or application can recover. FinRecover's intended value is
verified recovery evidence, not a replacement backup engine.

Linux AMD64 and ARM64 are the target platforms. The CI definition covers Python
3.12 and 3.13 on both Linux architectures; a workflow file is not evidence that CI
has run. Local execution and CI results are recorded in the PR. macOS is a
development environment, not a claim of Linux runtime validation.

## Contributing and security

Read [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md),
[SECURITY.md](SECURITY.md) and [the conduct policy](CODE_OF_CONDUCT.md).
Keep production configuration, credentials, dumps and operation logs out of Git.
Security boundaries and known risks are in [docs/security.md](docs/security.md).

Licensed under [Apache-2.0](LICENSE). Dependency and external-tool licenses are
listed in [docs/dependencies.md](docs/dependencies.md).
