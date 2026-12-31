# Architecture

FinRecover is a short-lived CLI that orchestrates established tools. PostgreSQL owns
consistent logical export and import, Restic owns encrypted snapshot storage, Docker owns
the disposable restore target, and SQLite owns local job records. There is no daemon,
queue or plugin layer: each command is one function that calls these tools with argument
lists, timeouts and checked exit codes ([ADR 0001](decisions/0001-minimal-cli.md)).

## Modules

| Module | Responsibility |
| --- | --- |
| `cli.py` | Typer commands, JSON and text output, exit codes |
| `config.py` | Strict YAML schema and environment references ([ADR 0002](decisions/0002-configuration-boundary.md)) |
| `doctor.py` | Local tool and version checks |
| `process.py` | Bounded subprocesses with process-group cleanup |
| `backup.py` | Service lock, private dump, Restic upload, snapshot listing ([ADR 0003](decisions/0003-backup-boundary.md)) |
| `fingerprint.py` | Row counts and content hashes from the dump's database snapshot |
| `artifact.py` | Reads a FinRecover snapshot back and checks size and SHA-256 |
| `sandbox.py` | One disposable, network-less PostgreSQL container ([ADR 0010](decisions/0010-disposable-verify.md)) |
| `recheck.py` | `verify SERVICE`: restore into the sandbox and compare with the fingerprint |
| `external.py` | `verify --file` and `--local`: dumps made by other tools ([ADR 0012](decisions/0012-verify-existing-backups.md), [ADR 0013](decisions/0013-verify-local-dumps.md)) |
| `track.py` | `--track`: row counts of the last accepted dump ([ADR 0014](decisions/0014-track-row-counts.md)) |
| `restore.py` | `restore --into`: a new database on a server ([ADR 0011](decisions/0011-restore-into-new-database.md)) |
| `compare.py`, `canonical.py` | `compare`: rows of two PostgreSQL, MySQL or MariaDB databases |
| `history.py` | SQLite job records ([ADR 0005](decisions/0005-local-job-history.md)) |

## Flows

```text
backup   PostgreSQL --pg_dump + fingerprint--> private file --restic--> snapshot
verify   snapshot --checked copy--> sandbox container --> compare with fingerprint
verify --file   any snapshot --restic dump (read-only)--> sandbox --> compare with dump rows
verify --local  dump file --private copy--> sandbox --> compare with dump rows
restore  snapshot --checked copy--> new database on a server --> compare with fingerprint
```

Every restore target is created by the same run: a container in `verify`, a database whose
name did not exist in `restore`. Nothing is ever written to an existing database.

The signed-receipt, host-enrollment and closed-allocation experiments that preceded these
targets were removed after 0.1.0. Their code and documents remain at the `v0.1.0` tag.

## Local job history

The internal history module uses Python sqlite3 on a local POSIX filesystem.
Backup opens the store and initializes history.sqlite3 before job admission. A short directory flock serializes initialization. A new schema is committed
in a private staging directory before atomic publication. Each subsequent open
checks user_version (1 or 2) and the exact table and index. Unknown
versions, incompatible objects and unreadable databases produce a fixed error.
Preserve an invalid store for inspection. Ordinary backup still initializes
v1. Only an explicit internal migration creates v2, as described in
[ADR 0005](decisions/0005-local-job-history.md#phase-54-decision).

Supply an absolute canonical state path under trusted root/user-owned ancestry.
The store requires an owner-only 0700 directory and 0600 regular, single-link
database and rollback journal. Shared root-owned sticky ancestors such as /tmp
are allowed. Symlinks, unsafe permissions and WAL/SHM sidecars are rejected.
Initialization and SQLite locks each have a two-second wait budget. A same-user
process or administrator can edit local records. Use a separate system for
tamper-evident or regulatory auditing.

The jobs table keys each record by a generated UUID hex string. An index on
(service, started_at, job_id) supports deterministic per-service ordering.
start(service) commits a running backup job. finish(job_id, status, ...)
conditionally updates only a running row, in one transaction. UTC timestamps
record start and finish; elapsed_ms is caller-measured monotonic duration.
A later interrupted decision records detection time and may leave duration
unknown. Success requires a confirmed snapshot ID, byte count and SHA-256.
Failure/interruption accept controlled failure codes. Credentials, arbitrary
messages, process output and provider configuration have no fields. New
operations can share the lifecycle when introduced, with an explicit versioned
schema change for their allowed operation and result requirements.

### Reading recorded jobs

Each query runs in its own CLI process. It checks the existing private path and
rollback journal format before opening SQLite with `mode=ro`. Keep the header
check outside any process holding a SQLite transaction on this file. Closing
a separate file descriptor can release that process's POSIX locks.
A single indexed query reads committed rows, including one extra row to detect
truncation. Both versions retain the original backup output fields. No service lock, remote
probe or reconciliation is needed. See [query semantics](backup.md#query-local-jobs).

### Backup transaction boundaries

Acquire the existing per-service lock and persist start before launching
pg_dump. Use the returned job ID as the backup run tag. Hold the service lock
through upload, snapshot confirmation and finish. Keep SQLite transactions
short and outside subprocess execution. If start fails, abort before external
work. If Restic succeeds but finish fails, report a persistence error with the
job ID; a snapshot may exist and the terminal commit outcome may need inspection.
Never automatically repeat the upload or infer a terminal result from a snapshot.

The next backup reads pending jobs only after acquiring the same service lock
inherited by workers. A matching durable lock record identifies the job and
whether upload could have begun. The normal conditional finish transaction
records detection time with unknown duration. No transaction spans cleanup
or tool execution. See [ADR 0005](decisions/0005-local-job-history.md) and
[operator guidance](backup.md#after-a-controller-crash).
