# 0007 — Qualify closed allocations separately from authorizing writes

> **Superseded.** This records a design experiment that was removed after 0.1.0. The product now restores only into targets the run creates ([ADR 0010](0010-disposable-verify.md), [ADR 0011](0011-restore-into-new-database.md), [ADR 0012](0012-verify-existing-backups.md)). The experiment's code and documents are at the [`v0.1.0` tag](https://github.com/wjyi0615/finrecover/tree/v0.1.0).

Status: accepted for experiments under #20. ADR 0004 still governs admission.

Create a fresh PostgreSQL 15.20+ (15.x only) cluster for each trial. This
avoids adopting an ambiguous server or physical clone. Restrict bootstrap to
the owning OS peer on a private socket, check the server peer, disable TCP and
leave reject-only authentication as the normal restart default. Remove the
temporary bootstrap rules after startup. An early crash may leave those rules
on disk. Keep the entire run quarantined even on apparent success.

Create the template0 database closed. Revoke public access and keep the owner
and loader unable to log in. Only the bootstrap peer can inspect the catalog
during the brief connection window. Close the database again, check identities,
privileges and sessions, then stop the owned child. Record observed process,
socket, database, role, boot, epoch and signed artifact identifiers privately.
Catalog comparisons assume a trusted fresh initdb and trusted local binaries.

An exclusively created marker blocks overlapping trials in the same authority
root. Persist it before cluster creation and remove it only after normal return.
This deliberately trades availability for manual review after uncertainty.
The marker cannot evict sessions. A client deadline can expire while a real
session still executes queries. Sampled route checks can miss an intervening
change. The bootstrap account also inspects the synthetic archive in this test.

Before admitting a restricted worker, independently authenticate the host,
current policy and live source, isolate archive handling from bootstrap, and
enforce one non-replayable epoch at the resource through verification. Prove
eviction and closed restart after authority, supervisor and host failure.
Until then keep #7 open. Neither Compose nor a local observation authorizes writes.
