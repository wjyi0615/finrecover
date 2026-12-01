# ADR 0001: a small synchronous CLI first

Status: accepted for the Phase 0 proposal; 2026-12-01.

## Context

The first useful product is an auditable PostgreSQL -> Restic -> isolated restore
workflow for one controller. A server, queue and generic engine lifecycle are not
needed to establish correctness. Recovery failures have more impact than CLI latency.

## Decision

Use Python 3.12+, Typer, uv, Ruff and pytest. Use Hatchling solely as the PEP 517
build backend; it supports the simple src-layout package with no custom build code.
Use the standard library for version lookup and later SQLite/process management.
Add Pydantic/PyYAML only with configuration validation. Keep PostgreSQL and Restic
as external executables rather than reimplementing their storage/backup behavior.

Compare a plugin registry against concrete operation functions: select the latter,
with each operation owning its lifecycle and SQLite owning persisted metadata.
Add no backup/restore module until real behavior and tests exist.

## Consequences

The scaffold has one runtime dependency (Typer). Transitive dependencies remain
locked and audited. Pytest/Ruff/pip-audit are development dependencies only.
No automatic scheduling, distributed coordination or multi-tenant API exists.
A single-controller limit must be visible. A second backend can motivate a small
shared interface later, based on tested duplication rather than imagined needs.

Python 3.13 is suitable for local validation under the 3.12+ requirement, but does
not replace a 3.12 test. CI is specified for 3.12 and 3.13 on Linux AMD64/ARM64.
Managed local Python can supplement the installed host version without changing it.
