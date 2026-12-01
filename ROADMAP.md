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

1. Approve public repository and initial main push of project policies.
2. Create `v0.1.0 Backup Core` milestone and the bootstrap Issue.
3. Submit `feat/project-bootstrap`: packaging, help/version CLI, lint/tests and CI.
4. Wait for checks and explicit merge approval.
5. Open the configuration-validation Issue and implement strict YAML plus `init`,
   `validate`, and the applicable `doctor` checks in a focused PR.
6. Add job history/locking, PostgreSQL dumps and Restic integration in testable PRs.
7. Implement fail-closed restoration and verification with real integration tests.
8. Complete security/failure review and installation/recovery documentation.
9. Request separate approval for release and any package publication.

Future Issues are created when their implementation is actionable, not in bulk.
RPO/RTO evidence is a 0.2 concern; 0.1 timestamps must not imply an exact recovery point.
