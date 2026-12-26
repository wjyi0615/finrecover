# Changelog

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

