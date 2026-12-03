# ADR 0006 — One recovery path for Alpha

Accepted for planning in Phase 5.0. ADR 0004 still governs admission.
See the [acceptance contract](../requirements-v0.1.md#phase-5-acceptance).

Start with one PostgreSQL 15 integer-table profile. A stock movement ledger
can exercise multiple tables, negative values and deterministic key ordering
without a general SQL parser or application plugin. Scope the restriction to
recovery eligibility. Preserve ordinary backup and listing behavior. Public
table definitions alone cannot prove that the dump contains only approved
objects. If capture cannot exclude concurrent DDL or additional executable
content, refuse issuance. Prefer a controlled maintenance window over a
general online DDL coordination service for Alpha.

Use one dedicated Linux host and one fresh cluster per run. An operator may
prepare the host. FinRecover still needs authenticated allocation and control
of the lifetime of that specific cluster. A shared destination plus a URL
check cannot exclude existing writers. Compose remains a demo and regression
tool. No general infrastructure API is needed. Keep privileged bootstrap and
signing separate from the worker. Manual enrollment and local policy updates
are sufficient only when freshness and revocation can be established.

Reuse the artifact reader, bounded process runner, backup locks and SQLite
lifecycle. Review PR #11 independently. Its signature check authenticates
claims. Its fixture comparison iterates supplied keys, so a partial expectation
set cannot establish full coverage. Require the exact profile and all expected
observations before writes, then compare both complete sets after restore.

Return a restore ID identifying one sealed allocation. Verification selects
that run even when multiple restores share a snapshot. Persist minimal linkage
before public writes. The environment authority must retain exclusive control
between commands with a finite expiry. On expiry or uncertain ownership,
deny verification, fence and quarantine. Releasing a CLI lock cannot transfer
that authority. A fresh restore is required after loss. Record final disposition
and provide an explicit disposal procedure without touching the source.

The stock ledger, provider and release are planned. Do not advertise support
until the installed workflow and failure tests pass.
