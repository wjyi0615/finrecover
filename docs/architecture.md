# Architecture

Status: Phase 2 adds `backup.py` (lock/workspace/dump/upload/list) and `process.py`
(bounded POSIX subprocesses). See [ADR 0003](decisions/0003-backup-boundary.md).
Phase 4.4 reconciles interrupted backups under the service lock. 
`fingerprint.py` records table contents at backup time. `sandbox.py` owns the disposable
container and `recheck.py` runs `verify` ([ADR 0010](decisions/0010-disposable-verify.md)).
`restore.py` creates a new database on a server ([ADR 0011](decisions/0011-restore-into-new-database.md)).
`compare.py` and `canonical.py` compare two databases. `external.py` verifies dumps that
another tool stored in Restic ([ADR 0012](decisions/0012-verify-existing-backups.md)).

FinRecover orchestrates established tools. PostgreSQL owns consistent logical
export/import, Restic owns encrypted snapshot storage, and SQLite owns local
operation metadata. The controller is a short-lived CLI, not a daemon.

## Two considered shapes

1. A generic plugin/provider registry with backup engines and resource adapters.
   This makes future engines interchangeable but adds lifecycle, state ownership
   and configuration contracts before a second concrete implementation exists.
2. Explicit operation functions and small PostgreSQL/Restic modules. Each flow has
   one entry point and one local metadata owner. This is the chosen shape.

The conceptual future flow is:

```text
CLI -> strict config + environment resolution -> operation + service lock
                                            -> PostgreSQL / Restic processes
                                            -> SQLite job lifecycle
```

Proposed ownership, to be introduced only as implemented:

- `config.py`: immutable validated service/storage settings; reject unknown fields.
- `backup.py`: lock, history lifecycle, private dump, Restic upload and cleanup.
- `restore.py`: snapshot provenance, target isolation checks, restore and cleanup.
- `verify.py`: connection/schema and read-only verification results, not a success
  inference based on file existence. Before implementation, its snapshot/target
  selection contract must be fixed in the verification Issue.
- `provenance.py` checks detached producer evidence against the open artifact.
  [Trust inputs and remaining gates](recovery.md#detached-producer-check) stay independent of local job history.
- `history.py`: SQLite schema/transactions, operation identifiers and states.
- `integrations/postgres.py`, `restic.py`: concrete subprocess arguments and result
  interpretation; no generic execution framework or plugin protocol.

The Typer entry point uses installed package metadata as the single version
source. `config.py` owns strict Pydantic/YAML validation and environment references;
`doctor.py` performs local version probes. See [ADR 0002](decisions/0002-configuration-boundary.md).
SQLite lifecycle writes are available to internal callers. Operational subprocesses now use bounded output and process-group cleanup.

## Job model and integration boundaries

A job records ID, service, operation, UTC timestamps, status and safe failure code.
States: running -> succeeded / failed / interrupted. A Restic snapshot ID is attached
only after a successful upload and validated result. Lock acquisition precedes job
execution. History persistence failure must be visible, including an orphaned
snapshot if upload succeeded but the local transaction failed.

Single-controller local locking is the initial scope. Multiple controllers pointing
at the same service are unsupported until coordination is explicitly designed.
Crash recovery reconciles running jobs while holding the service lock. It must not
mark an active process interrupted merely because another invocation started.

External tool exit codes, timeouts and cancellation are checked. Public errors
contain safe codes/context, never raw URLs, credentials or unfiltered stderr.
No retry of restore or upload is introduced until idempotency is proven.

## Integration and differentiation

[Restic](https://restic.readthedocs.io/en/stable/010_introduction.html) provides
snapshots and repository integrity checks. PostgreSQL's
[pg_dump](https://www.postgresql.org/docs/current/app-pgdump.html) produces logical
exports. FinRecover plans to connect those tools to target-safety checks,
restoration, verification and an auditable job record. Repository integrity alone
does not establish database-level recovery readiness.

Ansible/Terraform execution and Prometheus integration are future consumers of
explicit operation policies, not reasons to add a generic framework today.
No measured reliability or performance advantage is claimed.

## Recovery development

Use one implementation for each step that can run without granting access.
Put reusable logic in `src/finrecover` when the disposable workflow needs it.
Keep synthetic enrollment, fault injection and the restore driver in tests
under [ADR 0009](decisions/0009-alpha-admission.md).

* **Restore.** Reuse the open artifact, signed evidence and exclusive epoch.
  Bind the attempt to that evidence and live target before handing the file
  to the loader. The same snapshot can have multiple distinct attempts.
* **Verify.** The disposable authority passes its existing sealed reader to
  `verification.verify_tables`. Capture and verification share the object
  inventory, ordered COPY query and row digest. Only capture locks tables
  and exports a snapshot. Verification checks the restricted reader and closed
  database instead. Fixed fixture answers remain independent admission checks.
  The comparison cannot open a connection, authorize recovery or publish success.
* **History.** The disposable authority explicitly migrates its own store
  and records the load and independent check separately. A stored ID never
  grants access or resumes a run. See [recovery history](recovery.md#disposable-recovery-history).

Extend the existing drill for each missing outcome. Retain regression tests
and repeat site-dependent checks on the candidate deployment.

## Recovery infrastructure boundary (Phase 3.3)

The existing artifact reader ends at an open, verified file descriptor. The
database worker would consume that descriptor and a one-use target login over
a protected route. Neither component needs a cloud API. The operator's backup
authority must independently attest which service and source produced those
bytes. A separate environment authority must allocate, enroll, lease, fence
and dispose of the target. Its bootstrap and infrastructure credentials belong
outside the worker. No such authority is integrated today.

For OpenStack, a future provisioner could allocate a fresh Nova instance from an
approved image and isolate its Neutron ports in a recovery project with no route
to production. It would have to bind instance/port identity to the running
PostgreSQL identity, fresh database and protected local worker route, exclude
other tenants and writers, and fence the instance on lease loss. Resource UUIDs,
security groups and a successful provisioning job alone cannot prove all of this.
Ansible or Terraform could perform allocation; the same evidence and fencing
contract applies regardless of which tool created the resources. See
[ADR 0004](decisions/0004-restore-authorization.md).

## Local job history (4.4, Issue #9)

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
