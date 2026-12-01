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
2. Phase 1 [Issue #3](https://github.com/wjyi0615/finrecover/issues/3): init,
   validate, doctor, strict Pydantic/YAML and environment-reference validation.
   Implementation/tests/documentation are on `feat/config-validation`; the Issue
   records the latest verification, PR and remaining steps for resuming work.
3. Await Phase 1 PR review and explicit merge approval. Do not auto-merge.
4. Stop here until a separate request starts Phase 2.
5. Later: history/locking, PostgreSQL dumps, Restic, safe restore/verification and
   real integration tests in focused Issues/PRs.
6. Security/failure review and operational docs precede any release request.

All versions in the table remain planned. No release/PyPI publication is authorized.
Future Issues are created when actionable. RPO/RTO evidence is a 0.2 concern;
logical dump timestamps must not imply an exact recovery point.
