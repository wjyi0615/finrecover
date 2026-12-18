# Changelog

## Unreleased — 0.1.0.dev0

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

- `verify` and `restore` are enabled for your own backups. The only restore
  target is a new, network-less Docker container created for the run
  ([ADR 0010](docs/decisions/0010-docker-recovery-target.md)). Checks cover
  archive integrity, `pg_restore`, tables and per-table row counts, plus
  backup-time hashes when evidence was captured. Restore failures are recorded
  as `tool_failed` in history; recovery stores created by earlier pre-release
  trials must be recreated.
- `recover SERVICE` restores into a new database on the server in
  `recovery.target_env`, verifies it, and never writes into an existing
  database ([ADR 0011](docs/decisions/0011-recover-into-new-database.md)).
- `--before TIME` on `verify`, `restore` and `recover` picks the latest snapshot
  taken before that time.
- The roadmap now ends at 0.1.0 Alpha.

No release has been published.
