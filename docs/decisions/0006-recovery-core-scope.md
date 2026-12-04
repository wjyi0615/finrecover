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
lifecycle. PR #11 is merged. Its signature check authenticates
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

The installed ledger walkthrough, provider and release are planned. Do not advertise support
until the installed workflow and failure tests pass.

## A1 capture decision

Use a separate opt-in backup mode because a normal reader cannot exclude
schema changes throughout inspection. In a maintenance window, acquire
SHARE NOWAIT on candidate tables first. In one subsequent READ COMMITTED
statement, check the locked relation identities, columns, keys and dependency
multiset, and export that statement's snapshot. A missing lock or unexpected
object fails the check. Keep the same session alive until pg_dump finishes
importing and using the snapshot. Later tables cannot enter that snapshot.
This deliberately blocks writers and conflicting DDL for the dump duration.
Operators must exclude administrative changes and route switches.

Compare the actual local archive's streamed owner-free rendering against
the catalog-derived definitions and integer COPY grammar. Reject unexpected,
duplicate or missing blocks. This trades compatibility across tool versions
for a small grammar. The check applies only to locally produced custom dumps
under the [documented trust assumptions](../backup.md#optional-object-profile-check).
It cannot certify arbitrary archives or other restore options.

A2 must compute complete observations in the same snapshot. A3 must bind
them to the exact confirmed bytes and identities. Before any product write,
require the complete signed expectations, current authorization and isolated
target evidence under ADR 0004 and #7. A profile match alone grants nothing.

## A2 unsigned observations

Opt in separately because reading cluster identity needs additional permission
and the ordered scans extend the write lock. The exporting statement captures
the system identifier as decimal text, database OID and name, and every approved
table definition. Each table reader imports that same snapshot under read-only
REPEATABLE READ, as does the dump consumer for its data view. Fail on unavailable
identity, expired snapshot, invalid rows, non-increasing keys or count mismatch.
A stable trusted source and route remain operator prerequisites. These identifiers
alone cannot distinguish physical clones or authenticate the producer.

The record uses the existing detached message fields and compact sorted JSON.
It binds service, run, full confirmed snapshot, archive SHA-256, source and
`postgres15-int4-v1` to the complete `expected` map keyed by `public.<table>`.
Each entry records ordered column names, int4 type and nullability, primary key
name and column, row count and lowercase SHA-256. The profile fixes the schema,
heap persistence and standard primary index. It excludes other dependencies.

Hash rows in ascending numeric primary-key order. Visit columns in declared
order, including the key. Encode NULL as one byte `00`. Encode each present
integer as `01` followed by four signed two's-complement bytes in network order.
For example, NULL followed by -2 contributes `00 01 ff ff ff fe`. The fixed
schema and markers delimit rows. Hash only the concatenated bytes. An empty
table hashes the empty byte string. Compare a separate SQL count in the same
snapshot to the number streamed. Memory scales with bounded metadata, one row
and input chunks. No row collection or raw COPY output is retained.

Publish locally after confirmation because the snapshot ID is assigned by
Restic. Backup success, history and file publication are separate events.
The file is mutable and unsigned. A3 must independently protect the capture
and signing handoff, validate exact coverage and bind trusted evidence to
confirmed bytes. Blindly signing a local file would defeat that boundary.
Continue to require ADR 0004 and #7 before any product restore writes.
