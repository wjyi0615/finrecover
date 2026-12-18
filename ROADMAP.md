# Roadmap

FinRecover answers one question: **would this PostgreSQL backup actually restore,
and how long would it take?** The roadmap ends at the first Alpha release. Anything
beyond that is decided after real users have run it.

No release has been published yet.

## Done

- Strict configuration, `init`, `validate`, `doctor`
- PostgreSQL custom-format backup into encrypted Restic snapshots, `snapshots`
- Local SQLite job history, `status`, `history`, crash and interruption handling
- Synthetic recovery drill on one machine, run in CI on x86-64 and ARM64
- `verify` and `restore` for your own backups, into a disposable Docker container
  ([ADR 0010](docs/decisions/0010-docker-recovery-target.md))
- `recover` into a new database on a real server, with `--before` to pick a
  snapshot from before an incident ([ADR 0011](docs/decisions/0011-recover-into-new-database.md))

## 0.1.0 Alpha

The goal is that someone other than the author can install FinRecover, back up
their own database and get a trustworthy recovery report.

| Step | Outcome |
| --- | --- |
| A1. Real-version coverage | `verify` passes in CI against backups from PostgreSQL 14, 15, 16 and 17 using the official images |
| A2. Clear restore failures | When `pg_restore` fails (missing extension, role or version mismatch), the report names the likely cause instead of a generic error |
| A3. Data hashes for any schema | Backup-time row hashes work for common column types, not only the PostgreSQL 15 integer profile, so `Data hash verification` no longer skips |
| A4. Scheduled drills | A documented cron and GitHub Actions example that runs `backup` then `verify` and fails loudly |
| A5. Install and release | `pipx install finrecover` from PyPI, a quick start that works in under ten minutes, and a tagged 0.1.0 release |
| A6. Ransomware-ready storage | A guide and tested setup for an append-only or Object Lock repository the database host cannot delete |

Alpha is ready when A1–A6 are done and at least one person outside the project
has run `verify` against their own backup.

## Not planned before Alpha

Server management, Ansible or Terraform integration, a web console and
observability stacks were earlier ideas. They are out of scope until Alpha ships
and users ask for them.
