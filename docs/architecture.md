# Architecture

Status: Phase 2 adds `backup.py` (lock/workspace/dump/upload/list) and `process.py`
(bounded POSIX subprocesses). See [ADR 0003](decisions/0003-backup-boundary.md).
Recovery/history modules below remain planned.

FinRecover orchestrates established tools. PostgreSQL owns consistent logical
export/import, Restic owns encrypted snapshot storage, and SQLite will own local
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
- `history.py`: SQLite schema/transactions, operation identifiers and states.
- `integrations/postgres.py`, `restic.py`: concrete subprocess arguments and result
  interpretation; no generic execution framework or plugin protocol.

The Typer entry point uses installed package metadata as the single version
source. `config.py` owns strict Pydantic/YAML validation and environment references;
`doctor.py` performs local version probes. See [ADR 0002](decisions/0002-configuration-boundary.md).
SQLite remains deferred. Operational subprocesses now use bounded output and process-group cleanup.

## Job model and boundaries (planned)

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
