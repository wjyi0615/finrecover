# 0008 — Separate host enrollment, database bootstrap and archive inspection

> **Superseded.** This records a design experiment that was removed after 0.1.0. The product now restores only into targets the run creates ([ADR 0010](0010-disposable-verify.md), [ADR 0011](0011-restore-into-new-database.md), [ADR 0012](0012-verify-existing-backups.md)). The experiment's code and documents are at the [`v0.1.0` tag](https://github.com/wjyi0615/finrecover/tree/v0.1.0).

Status: accepted for the closed trial under #24. ADR 0004 still governs writes.

Use a fixed root-owned registration on one Linux host. The administrator
must independently check tenancy, production isolation, account ownership,
trusted executables, live source identity and producer policy before installation.
Protect the clock and replace policy atomically on revocation. Re-enroll after
boot. This small local trust anchor avoids an online service or another key
hierarchy. Machine and boot IDs can be copied or virtualized. Matching them
cannot authenticate hardware, exclude clones or detect policy rollback.

The non-root database authority verifies producer provenance and SHA-256.
The separately launched inspection worker receives one descriptor over a
local Unix socket after mutual UID and GID checks. Only bounded expectations
and the digest accompany it. The worker runs the archive parser. It gets no
bootstrap login, source connection, repository credentials or signing key.
The private observation contains a registration digest and both account pairs.
The dedicated worker is trusted with plaintext and with reporting its check.
Account separation cannot protect against a compromised administrator.

Both sides recheck policy at handoff and completion. These observations cannot
exclude changes between checks or revoke a descriptor already delivered.
The worker has no PostgreSQL write path. A real loader still needs a restricted
database role, a resource-enforced epoch, route continuity and isolation through
sealing and independent verification. Test supervisor suspension and host reboot
before enabling writes. Keep #7 and #21 open.
