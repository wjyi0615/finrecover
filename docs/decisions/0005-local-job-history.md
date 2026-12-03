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
