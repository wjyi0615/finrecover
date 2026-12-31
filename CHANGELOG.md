# Changelog

## Unreleased

- `verify --track NAME`, with `--local` or `--file`, compares a dump with the last accepted one.
  When a table has no data any more or lost more than 20% of its rows, the outcome is `SHRUNK` and
  the exit code 4. `--max-drop`, `--ignore-table` and `--accept` adjust it
  ([ADR 0014](docs/decisions/0014-track-row-counts.md)). Without `--track` nothing changes.

## 0.2.0

- `verify --local PATH` checks a pg_dump file on this machine. It needs neither Restic nor a
  configuration file ([ADR 0013](docs/decisions/0013-verify-local-dumps.md)).
- A truncated tar dump is `FAILED` at once. `verify --file` waited until its timeout, one hour by
  default, because `pg_restore` never returns when it reads such a file from stdin.
- A damaged or truncated gzip file is `FAILED`. It ended `verify --file` with a Python traceback.
- `verify --file` no longer reports `RESTORABLE` for a plain SQL dump that was cut off between
  statements. A dump without pg_dump's closing line is `FAILED`.
- `verify --file` no longer reports `RESTORABLE` without comparing any rows when the dump was
  made with `--inserts`, `--column-inserts` or `--rows-per-insert`. The outcome is `UNSUPPORTED`.
- `verify --file` picks the newest snapshot by instant. It compared the time text, so hosts in
  different time zones could make it check an older backup.
- A dump without any table data, such as one made with `--schema-only`, is `UNSUPPORTED`. It was
  `RESTORABLE` with 0 tables.
- The README and the result message say that row counts are compared, not row contents.

## 0.1.1

- `verify` says "Docker is not running or not reachable" when the engine does not answer,
  instead of a generic tool failure.
- A tool that cannot start is named, for example "cannot start restic".
- `doctor` marks Docker as needed by `verify`, checks that the engine answers, and no longer
  lists Docker Compose.
- macOS is supported: `verify --file` restored a dump on an Apple Silicon Mac with OrbStack,
  Homebrew's Restic 0.20 and `pg_restore` 19. The README shows the Homebrew setup.
- The signed-receipt, enrollment and closed-allocation experiments are removed, with the
  hidden `backup --sign-receipt`, `--capture-evidence` and `--check-profile` options. Their
  code stays at the `v0.1.0` tag.
- The demo now runs `backup`, then `restore --into` a new database.

## 0.1.0

First release.

- `verify --file PATH` checks a pg_dump file that another tool or script stored in Restic:
  custom, tar or plain SQL, gzipped or not, from any Restic backend, with read-only access.
  Each table is compared with the rows in the dump; the outcome is `RESTORABLE`
  ([ADR 0012](docs/decisions/0012-verify-existing-backups.md)).
- `backup SERVICE` stores a PostgreSQL dump in an encrypted Restic snapshot and records each
  table's row count and contents from the same database snapshot. `--no-fingerprint` skips it.
- `verify SERVICE` restores that backup into a disposable, network-less container and compares
  it with the backup-time record; the outcome is `VERIFIED`
  ([ADR 0010](docs/decisions/0010-disposable-verify.md)).
- `restore SERVICE --into NAME` restores into a new database and never overwrites one
  ([ADR 0011](docs/decisions/0011-restore-into-new-database.md)).
- `compare OLD NEW` compares the rows of two PostgreSQL, MySQL or MariaDB databases.
- `init`, `validate`, `doctor`, `snapshots`, `history` and `status` support these commands.

Tested in CI on Linux with PostgreSQL 14, 16 and 18 (16 also on ARM64), MySQL 8.4 and
MariaDB 11.4. Experimental: do not make it your only backup of production data.

