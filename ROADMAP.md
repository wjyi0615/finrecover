# Roadmap

The only planned release is **0.1.0 Alpha**: back up PostgreSQL to Restic, restore
the backup into a disposable container, compare it with the original and keep a record.

| Step | Status |
| --- | --- |
| Encrypted backups, snapshot listing and job history | Done |
| Fingerprints recorded with each backup | Done |
| `finrecover verify` in a disposable container ([ADR 0010](docs/decisions/0010-disposable-verify.md)) | Done |
| Publish 0.1.0 to PyPI | Next |

Restoring into a new database on an existing server is wanted for incident recovery.
It stays closed until its target checks are designed ([ADR 0004](docs/decisions/0004-restore-authorization.md),
[#7](https://github.com/wjyi0615/finrecover/issues/7)). Overwriting an existing database is not planned.
