# ADR 0009 — Phase 5.1 recovery admission review

> **Superseded.** This records a design experiment that was removed after 0.1.0. The product now restores only into targets the run creates ([ADR 0010](0010-disposable-verify.md), [ADR 0011](0011-restore-into-new-database.md), [ADR 0012](0012-verify-existing-backups.md)). The experiment's code and documents are at the [`v0.1.0` tag](https://github.com/wjyi0615/finrecover/tree/v0.1.0).

Superseded by [ADR 0010](0010-disposable-verify.md) for `verify` and
[ADR 0011](0011-restore-into-new-database.md) for `restore`. Kept as a record.

## Decision

Revised in [#49](https://github.com/wjyi0615/finrecover/issues/49). The earlier
decision to wait for a deployment before starting 5.2 delayed work that can
be tested safely in disposable guests. Allow experimental 5.2–5.4 development
while keeping product recovery disabled. Track unfinished Phase 5.1-B work under
[#21](https://github.com/wjyi0615/finrecover/issues/21) and
[#7](https://github.com/wjyi0615/finrecover/issues/7). No deployment is
currently approved for product recovery. Backup and listing are unchanged.
ADRs 0004, 0006 and 0008 still apply.

Reuse the sealed guest and signed synthetic fixtures. Share package code
with the guest for tasks such as tracking attempts and comparing results.
That code must never grant access or initiate a restore. Keep trial enrollment,
restore execution and command drivers in the test tree, outside the wheel.
Do not accept operator targets, real backups or production credentials in
these trials. No flag, configuration, environment variable or history row
may unlock recovery. Check the installed CLI remains closed during development.
Neither local nor CI success proves independent enforcement at a site.
Repeat the relevant trials on the candidate site before activation.

For the [single-machine developer drill](../../demo/README.md), also allow a
checkout-only driver in `demo/`. It creates both clusters, the fixture, keys
and repository itself. Sharing one trusted OS account makes the exercise
reproducible on a Mac but cannot establish independent authority or fencing.
Keep the driver out of the wheel and accept no caller-selected recovery inputs.

Qualify one Alpha configuration. An administrator operates a dedicated Linux
recovery host with one disposable, networkless Linux VM per attempt. Use the
tested x86-64 guest first. Keep the source, Restic credentials and signing key
outside it. Use separate bootstrap and worker accounts, private Unix sockets
and a fresh PostgreSQL 15 cluster. Require patched 15.x tools and server
(15.20 minimum), UTF-8 and the [signed integer-table profile](https://github.com/wjyi0615/finrecover/blob/v0.1.0/docs/requirements-v0.1.md#phase-5-acceptance).
Allow manual provisioning and enrollment. Exclude arbitrary targets, shared
workers, resumed guests and other providers. Compose and QEMU are test tools.
No cloud SDK or platform-specific restore implementation is required.

## Evidence and limits

* [Integrated drill](https://github.com/wjyi0615/finrecover/pull/39) and
  [independent fixture policy](https://github.com/wjyi0615/finrecover/pull/41)
  exercise real signed restore, restricted reading, outsider denial and closed
  restart. One administrator controls the fixtures. A live clone can retain
  boot identity. Another process inside the worker boundary can share access.
* [Shared controls](https://github.com/wjyi0615/finrecover/pull/35) demonstrate
  first access by the wrong process and a late write. The
  [expiry experiment](https://github.com/wjyi0615/finrecover/pull/43)
  finds a local commit without acknowledgement. Its fallback allows a gap
  after primary expiry and shares the same host. A passing test reproduces
  this risk. No test interval is an approved lease or service RTO.
* The [guest handoff](https://github.com/wjyi0615/finrecover/blob/v0.1.0/docs/recovery.md#handoff-after-the-restore-client-exits)
  keeps a restricted reader under the same live authority across client exit.
  Holding that session avoids reopening database admission for verification.
  Authority loss invalidates the reference. This covers a fixed fixture only.
  SQLite v1 accepts backup operations only.

## Evidence required to reconsider

1. **Deployment trust.** Identify the actual administrative boundary, trusted
   clock and enforcement owner. Independently check the live source, current
   key and revocations, worker exclusivity and absence of production routes.
   Reject substituted or stale evidence, a competing worker and replay from
   a copied live identity before any writes. If live cloning cannot be excluded
   or fenced, reject the environment.
2. **Resource expiry.** Establish a resource-enforced end to write authority.
   Budget termination before the lease ends. Demonstrate loss of the controller
   and primary enforcement path with an active writer, including a stalled
   runtime. Test the common failure domain. Require confirmed exclusion by
   expiry and closed restart. A missed deadline fails qualification even if a
   later kill succeeds. On uncertainty quarantine, deny success and forbid
   automatic retry. An operator declaration or a second timer alone cannot
   satisfy this condition.
3. **Continuity across commands.** On the candidate deployment exit the restore
   client while the authority retains the sealed allocation. From a fresh
   process authenticate the same service, restore ID, full snapshot, digest,
   epoch, route and live target. Permit only the intended read-only verifier.
   Reject competing writes, substitution, stale IDs and authority loss before,
   between and during reads. Require quarantine on interruption.

For site qualification, start with the deployment and expiry decision.
Record who can stop the resource if the external host stalls and how stale
access is prevented. Stop site qualification if independent enforcement
or an equivalent fail-closed mechanism is missing. Repeating the same
guest tests cannot close this gap.
Track site evidence separately in [#46](https://github.com/wjyi0615/finrecover/issues/46).
Review all three conditions and ADR 0004 before a separate change enables
either command for that enrolled environment. Recheck live authorization
on every attempt. Phase 5.5 then requires the installed workflow there.

For the later durable handoff, reserve one restore ID per attempt before
writes. Bind it to the authenticated allocation and evidence above. Keep
restored pending verification, verified and indeterminate outcomes distinct.
Local history records the outcome and an opaque reference only. It cannot
grant access or renew a lease. Implement minimum admission storage before
public writes, preserve backup rows on migration and finish queries in 5.4.
Full product verification remains in 5.3. No schema or CLI changes here.
