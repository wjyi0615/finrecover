# ADR 0010: Restore only into a disposable Docker container

## Status

Accepted. Supersedes the activation gate in [ADR 0009](0009-alpha-admission.md)
for the `restore` and `verify` commands.

## Context

Restore and verify were disabled until a dedicated recovery host qualified
under a site review. No such site exists for a personal or small-team user, so
the core feature could never be turned on. The real risk the gate protected
against is writing a backup into the wrong database, above all the live source.

## Decision

`restore` and `verify` write only to a PostgreSQL container that FinRecover
creates for that run:

- a new container with a random name, random password and a FinRecover label
- `--network none`, so nothing outside the container can reach it and it
  cannot reach the source or any other database
- `--security-opt no-new-privileges`
- the image defaults to `postgres:<major>` read from the archive header
- `verify` removes the container and its volumes afterwards; `restore` keeps it
  and prints the commands to inspect and remove it

`restore` and `verify` have no option to point at an existing server. Recovery
onto a real server is the separate `recover` command ([ADR 0011](0011-recover-into-new-database.md)).
All archive bytes are checked against the snapshot manifest SHA-256 before the
container starts. Every attempt is recorded in local history as linked `restore`
and `verify` jobs.

## Verification

1. Archive integrity: snapshot inventory, manifest and SHA-256 match.
2. Database restore: `pg_restore --single-transaction --exit-on-error` succeeds.
3. Schema: every table in the archive exists after restore.
4. Row counts: each table's row count equals the rows stored in the archive.
5. Data hashes: when the backup ran with `--capture-evidence`, ordered row
   hashes must match what was observed at backup time. Otherwise this check is
   reported as skipped, never as passed.

## Consequences

- Docker is required for recovery. It is already required for the demo.
- Row-count checks prove the restore loaded what the archive holds. They do not
  prove the archive matched the source; that needs backup-time hashes (A3 on the
  roadmap).
- Restore time is measured on the operator's machine, which may differ from the
  production recovery host.
- The signed-receipt, enrollment and closed-allocation trials stay in the
  codebase as design experiments but no longer block the product commands.
