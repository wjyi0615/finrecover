# Roadmap

The target is **0.1.0**: back up PostgreSQL, prove that the backup restores, bring it back when
needed, and check that restored or migrated data is the same as the original.

| Step | Status |
| --- | --- |
| `backup`, `snapshots`, `history`, `status` | Done |
| `verify` in a disposable container ([ADR 0010](docs/decisions/0010-disposable-verify.md)) | Done |
| `restore` into a new database ([ADR 0011](docs/decisions/0011-restore-into-new-database.md)) | Done |
| `compare` for PostgreSQL, MySQL and MariaDB | Done |
| Publish to PyPI | Next |

Nothing after 0.1.0 is planned yet. Overwriting an existing database will not be added.
