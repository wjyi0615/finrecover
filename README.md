# FinRecover

**Don't just back up. Be ready to recover.**

Lightweight, agentless-first infrastructure operations platform focused on
recovery readiness and automation.

Status: experimental project initialization. This initial main commit contains
project policies and the Apache-2.0 license only. No operational CLI, backup or
restore functionality is available yet. The first development PR will introduce
the Python development scaffold, tests, CI, architecture and detailed roadmap.

The first product milestone is v0.1.0 Backup Core: PostgreSQL logical backups,
Restic integration, isolated database recovery, verification and SQLite history.
Later versions may add server management, observability and automation.

See [AGENTS.md](AGENTS.md) for engineering and public-repository safety rules.
Licensed under [Apache-2.0](LICENSE). No production-readiness claim or package
release is made.
