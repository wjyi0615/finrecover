# Roadmap

The target is **0.1.0**: prove that PostgreSQL backups in Restic restore, including backups that
another tool made, and bring them back when needed.

| Step | Status |
| --- | --- |
| `backup`, `snapshots`, `history`, `status` | Done |
| `verify` in a disposable container ([ADR 0010](docs/decisions/0010-disposable-verify.md)) | Done |
| `restore` into a new database ([ADR 0011](docs/decisions/0011-restore-into-new-database.md)) | Done |
| `compare` for PostgreSQL, MySQL and MariaDB | Done |
| `verify --file` for dumps made by other tools ([ADR 0012](docs/decisions/0012-verify-existing-backups.md)) | Done |
| Publish to PyPI | Next |

Nothing after 0.1.0 is planned yet. Overwriting an existing database will not be added.
