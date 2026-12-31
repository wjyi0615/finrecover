# Roadmap

The latest release is on [PyPI](https://pypi.org/project/finrecover/). Its goal: prove that
PostgreSQL backups restore, on disk or in Restic, including backups that another tool made, and
bring them back when needed.

| Step | Status |
| --- | --- |
| `backup`, `snapshots`, `history`, `status` | Done |
| `verify` in a disposable container ([ADR 0010](docs/decisions/0010-disposable-verify.md)) | Done |
| `restore` into a new database ([ADR 0011](docs/decisions/0011-restore-into-new-database.md)) | Done |
| `compare` for PostgreSQL, MySQL and MariaDB | Done |
| `verify --file` for dumps made by other tools ([ADR 0012](docs/decisions/0012-verify-existing-backups.md)) | Done |
| Publish to PyPI | Done |
| `verify --local` for dump files on disk ([ADR 0013](docs/decisions/0013-verify-local-dumps.md)) | Done |
| `verify --track` to notice data lost since the last dump ([ADR 0014](docs/decisions/0014-track-row-counts.md)) | Done, not released |

Feedback from the first users decides what comes next. Overwriting an existing database will not
be added.
