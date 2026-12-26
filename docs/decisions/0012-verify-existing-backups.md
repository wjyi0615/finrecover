# ADR 0012: Verify backups that another tool made

## Status

Accepted.

## Context

Most teams that keep PostgreSQL backups in Restic make them with a script:
`pg_dump | restic backup --stdin`, or a dump file in a backed-up directory. Restore-testing
tools generally verify only the backups they create themselves, so using one means
replacing a working backup setup. FinRecover's `verify` had the same limit: it accepted
only snapshots carrying its own manifest.

## Decision

`finrecover verify --file PATH` verifies one file inside a Restic snapshot without a
configuration file:

- Restic settings come from the operator's own `RESTIC_*` variables and the variables of
  Restic backends (`AWS_*`, `B2_*`, `AZURE_*`, `GOOGLE_*`, `OS_*`, `ST_*`, `RCLONE_*`,
  `SSH_AUTH_SOCK`, `HOME`). Only Restic receives them. Any backend Restic supports works.
- Restic runs only `snapshots` and `dump`, with `--no-lock` and `--no-cache`, so it never
  writes to the repository and works with read-only or append-only credentials.
- Without `--snapshot`, the newest snapshot whose paths contain the file is used. Times are
  compared as instants, because each host records its own UTC offset.
- Custom and tar archives restore with `pg_restore --no-owner --no-privileges`. Plain SQL
  restores with `psql --single-transaction`; roles that it names are first created as empty
  `NOLOGIN` roles inside the disposable container. gzip is unpacked first. Directory-format
  dumps and anything that switches databases (`pg_dumpall`, `--create`) are refused.
- The target is the same disposable container as `verify` (ADR 0010).
- Each table's row count after restore is compared with the rows in the dump's COPY data.
  A dump that stores rows as INSERT statements cannot be counted and is `UNSUPPORTED`.
  A plain dump without pg_dump's closing line is `FAILED`: cut between statements, it would
  otherwise restore without an error.
  The outcome is `RESTORABLE`, distinct from `VERIFIED`, because FinRecover never saw the
  source database.

## Consequences

- A truncated or damaged dump is reported as `FAILED`. A dump that restores fully but was
  wrong at backup time (wrong database, missing tables) passes. Only `backup` + `verify`,
  which records the source at backup time, catches that.
- These runs are not written to the local job history, because no FinRecover backup job
  exists to link them to.
- `pg_restore` must be installed locally to read custom and tar archives.
- The dump is copied to a private temporary file and unpacked if gzipped, so free disk space
  of up to twice the dump size is needed.
