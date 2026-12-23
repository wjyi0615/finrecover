# v0.1.0 acceptance contract

> This describes earlier experiments. The released commands follow
> [ADR 0010](decisions/0010-disposable-verify.md) for `verify` and
> [ADR 0011](decisions/0011-restore-into-new-database.md) for `restore`.

The immediate [developer demo](../demo/README.md) uses only generated data and
two disposable clusters on one machine. Its report covers that single exercise.
It cannot satisfy deployment admission or the installed CLI release criteria below.

At the Phase 5.0 baseline, main supports backup, snapshot listing and local
history. Recovery below is a target. Tests under tests/design qualify individual
assumptions using synthetic data and a shared test account. They confer no
product authority. ADR 0004 and the existing recovery safety contract apply.

| Area | Required behavior | Evidence |
| --- | --- | --- |
| Installation | Python 3.12+, console entry point, useful help and stable exits | Built wheel installed into a clean environment; exercised outside checkout |
| Configuration | Safe YAML, version 1, PostgreSQL/Restic only, strict keys, valid unique names, env references only | Reject malformed YAML, duplicates, extras, missing/empty env vars and plaintext secrets without echoing values |
| CLI | `init`, `doctor`, `validate`, `backup SERVICE`, `snapshots SERVICE`, `restore SERVICE --snapshot ID --target TARGET`, `verify SERVICE --restore-id ID`, `status`, `history SERVICE` | Help, success/failure exit codes and JSON behavior tested per implemented command |
| Registration | Configuration registers an existing DB without application changes | Synthetic app DB connects using env-only configuration |
| Backup | Successful `pg_dump` custom archive before Restic upload; timeouts and private temporary data | Real dump/upload plus dump failure proving no upload follows |
| Snapshots | Identify service and application provenance; reject unrelated snapshot restore | Real Restic snapshot listing and cross-service negative cases |
| Restore | Proven isolated, empty test DB; fail closed for source/non-empty/unknown identity | Two actual PostgreSQL instances; aliases, identical source and unsafe targets rejected |
| Verify | Reconnect, check expected schema and fixed read-only observations | Exact synthetic row/schema comparison after real restore; corrupt/missing data fails |
| History | SQLite records UTC start/finish, safe status, snapshot linkage and failures | Successful, failed, timed out, cancelled and interrupted jobs tested |
| Concurrency | Same-service operations cannot overlap on a single controller | Two processes; second fails safely; crash releases lock without inventing success |
| Security | No secrets in args/output/history; private temp files; cleanup; no shell interpolation | Canary credentials, path/symlink cases, file permissions and subprocess inspection |
| Portability | Linux AMD64/ARM64; identify untested combinations | CI matrix plus native integration evidence; no inference from macOS tests |

Planned exits: 0 success, 1 execution failure, 2 usage/configuration error. Each
command's implementation must define error/JSON schemas before freezing a public
automation contract. `--target` will select the configured recovery environment
reference, never accept a password-bearing URL on the command line.

Timing fields distinguish start/end and an optional consistency point. If no exact
snapshot time is obtained, store it as unknown with a stated reason; never equate
`pg_dump` start with exact data freshness. DB restore duration is not service RTO.

## Phase 5 acceptance

See [ADR 0006](decisions/0006-recovery-core-scope.md) for scope and tradeoffs.

### 5.0 — Scope and dependencies

Required for Alpha are the existing backup and history capabilities, trusted
capture, one isolated target, restricted restore, independent verification,
measured DB duration and a reproducible application exercise. Keep commands
unavailable until their safety conditions hold. Block release on any unmet gate.
Review the actual main revision, PR #11 and CI. Record decisions, next issue
and outstanding risks in #7. Review each deliverable separately.

Defer automated rotation, multiple providers, broader PostgreSQL versions and
types, custom checks, scheduling, repeat drills, reporting, alerts and measured
RPO/RTO assessment to v0.2 or later. Manual trust enrollment, protected key
custody, current revocation checks and failure containment remain mandatory.

Exclude arbitrary SQL, production or in-place restores, unverified legacy
promotion, bypass flags, generic plugins, distributed controllers, cloud SDKs,
Kubernetes, other engines, server management, dashboards and AI from Phase 5.

### 5.1-A — Trusted capture

1. A1 (#13). See the [opt-in check and limits](backup.md#optional-object-profile-check).
   Support patched PostgreSQL 15 with matching major tools, UTF-8,
   custom dumps and ordinary persistent public tables only. Use simple lowercase
   identifiers, int4 columns with explicit nullability, one single-column int4
   primary key per table and its standard index. Admit literal row data and a
   documented pristine system baseline only. Reject all other user objects and
   dependencies, including defaults, generated expressions, foreign keys,
   sequences, functions, triggers, rules, extensions and extra schemas. Test each
   rejection against real catalogs and emitted definitions. Prevent concurrent
   DDL substitution through capture. Fail closed if the exact archive cannot be
   approved. A table label or digest alone cannot authorize SQL.
2. A2 (#16). See [unsigned capture](backup.md#capture-unsigned-verification-evidence).
   Reuse the exported snapshot experiment. Capture cluster ID, database
   OID/name, complete schema, counts and per-table SHA-256 in the same consistent
   view as pg_dump. Stream rows in primary key order with explicit null markers
   and network-order integers in column order. Test concurrent changes, empty
   tables, nulls, negative values and bounded memory on a large fixture.
3. A3 (#18). See [manual producer enrollment](backup.md#issue-a-signed-producer-receipt).
   After full Restic confirmation, independently sign the exact service,
   run, snapshot, digest, source, profile and observations. Use a manually
   enrolled service signer and current protected revocations outside Restic.
   Keep private signing material outside the restore worker. Reuse the merged
   #11 checks. Reject missing, stale-policy, revoked, altered or mismatched
   evidence. An upload without successful issuance remains backup-only. Report
   both outcomes without retrying or silently approving old archives.

### 5.1-B — One recovery environment

The [closed allocation trial](recovery.md#closed-allocation-trial) covers only
part of B1. Independent enrollment and B2 enforcement remain release blockers
under [#21](https://github.com/wjyi0615/finrecover/issues/21) and #7.

B1 may proceed independently of A. Qualify one dedicated, administrator-controlled
Linux recovery host with a fresh disposable VM and PostgreSQL 15 cluster per run.
The [admission review](decisions/0009-alpha-admission.md) defines the candidate
deployment, remaining tests and the minimum durable handoff. No deployment has
passed all gates yet.
Use a protected local Unix socket, separate OS identities, no production route,
no shared tenants and no network DB listener. Stage verified inputs across a
controlled boundary without giving the loader source, repository or bootstrap
credentials. Compose reproduces the example and tests only. An arbitrary DSN,
shared developer machine or container identity alone is insufficient.

B1 allocates a closed empty database and authenticates the allocation, live
cluster, DB OID/name, route, loader and artifact binding. Reject production,
source aliases, same cluster, physical clones, reused or populated targets and
unknown identities. Compare against a pristine baseline. Test each rejection
before writes. The configured target selects this enrolled environment.

B2 enforces a fresh exclusive lease epoch at the resource through sealing and
verification. Protect the route continuously, prevent replay and exclude
existing sessions and competing writers. Test route replacement, expiry,
controller death, watchdog failure and host restart before fencing completes.
Prove admission stays closed on failure or restart, evict stale sessions and
quarantine uncertain commits. A watchdog or client lock alone cannot ensure
this. If the one supported host cannot enforce it, keep writes disabled.
Only the environment authority may retire its own disposable resources.

The [session eviction trial](recovery.md#session-eviction-trial) exercises
namespace termination and ordinary PostgreSQL restart on synthetic data.
Dedicated host qualification remains open.

### 5.2 — Restore

Develop 5.2–5.4 in disposable synthetic trials while deployment evidence is
pending. Follow the [experiment boundary](decisions/0009-alpha-admission.md).
Keep fixture state separate from operator history. Record experimental
results separately from installed acceptance. Check the wheel excludes
trial drivers and the installed CLI rejects both recovery commands.

Product activation requires A and B. Before exposing writes implement the
minimum durable restore ID, lifecycle admission and authenticated binding
needed by 5.3 and 5.4.
Reuse artifact streaming, bounded processes and service locks. Recheck policy
and lease at admission. Pass the verified read-only descriptor to a restricted
pg_restore with --single-transaction, --exit-on-error, --no-owner and
--no-privileges. Never clean, replace a database, escalate or retry automatically.
Test timeout, cancellation, rollback, lost acknowledgement and unchanged source.
Seal against writes before reporting restored, pending verification. Return
restore ID, full snapshot ID, measured monotonic pg_restore interval and total
elapsed time separately. Unknown outcomes stay explicit.

### 5.3 — Verify

Resolve one sealed allocation by restore ID and service. Authenticate its
snapshot, lease and target again. Reject stale, ambiguous or substituted runs.
Reconnect as a separate SELECT-only role in a consistent read-only transaction.
Require complete equality of expected and observed table sets, columns, types,
nullability, keys, counts and digests. Reject missing or extra expectations,
unexpected objects, schema drift and same-count value changes. Never execute
receipt-supplied SQL. Test each mismatch and a clean match. Report verification
time separately. Keep isolation until completion or quarantine.

### 5.4 — History

Design the minimal attempt record at the start of 5.2. Land required
admission storage early and finish queries here. Migrate v1 explicitly
with rollback and preservation tests.
Link backup, restore and verify IDs, artifact and safe allocation reference.
Allow repeated restores without conflating attempts. Distinguish restored,
verified, failed and uncertain outcomes. Test contention, restart, failed
persistence and previous history/status compatibility. Never authorize via
local rows or infer recovery success from an existing snapshot. Keep secrets,
raw rows and subprocess diagnostics out of storage. Test JSON and exit codes
0/1/2 for success, operational failure and invalid usage respectively.

### 5.5 — Installed workflow

First qualify one deployment under [#46](https://github.com/wjyi0615/finrecover/issues/46).
Require independent termination by expiry despite host failure, current
host and producer trust, exclusive worker access, live clone and replay
protection, and continuous isolation through verification. Review evidence
under #21 before a separate activation PR. If any condition is uncertain,
keep both commands unavailable and block 5.5 completion and 5.6.

Ship a runnable synthetic stock ledger example with setup, expected output,
failure diagnosis and disposal instructions. Use items(id PK, opening_units)
and movements(id PK, item_id, delta), all non-null int4. The application
records receipts and withdrawals. Seed item 1 with 10 units and movements
+5 and -2. Demonstrate a later source change excluded from the snapshot.
From a clean wheel run backup, snapshots, restore, verify, history and status
against real PostgreSQL and Restic. Independently read the restored balance
of 13 and check source preservation. Document trusted enrollment separately
from synthetic demo keys. Include Compose reproduction and dedicated host
qualification. Run fault cases above, credential canaries and required checks
on supported Linux AMD64/ARM64 and Python 3.12/3.13. Record actual combinations,
timings and gaps. A demo cannot waive host failure tests.

### 5.6 — Prepare Alpha

Map every required outcome to reviewed evidence. Resolve #7 only when its
criteria hold. Verify clean install and upgrade, supported versions, package
contents, licenses, release notes, security limits and operator instructions.
Keep the milestone incomplete if a gate fails. Require separate maintainer
approval for version selection, tag, release and publication.
