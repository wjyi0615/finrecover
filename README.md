# FinRecover

**Don't just back up. Be ready to recover.**

FinRecover is an experimental Python CLI. It backs up PostgreSQL into encrypted
Restic snapshots, then restores a backup into a fresh, isolated database to check
that the data that comes back is the data that was backed up.

Restic can prove that snapshot files are intact. It cannot prove that the
database restores, or that it restores to the right point. FinRecover compares
the restored schema and row hashes with expectations recorded at backup time.

[한국어](README.ko.md) · [Roadmap](ROADMAP.md) · [Architecture](docs/architecture.md)

## Is my backup any good?

```sh
finrecover backup shop
finrecover verify shop
```

```text
shop  d9c5feb990d7  2026-12-23T12:46:11.011169+00:00

Backup integrity         PASS
Restore in container     PASS   PostgreSQL 16, 4.0s
Compare with backup      PASS   4 tables, 1,020,105 rows

VERIFIED
```

`verify` restores the backup into a throwaway PostgreSQL container with no network,
compares every table with what was recorded at backup time, and removes the container.
It never connects to your database and has no option to choose a restore target.

## Set up

You need Python 3.12+, [uv](https://docs.astral.sh/uv/getting-started/installation/), Docker,
[Restic](https://restic.net) and the PostgreSQL client tools. FinRecover is not on PyPI yet,
so run it from a checkout:

```sh
uv sync --locked
uv run finrecover init      # writes finrecover.yaml, which names environment variables
export DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require'
export RESTIC_REPOSITORY=/path/to/repository RESTIC_PASSWORD=...
restic init                 # once, for a new repository
uv run finrecover doctor
```

No database at hand? `./demo/run-recovery-drill.sh` needs only Docker. See the
[synthetic drill](demo/README.md).

## What works today

| Capability | Status |
| --- | --- |
| `backup`, `snapshots`: PostgreSQL dumps in encrypted Restic snapshots | Supported |
| `verify`: restore into a disposable container and compare | Supported |
| `status`, `history`: job records in local SQLite | Supported |
| Restore into an existing server | Not available ([#7](https://github.com/wjyi0615/finrecover/issues/7)) |

This is experimental software. Do not make it your only backup of production data.
`verify` does not cover extensions outside the official image, roles and grants, or
large object contents. See [the full limits](docs/backup.md#verify-a-backup).

## How it works

```mermaid
flowchart LR
  S[(Your PostgreSQL)] -->|one snapshot| D[pg_dump + fingerprint]
  D -->|encrypted| R[(Restic repository)]
  R -->|SHA-256 checked| C[(Throwaway container<br/>no network)]
  C -->|same queries| V{Fingerprints match?}
```

## Design decisions

- [Small synchronous CLI first](docs/decisions/0001-minimal-cli.md): a server and queue are not needed to establish correctness.
- [Stage the dump before upload](docs/decisions/0003-backup-boundary.md): costs disk space and a hash pass, but proves `pg_dump` succeeded before uploading.
- [No database writes without independent authorization](docs/decisions/0004-restore-authorization.md): a snapshot identifies bytes, not who produced them.
- [One conditional update per job record](docs/decisions/0005-local-job-history.md): two finishers cannot both claim a job.
- [A fresh cluster per trial](docs/decisions/0007-closed-allocation.md): never adopt an existing or ambiguous server as a restore target.
- [Verify in a disposable container](docs/decisions/0010-disposable-verify.md): the tool creates its own target, so it cannot write to yours.

All decisions are in [docs/decisions](docs/decisions/).

## Contributing and security

Read [CONTRIBUTING.md](CONTRIBUTING.md), [AGENTS.md](AGENTS.md),
[SECURITY.md](SECURITY.md) and [the conduct policy](CODE_OF_CONDUCT.md).
Keep production configuration, credentials, dumps and operation logs out of Git.
Security boundaries and known risks are in [docs/security.md](docs/security.md).

Licensed under [Apache-2.0](LICENSE). Dependency and external-tool licenses are
listed in [docs/dependencies.md](docs/dependencies.md).
