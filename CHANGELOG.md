# Changelog

## 0.1.0

- `verify --file PATH` checks a pg_dump file that another tool or script stored with Restic:
  custom, tar or plain SQL, gzipped or not, from any Restic backend, read-only. Each table is
  compared with the rows in the dump; the outcome is `RESTORABLE`
  ([ADR 0012](docs/decisions/0012-verify-existing-backups.md)).

- Phase 0 development scaffold: CLI help/version, packaging, checks and CI.
- English/Korean documentation, architecture, roadmap and security/contribution policies.

- Phase 1: private no-overwrite YAML initialization, strict schema/environment
  validation, JSON/exit-code contracts and local executable readiness probes.
- Safe error rendering and negative/security tests for configuration and CLI inputs.

- Phase 2: staged PostgreSQL custom archives, encrypted Restic upload/listing,
  per-service locks, bounded subprocesses and disposable Compose integration tests.

- Phase 3 qualifies artifact retrieval and disposable recovery experiments.
  Product restore and verification remain disabled pending independent trust
  and isolation guarantees.
- Phase 4 records backup jobs in private local SQLite storage. The new
  `history SERVICE` and `status` commands query recorded outcomes offline.
  Backups now require writable private state. Review unfinished jobs before
  upgrading and follow the [crash guidance](docs/backup.md#after-a-controller-crash).

- Phase 5.1-A1 adds an optional PostgreSQL 15 object profile check before upload.
  Restore and verify remain disabled.

- Phase 5.1-A2 adds `backup --capture-evidence` for private unsigned source,
  schema, row counts and per-table digests from the dump snapshot.

- Phase 5.1-A3 adds optional live producer signing with independent policy,
  repository readback and explicit backup-only outcomes on issuance failure.

- Phase 5.1-B adds an internal offline transfer and closed allocation trial.
  No recovery command or loader access is enabled.
- The closed Linux trial now requires administrator enrollment and separate
  OS accounts for database bootstrap and archive inspection.

- `finrecover compare OLD NEW` compares the rows of two PostgreSQL, MySQL or MariaDB databases
  and names the rows and columns that differ.
- `finrecover restore SERVICE --into NAME` restores into a new database and never overwrites.
- `finrecover verify SERVICE` restores a backup into a disposable local container and
  compares it with the original. Requires Docker.
- Backups record a fingerprint by default (manifest version 2). Use `--no-fingerprint`
  to skip it. Version 1 backups remain readable and verify as `RESTORED_ONLY`.
- `services[].recovery` is optional and no longer part of the generated configuration.

