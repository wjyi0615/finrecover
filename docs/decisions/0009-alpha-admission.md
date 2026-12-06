# ADR 0009 — Phase 5.1 recovery admission review

## Decision

Keep Phase 5.1-B open and Phase 5.2 blocked under
[#21](https://github.com/wjyi0615/finrecover/issues/21) and
[#7](https://github.com/wjyi0615/finrecover/issues/7). No deployment is
currently approved for product recovery. Backup and listing are unchanged.
ADRs 0004, 0006 and 0008 still apply.

Qualify one Alpha configuration. An administrator operates a dedicated Linux
recovery host with one disposable, networkless Linux VM per attempt. Use the
tested x86-64 guest first. Keep the source, Restic credentials and signing key
outside it. Use separate bootstrap and worker accounts, private Unix sockets
and a fresh PostgreSQL 15 cluster. Require patched 15.x tools and server
(15.20 minimum), UTF-8 and the [signed integer-table profile](../requirements-v0.1.md#phase-5-acceptance).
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
* The [guest handoff](../recovery.md#handoff-after-the-restore-client-exits)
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

Start with the deployment and expiry decision. Record who can stop the
resource if the external host stalls and how stale access is prevented. If
there is no independent enforcement or equivalent fail-closed mechanism,
stop there. Repeating the same guest tests cannot close this gap.
Track site evidence separately in [#46](https://github.com/wjyi0615/finrecover/issues/46).

For the later durable handoff, reserve one restore ID per attempt before
writes. Bind it to the authenticated allocation and evidence above. Keep
restored pending verification, verified and indeterminate outcomes distinct.
Local history records the outcome and an opaque reference only. It cannot
grant access or renew a lease. Implement minimum admission storage before
public writes, preserve backup rows on migration and finish queries in 5.4.
Full product verification remains in 5.3. No schema or CLI changes here.
