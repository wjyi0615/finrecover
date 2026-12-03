# Roadmap

All releases below are planned. No release or production-readiness claim is made.
The active milestone is [v0.1.0 Backup Core](https://github.com/wjyi0615/finrecover/milestone/1).
The Phase 0 scaffold is tracked in [Issue #1](https://github.com/wjyi0615/finrecover/issues/1).

| Version | Goal | Independently usable outcome |
| --- | --- | --- |
| Phase 0 | Development scaffold | Installable CLI help/version, checks, packaging and project policies |
| 0.1.0 Alpha | Backup Core | PostgreSQL backup to Restic, isolated restore, verification and history |
| 0.2.0 Alpha | Recovery Readiness | Scheduled recovery drills, integrity evidence, measured data loss and DB restore timing against explicit targets |
| 0.3.0 | Server Management | SSH inventory/status, service operations, patch checks, MySQL/filesystem backups and Ansible integration |
| 0.4.0 | Observability | Integrate Prometheus/Grafana/Loki, health checks and alerts |
| 0.5.0 | Infrastructure Automation | Reviewed Ansible/Terraform jobs, approval, scheduling and audit |
| 0.6.0 | Management Console | Lightweight authenticated FastAPI/React console with permissions |
| 0.7.0 | Intelligent Operations | Read-only analysis, evidence-backed runbook suggestions and approved actions |
| 1.0.0 Stable | Verified operations | Security, compatibility, stability, upgrade and user documentation validated |

## Current delivery sequence

1. Phase 0 PR #2 merged after explicit maintainer approval; scaffold CI passed.
2. Phase 1 PR #4 merged after explicit approval, including scalar-error fixes and passing CI.
3. Phase 2 [Issue #5](https://github.com/wjyi0615/finrecover/issues/5): PostgreSQL
   custom archives, Restic upload/listing and local per-service locking on
   `feat/postgres-restic-backup`. Issue records verification and remaining work.
4. Phase 2 PR #6 merged. Phase 3 restore work is tracked in [Issue #7](https://github.com/wjyi0615/finrecover/issues/7)
   on `feat/safe-postgres-restore`. See [recovery design](docs/recovery.md).
   Phase 3.2 artifact validation is complete. Local 3.3 trials cover producer
   evidence and automated target fencing. Local 3.4 trials compare a restored
   fixture with signed backup-time schema and data expectations. Product restore
   and verification await independent enrollment and continuous provider isolation.
5. Later: product restore/verification and recovery-readiness evidence;
   detailed scope requires a separate request. No automatic scheduling/retention.

All versions in the table remain planned. No release/PyPI publication is authorized.
Future Issues are created when actionable. RPO/RTO evidence is a 0.2 concern;
logical dump timestamps must not imply an exact recovery point.

## Phase 4 checkpoint

Phase 3 qualification PR #8 is merged. Production recovery admission remains
open in [Issue #7](https://github.com/wjyi0615/finrecover/issues/7).
[Issue #9](https://github.com/wjyi0615/finrecover/issues/9) tracks local history.
Phase 4 covers storage and lifecycle (4.1), backup integration (4.2), read-only
queries (4.3), conservative crash reconciliation (4.4) and end-to-end review
(4.5). See the issue and associated PR for checks and merge status. The v0.1.0
milestone still requires isolated product restore and verification.
