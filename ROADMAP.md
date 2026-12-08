# Roadmap

All releases below are planned. No release or production-readiness claim is made.
The active milestone is [v0.1.0 Backup Core](https://github.com/wjyi0615/finrecover/milestone/1).
The Phase 0 scaffold is tracked in [Issue #1](https://github.com/wjyi0615/finrecover/issues/1).

**Immediate developer MVP** — Run the [synthetic recovery drill](demo/README.md)
from a fresh checkout on one machine. A successful run must produce six measured
checks, linked job records and a readable JSON report. A changed row must fail
verification even when the balance matches. This delivers a reproducible part of
Phase 5.5. Installed recovery and the Alpha release still require deployment
evidence under [#7](https://github.com/wjyi0615/finrecover/issues/7).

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

## Phase 5 — Recovery Core

Phase 5 completes the recovery work required for the planned Backup Core Alpha.
The user outcome is an installed backup → restore → verify → history workflow.
The version roadmap above remains unchanged.

PRs #2, #4, #6, #8 and #10 established the scaffold, configuration, PostgreSQL
backup, recovery experiments and local history. [PR #11](https://github.com/wjyi0615/finrecover/pull/11)
added receipt checks. Product restore and verify remain unavailable. The
[optional profile check](docs/backup.md#optional-object-profile-check) and
[unsigned observations](docs/backup.md#capture-unsigned-verification-evidence)
cover A1 and A2. A3 adds [producer receipts](docs/backup.md#issue-a-signed-producer-receipt).
[B1](https://github.com/wjyi0615/finrecover/issues/20) tests closed allocation.
[B2 experiments](docs/recovery.md#session-eviction-trial) test loss of live sessions.
[Administrator enrollment](docs/recovery.md#administrator-enrollment-and-worker-separation)
separates archive inspection from PostgreSQL bootstrap in the closed trial.

**Disposable trials cover 5.2–5.4.** The trials exercise
[restricted restore](https://github.com/wjyi0615/finrecover/pull/58),
[signed comparison](https://github.com/wjyi0615/finrecover/pull/60) and
[linked history](https://github.com/wjyi0615/finrecover/pull/62).
The [shared logic](docs/architecture.md#recovery-development) ships separately
from the trial drivers. Phase 5.1-B remains open.

**Product recovery stays disabled.** Before enabling either command, review
[deployment evidence](https://github.com/wjyi0615/finrecover/issues/46) under
[#21](https://github.com/wjyi0615/finrecover/issues/21) and
[ADR 0009](docs/decisions/0009-alpha-admission.md). Without a qualified site,
5.5 cannot complete and Alpha remains blocked. Start with the
[deployment preflight](docs/recovery.md#deployment-preflight). Passing it
allows further site tests. Activation requires separate review.

| Phase | Independently reviewable outcome |
| --- | --- |
| 5.0 | Scope, trust review and acceptance contract in [#12](https://github.com/wjyi0615/finrecover/issues/12) |
| 5.1-A | Trusted capture, starting with [profile qualification](https://github.com/wjyi0615/finrecover/issues/13), then consistent observations and signed receipts |
| 5.1-B | One dedicated Linux environment, authenticated allocation and failure isolation |
| 5.2 | Exercise restricted restore, seal the result and identify the attempt |
| 5.3 | Independently compare that sealed result with backup-time evidence |
| 5.4 | Link attempts in SQLite and test interruption and history compatibility |
| 5.5 | Qualify one site, review activation separately, then demonstrate the installed workflow, failures and disposal there |
| 5.6 | Alpha candidate review and release preparation only |

Use [#7](https://github.com/wjyi0615/finrecover/issues/7) as the recovery parent.
Keep it open through demonstrated recovery acceptance. Create a focused issue
per independently testable PR when actionable. Track evidence and remaining
work there. Follow the [Alpha contract](docs/requirements-v0.1.md#phase-5-acceptance)
and [recovery boundaries](docs/recovery.md). A planning merge grants no later
implementation, merge or publication approval.
