# ADR 0011: Recover only into a new database

## Status

Accepted. Builds on [ADR 0010](0010-docker-recovery-target.md).

## Context

`verify` proves a backup restores, but a real incident (lost server, bad
migration, ransomware) needs the data back on a server the application can use.
The dangerous part of recovery is writing over a database that still holds data
someone needs, including the damaged database, which may be evidence.

## Decision

`finrecover recover SERVICE` restores into a **new** database on the server named
by the service's `recovery.target_env` connection:

- The database name defaults to `<service>_restored_<UTC time>`, or `--database`.
  Names are lowercase letters, digits and `_` only.
- The run refuses to start if a database with that name exists. There is no
  overwrite option.
- `pg_restore --single-transaction --exit-on-error`. By default objects are
  owned by the connecting user (`--no-owner --no-privileges`), so recovery does
  not fail on roles missing from a replacement server. `--keep-owners` restores
  original owners and grants.
- If the restore fails, only the database created by this run is dropped. If
  restore succeeds but verification fails, the database is kept for inspection
  and the command exits non-zero.
- The same schema, row-count and evidence checks as `verify` run against the new
  database.
- `--before TIME` picks the latest snapshot taken before an incident.
- Interactive confirmation unless `--yes`.

Switching the application to the new database stays a human step.

## Consequences

- The recovery user needs `CREATEDB` on the target server, not superuser.
- `psql` and `pg_restore` must be installed where FinRecover runs, at the dumped
  server's major version or newer.
- A ransomware attacker who can delete the Restic repository still defeats
  recovery. Repository immutability (append-only REST server, S3 Object Lock) is
  documented, not enforced.
