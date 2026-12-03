# ADR 0005 — Transactional local job records

Accepted for Phase 4.1, Issue #9.

Use one sqlite3 jobs table per controller state directory. The UUID matches
the existing run-tag representation. A single conditional UPDATE commits the
terminal state and its metadata together. This prevents two finishers from
both claiming a job. A separate event ledger would add storage and ordering
rules without providing tamper evidence on a user-owned filesystem.

Use rollback journals and short transactions with a bounded busy timeout.
WAL would introduce persistent shared sidecars and checkpoint management.
SQLite coordinates ordinary writes. A directory flock covers creation and
schema inspection, so simultaneous first openers see a complete v1 database.
Future versions need explicit migration transactions. See the [architecture
document](../architecture.md) for the external-operation commit boundaries.

## Phase 4.4 decision

Reuse the persistent service lock inode for a small admission record. This
keeps the SQLite v1 schema and the existing worker lock protocol. Under flock,
write and fsync a dump-stage byte followed by a version, device, inode and new
job UUID before committing running. Before launching Restic, overwrite only the
stage byte and fsync again. This costs two syncs per backup. A missing directory
entry after power loss or any incomplete record blocks automatic reconciliation.

A later holder checks the locked path identity and reads the service's pending
rows again. Only one matching row and an exact record permit interruption.
The upload stage means a write was possible, even when confirmation failed.
Stop that invocation after recording uncertainty. Never infer success, retry
the upload or rewrite a terminal row. Reads never reconcile.

This relies on trusted local storage, a stable private namespace, cooperative
controllers and foreground tools retaining the inherited descriptor until
they stop accessing the workspace or repository. Replacing state during use,
tools that detach or close the descriptor early, and distributed filesystems
are unsupported. Device and inode checks detect ordinary replacement but
cannot authenticate copied state or defend against the owner. Older unfinished
rows without matching evidence require operator investigation.
