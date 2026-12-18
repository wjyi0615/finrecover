# FinRecover

**Don't just back up. Be ready to recover.**

FinRecover is an experimental Python CLI. It backs up PostgreSQL into encrypted
Restic snapshots, then restores a backup into a fresh, isolated database to check
that the data that comes back is the data that was backed up.

Restic can prove that snapshot files are intact. It cannot prove that the
database restores, or that it restores to the right point. FinRecover compares
the restored schema and row hashes with expectations recorded at backup time.

[한국어](README.ko.md) · [Roadmap](ROADMAP.md) · [Architecture](docs/architecture.md)

## Try a recovery drill on one machine

Start Docker and run this from a checkout. No database, credentials or configuration required.

```sh
./demo/run-recovery-drill.sh
cat recovery-report.json
```

```text
PostgreSQL backup         PASS
Encrypted snapshot        PASS
Isolated restore          PASS
Schema verification       PASS
Data hash verification    PASS
Source preservation       PASS
Restored stock: 13 units   |   Source after later receipt: 20 units
```

The [synthetic drill](demo/README.md) backs up a ledger holding **13 units**, adds
7 more to the source only, and restores the snapshot. The restore must show 13,
not the source's current 20, so an accidental copy of the live database fails.
A changed row also fails, even when the balance still matches. It accepts no
external backup or target. CI runs this command on Linux x86-64 and ARM64 for
every pull request and push to main ([example run](https://github.com/wjyi0615/finrecover/actions/runs/48065410094)).
The guide also covers native macOS setup without Docker.

## What works today

| Capability | Status |
| --- | --- |
| `init`, `validate`, `doctor`: strict YAML, credentials only as environment references | Supported |
| `backup`, `snapshots`: PostgreSQL custom dump into encrypted Restic snapshots | Supported |
| `status`, `history`: per-service job records in local SQLite | Supported |
| Interrupted backup handling: the next run inspects unfinished work under a lock | Supported |
| `verify`: restore your snapshot into a disposable Docker container, check schema and row counts, then remove it | Supported (Docker required) |
| `restore`: same as `verify` but keeps the container for inspection | Supported (Docker required) |
| `recover`: restore a snapshot into a NEW database on your server and verify it; never overwrites | Supported (needs `psql`, `pg_restore`, `CREATEDB`) |
| Data hash verification against backup-time hashes | Only for backups taken with `--capture-evidence` (PostgreSQL 15 integer profile) |

Do not use this version as your only protection for production data. It is not published to PyPI.

## Verify your own backup

After `backup` has stored at least one snapshot, start Docker and run:

```sh
finrecover verify SERVICE --report recovery-report.json
```

```text
Archive integrity         PASSED
Disposable target         PASSED
Database restore          PASSED
Schema verification       PASSED
Row count verification    PASSED
Data hash verification    SKIPPED
Restore 1.64s, verification 0.328s (snapshot eb67e0f89226, image postgres:16).
```

The restore target is always a new container with no network, created for this
run and removed afterwards. Your source database is never contacted. Use `--snapshot ID` to pick an older
snapshot and `--image` to override the `postgres:<major>` image read from the
archive. `finrecover restore SERVICE` does the same but keeps the container and
prints how to connect to it. See [ADR 0010](docs/decisions/0010-docker-recovery-target.md).

## Recover after an incident

`recover` puts the data back on a real server, always into a new database:

```sh
export RECOVERY_DATABASE_URL='postgresql://restorer:...@db2.internal:5432/postgres'
finrecover recover SERVICE --before 2026-12-18T09:00   # last snapshot before the incident
```

```text
Archive integrity         PASSED
New database              PASSED
Database restore          PASSED
Schema verification       PASSED
Row count verification    PASSED
Data hash verification    SKIPPED
Recovered into new database db2.internal:5432/shop_restored_20261218152748.
Check it, then point your application at this database. The original database was not changed.
```

The run refuses if the database name already exists, and drops only the empty
database it created if `pg_restore` fails. The recovery user needs `CREATEDB`.
Objects are owned by that user unless you pass `--keep-owners`. See
[ADR 0011](docs/decisions/0011-recover-into-new-database.md).

Recovery is only possible if the backups survive the incident. Against
ransomware, keep the Restic repository where the database host cannot delete
it, for example an append-only REST server or S3 with Object Lock, and store
the repository password outside that host.

## How the drill works

```mermaid
flowchart LR
  S[(Source PostgreSQL)] -->|pg_dump custom| A[Private archive + signed receipt]
  A -->|restic backup| R[(Encrypted Restic repository)]
  R -->|retrieve and check signature| L[Restricted loader<br/>one transaction]
  L --> T[(Fresh cluster<br/>private socket, no TCP)]
  T --> V[Separate read-only verifier<br/>catalog + row SHA-256]
  V --> J[recovery-report.json<br/>+ linked SQLite jobs]
  S -.->|unchanged after restore?| V
```

## Design decisions

- [Small synchronous CLI first](docs/decisions/0001-minimal-cli.md): a server and queue are not needed to establish correctness.
- [Stage the dump before upload](docs/decisions/0003-backup-boundary.md): costs disk space and a hash pass, but proves `pg_dump` succeeded before uploading.
- [No database writes without independent authorization](docs/decisions/0004-restore-authorization.md): a snapshot identifies bytes, not who produced them.
- [One conditional update per job record](docs/decisions/0005-local-job-history.md): two finishers cannot both claim a job.
- [A fresh cluster per trial](docs/decisions/0007-closed-allocation.md): never adopt an existing or ambiguous server as a restore target.

All decisions are in [docs/decisions](docs/decisions/).

## Product status in detail

Lightweight, self-hosted, agentless-first infrastructure operations, focused on
recovery readiness. FinRecover aims to connect PostgreSQL tools and Restic into
one auditable backup and isolated recovery workflow without changing application code.

**Experimental. Deployment qualification is pending.**
Supports configuration checks, PostgreSQL custom
backups and encrypted Restic snapshot storage/listing. Backups record local SQLite
history. Run `finrecover status` for the latest recorded job per service or
`finrecover history SERVICE --limit 10 --json` for recent jobs. Restore and
verification run only against disposable Docker containers.

The [disposable trials](https://github.com/wjyi0615/finrecover/pull/62) exercise
restricted restore, independent verification and linked history with synthetic
data. They remain design experiments; restoring into a dedicated recovery host
instead of a disposable container is not supported.

During a maintenance window, [`backup SERVICE --check-profile`](docs/backup.md#optional-object-profile-check)
can check a narrow PostgreSQL 15 ledger schema and its actual dump. This blocks
writes and grants no recovery authorization. To also record private unsigned
schema, counts and row hashes from the dump snapshot, use
[`--capture-evidence`](docs/backup.md#capture-unsigned-verification-evidence).
A separately enrolled producer can use
[`--sign-receipt`](docs/backup.md#issue-a-signed-producer-receipt) to capture,
read back and sign the current backup. Ordinary backups skip these steps.

After a crash, the next backup checks unfinished work under the service lock.
If upload was possible, inspect the reported job and repository before another
attempt. See [interrupted backups](docs/backup.md#after-a-controller-crash).

Keep controller state and repositories outside the checkout. Backups require
a writable private state directory. For upgrades, inspect unfinished jobs
before switching versions. Older jobs can lack the evidence needed for
automatic reconciliation. See [local queries](docs/backup.md#query-local-jobs).
See [backup setup and limits](docs/backup.md). Do not use this version to protect production data.

## Development quick start

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/getting-started/installation/).
From a checkout of this branch:

```sh
uv sync --locked --group dev
uv run --locked finrecover --help
uv run --locked finrecover --version
uv run --locked finrecover init
# Set the environment variables referenced in finrecover.yaml before validating.
uv run --locked finrecover validate --json
uv run --locked finrecover doctor --json
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
uv build --no-sources
```

Configuration validation is offline: it checks schema and nonempty environment
references, not connectivity or credential validity. `init` refuses to overwrite
existing entries. `doctor` reports missing PostgreSQL/Restic tools with exit 1;
Docker/Compose are optional. The unit suite does not require these external tools.
See [configuration and CLI contracts](docs/configuration.md) for setup, JSON,
exit codes, privacy rules and limitations. The package is not published to PyPI.
Do not assume `pip install finrecover` installs this project.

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
