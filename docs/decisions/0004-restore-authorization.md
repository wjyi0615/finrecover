# ADR 0004: Keep database writes disabled pending independent authorization

> **Superseded.** This records a design experiment that was removed after 0.1.0. The product now restores only into targets the run creates ([ADR 0010](0010-disposable-verify.md), [ADR 0011](0011-restore-into-new-database.md), [ADR 0012](0012-verify-existing-backups.md)). The experiment's code and documents are at the [`v0.1.0` tag](https://github.com/wjyi0615/finrecover/tree/v0.1.0).

Superseded by [ADR 0010](0010-disposable-verify.md) for `verify` and
[ADR 0011](0011-restore-into-new-database.md) for `restore`. Kept as a record.

Status: accepted for the Phase 3.3 gate, Issue #7.

A version-1 Restic snapshot identifies bytes. Anyone able to write the repository
can choose the service, run tag and manifest. A live source query cannot establish
which server produced an old dump. The configuration names a destination but
does not authenticate an enrollment authority or grant it exclusive control.
The CLI therefore has no restore command or callable database-write worker.

## Evidence needed to change this decision

| Authority | Evidence and enforcement required |
| --- | --- |
| Backup producer | An independently authenticated, snapshot-specific receipt binding the authorized producer, service, backup-time PostgreSQL and database identities, run ID, full snapshot ID, digest and approved archive profile. Define trust roots, key custody and revocation outside the repository. Legacy v1 archives require equivalent independent provenance. |
| Archive approval | Start with ordinary tables of explicitly admitted built-in scalar types, literal row data and simple primary keys. The trusted producer must constrain definitions at capture and bind approval to the exact bytes. A TOC entry labeled TABLE cannot establish what expressions or code its definition contains. The supported grammar, versions and rejection tests still need review. |
| Environment authority | Authenticate fresh allocation, target cluster and database OID/name, immutable route and unique loader identity. Bind the receipt to the authorized artifact and lease epoch. Validate live identities and pristine baseline before admission. Exclude source/clone collisions, prior use, privileged neighbors and prior sessions. |
| Lease authority | Sustain exclusive control from before opening the DB through commit and sealing. Prevent route swaps and writer admission including reused credentials. Protect against replay, expiry, controller death and stale holders. Fence at the resource, terminate workers and quarantine on loss or unknown commit outcome. A client timeout cannot establish server rollback. |

The first real allocation must demonstrate these properties under contention and
failure. A signed static receipt alone cannot keep a route immutable or revoke
an already connected writer. The worker must receive only the verified open file,
restricted login and protected route. Its clock covers pg_restore start through
confirmed completion. Keep download, independent outcome checks and application
readiness separate. Infrastructure owns quarantine and disposal; the worker has
no bootstrap credentials or cleanup authority.

For local qualification, collect source identity in the transaction exporting
the pg_dump snapshot. Finalize the detached receipt after the repository
assigns its full snapshot ID. This avoids a receipt inside a snapshot referring
to its own future ID. The local trial uses a service-scoped OpenSSH signing
principal and an independent allowed-signers file. No signer, trust roots or
provider have been enrolled for product use. The fixture profile describes
only the two tables constructed by the trial.

## Issue #7 follow-up after Phase 4

The internal producer check now binds the signature to the exact open archive.
The caller must supply current, independently authenticated source identity,
profile, allowed signers and revocation policy. No repository value, local job
row or CLI option can enroll a key. The local experiment supplies these inputs
under one test account. This tests signature and identity matching only.

Keep the product gate closed. A valid signature authenticates a claim about
a profile. It cannot enforce the archive grammar, authorize a destination or
maintain its isolation. See the [receipt contract](https://github.com/wjyi0615/finrecover/blob/v0.1.0/docs/recovery.md#detached-producer-check).
