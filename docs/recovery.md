# Recovery safety design

> This describes earlier experiments. The released commands follow
> [ADR 0010](decisions/0010-disposable-verify.md) for `verify` and
> [ADR 0011](decisions/0011-restore-into-new-database.md) for `restore`.

This is a design constraint, not an implemented recovery feature or runbook.
Do not execute a production restore with this scaffold.

1. Select an existing snapshot belonging to the configured service. Verify its
   metadata and archive integrity before connecting to a recovery destination.
2. Resolve source/target endpoints, including DNS/IPv6 aliases and PostgreSQL
   connection overrides. Different URLs, hostnames, ports, users or DB names alone
   do not prove isolation. Proxies and clones make identity inference harder.
3. Require positively identified source and recovery clusters, database identity,
   and a trustworthy isolation policy. PostgreSQL cluster identifiers can assist
   where privileges allow, but cloned identifiers and proxy routing require care.
   A connection that cannot supply the required evidence must fail closed.
4. Restrict the initial feature to dedicated disposable recovery infrastructure.
   The recovery role must have no source or production privileges. An arbitrary
   user-supplied connection cannot make a production target safe.
5. Verify the target has no user objects or data. Do not use `--clean` to make it
   empty, and do not drop/recreate an existing database. Prevent concurrent writers
   and bind validation to the same target used by restore to address TOCTOU risk.
6. Use checked, time-limited `pg_restore` into that target. On failure leave a
   failed job and report the disposable target's partial state; never retry or
   delete it silently.
7. Reconnect and compare schema plus approved read-only verification query results.
   An exited process or existing dump alone does not establish recovery success.
8. Record restore/verification outcomes separately and the measured DB restore
   duration. Application readiness requires additional checks, outside v0.1 scope.

The concrete isolation proof, privilege requirements, concurrent-writer prevention
and identity queries must be settled with real PostgreSQL negative tests in the
restore Issue before implementing the command. If they cannot be established,
restore remains unavailable rather than offering an unsafe override.

No retention deletion, source mutation, PITR, automatic drill environment or RPO
calculation is implemented in Phase 0. Exact recovery-point timestamps may be
unknown for logical dumps; record that limit rather than fabricating data-loss metrics.

## Closed allocation trial

Phase 5.1-B is an internal experiment. No command accepts an endpoint or
admits a loader. The only successful observation is a stopped, quarantined
cluster with `recovery_authorized=false`. Never use this record as a grant.

The source side checks the Restic snapshot and manifest. The offline side
rechecks the signed service, full snapshot, run, enrolled source, archive
digest and profile coverage. It holds the verified copy open read-only after
unlinking it. The receiver cannot independently query Restic or a live source.
The test administrator installs synthetic public policy from a separate fixture
volume. Real policy must arrive independently of the sender and backup.

Use a fresh disposable Compose project with synthetic data only. The first
command builds the image and leaves a private transfer volume for the second.
The final command removes only this test project's containers and volumes.

```sh
docker compose -p finrecover-trial -f tests/integration/compose.yaml up --build --abort-on-container-exit --exit-code-from tests
bash tests/integration/enrollment.sh finrecover-trial
python3 tests/integration/enrolled_deadline.py finrecover-trial
python3 tests/integration/shared_admission.py finrecover-trial
bash tests/integration/fence.sh finrecover-trial
docker compose -p finrecover-trial -f tests/integration/compose.yaml down --volumes --remove-orphans
```

The fixture installer runs as container UID 0 with all capabilities dropped.
Its only persistent writable mount is an empty test registration volume.
The authority and worker run separately without root or network access.
The image contains a synthetic machine ID. Never install its policy on a host.

An interrupted authority can leave a running postmaster. Preserve the private
run directory and `active` marker for inspection. Never clear a marker based on
age or PID alone. Only the trusted authority may establish that all access has
ended and retire its disposable resources. No automatic adoption or cleanup
of a target is implemented. See [ADR 0007](decisions/0007-closed-allocation.md)
and [the remaining gate](https://github.com/wjyi0615/finrecover/issues/21).

## Administrator enrollment and worker separation

The closed trial accepts one administrator-installed registration at
`/etc/finrecover/recovery.json`. The service configuration selects its
environment name. A caller cannot supply a policy path or enroll a target.
The file and its parent directories must be root-owned, without symlinks
or group/other write access. Use a regular file with one link. Both accounts
need read access. Include only public policy and local identity metadata.

| Field | Required binding |
| --- | --- |
| `environment` | Exact local selector, never a DSN |
| `machine_id`, `boot_id` | Protected machine ID and current Linux boot ID |
| `authority`, `worker` | Distinct non-root numeric `uid` and primary `gid` pairs |
| `valid_from`, `expires_at` | UTC Unix seconds, at most 24 hours, exclusive end |
| `producer` | Independently approved [public producer policy](backup.md#issue-a-signed-producer-receipt), including source, key, expiry and revocations |

Both processes require loopback only, no additional groups, no Linux capabilities
and no-new-privileges. The authority owns private `/var/lib/finrecover` and
starts PostgreSQL. The worker owns `/run/finrecover-worker` and accepts one
local request. Each checks the kernel credentials of the connected peer.
The authority compares the registration digest before sending an unlinked,
read-only archive descriptor. The worker checks its owner, mode, size and
digest, then renders the profile without a database connection. Neither a
worker acknowledgment nor a matching registration grants database access.

See [ADR 0008](decisions/0008-host-enrollment.md) for trust assumptions.
Keep the host closed after reboot until an administrator independently
revalidates it. A fresh registration cannot clear a previous interrupted run.

## Enrolled drill with an external deadline

This Compose experiment accepts only the signed two-table synthetic fixture.
Run it once per fresh project after the enrollment trial. Only test code
performs the restore. The installed CLI still has no recovery grant.

The administrator fixture supplies the boot and account binding. The authority
checks provenance, allocates a fresh cluster and authenticates the inspection
worker. The worker checks the archive profile and uses that same read-only
descriptor for single-transaction restore. A temporary hard link exposes the
actual Unix socket on a read-only worker mount. PostgreSQL peer authentication
maps the enrolled OS account to the run-specific restricted loader. The worker
checks the server peer and must fail to publish an alternate socket link.

A deliberate catalog conflict holds the restore transaction while the authority
withdraws the link, restores the private socket mode, disables loader login
and closes admission. The clean case releases the conflict, checks the same
cluster and hands off to a restricted database reader under the authority OS
account. That session checks the expected database OID, read-only mode and
the exact schema and contents of the two signed fixture tables with admission
closed again. The cluster stops and remains quarantined.

Before admission the harness arms a host guard and a separate observer. The
guard terminates the authority container at 25 seconds. The observer requires
confirmation by 35 seconds or attempts termination itself with another 10
seconds for confirmation. The harness exercises four authority suspensions.

| Suspended authority | Required observation |
| --- | --- |
| Restore blocked on the catalog conflict | Primary terminates the container and the loader fails |
| Read-only verification in progress | Primary terminates the container after the loader has succeeded |
| Blocked restore and killed primary | Confirm guard death and require fallback termination |
| Committed restore and stopped primary | Confirm guard suspension and require fallback termination without a completion message |

In the last case the original bootstrap session releases its own conflict and
reads the committed fixture row with admission still closed. The worker
withholds its result and observes channel closure. This is evidence that a
missing result can follow a commit. The operation stays indeterminate. Never
retry it or infer rollback. Every interruption must retain quarantine, refuse
epoch reuse and explicitly deny ordinary restart access.

These intervals bound the experiment only. Writes can race termination.
Both observers depend on the same host and container runtime. Simultaneous
loss, a hard commit cutoff and real deployment isolation remain unproven.
The fixture assumes exclusive control of the worker UID. It does not exclude a
compromised peer, cloned host or malicious administrator. The catalog conflict
coordinates the experiment and cannot authorize arbitrary archives. Keep
product writes disabled pending deployment-specific isolation under #21.

## Private route control

The private drill uses one fresh Compose project per allocation. Only the
authority and its worker mount the two private socket volumes. The worker
sees the database route read-only. Before archive delivery, another container
with the same numeric UID and the exact connection details must fail to find
the live socket. Only then may the worker receive the inspected archive,
restore without a catalog conflict and hand off to the restricted reader.
The authority withdraws the route and checks for zero remaining sessions.

This separates mount access across containers. It assumes exclusive control
inside the worker and a trusted runtime. It does not assign a unique host UID,
exclude a second process inside that container or authorize sharing a project.

## Handoff after the restore client exits

The [guest experiment](https://github.com/wjyi0615/finrecover/issues/47)
uses separate restore and verification processes. Run the reboot trial below
to reproduce it. There are no installed recovery commands.

Before granting loader login, the authority reserves the allocation epoch
as the restore ID. It creates a private `attempt.json` exactly once and
syncs the reference and directory entries. Duplicate or failed persistence
stops admission and leaves quarantine in place. The record describes intent
only. It cannot establish whether PostgreSQL committed, resume a lost
session or replace the live authority. It lives on the disposable disk.

### Restore outcome and timing

The disposable handoff returns JSON with the original reference fields
(`service`, `restore_id`, `snapshot_id`, `binding`) and the following fields.
Only the four reference fields go to the verifier. The wire format is internal.

| Field | Meaning |
| --- | --- |
| `status` | `restored_pending_verification` only after the worker acknowledges the exact archive and the authority checks the live seal and reservation |
| `database_restore_ns` | Worker monotonic interval around the successful `pg_restore` subprocess, including startup and exit |
| `restore_total_ns` | Authority monotonic interval from the armed attempt through the seal and reservation checks, including local artifact checks and cluster setup |

The total excludes earlier backup retrieval and staging outside the guest,
waiting for a verification request, verification and disposal. Neither
interval measures service RTO. The worker reports its own duration over the
authenticated socket. The authority rejects missing, malformed, mismatched
or impossible measurements. No cross-process clock subtraction is needed.

For a timeout or cancellation observed by the live authority, the result
includes the restore ID and a fixed `failure_code` of `timeout` or `cancelled`.
The authority exits unsuccessfully, leaves both durations null and supplies
no verification reference. Classification depends on the last certain fact.

| Evidence | Status |
| --- | --- |
| The original authority knows it never began opening loader access | `failed` |
| Admission changes may have begun, even if login is closed again | `indeterminate` |
| Only quarantine evidence survives | `indeterminate` |

The boundary precedes the first peer or grant change. A failure at that
point can race a server-side change. A pre-admission failure says nothing
about disposal of the fresh cluster. Both paths retain quarantine and
block automatic reuse. The Compose drill exercises a socket timeout and
SIGINT before admission and again with a real loader transaction waiting
on a catalog lock. It checks the live report separately from restart denial.

If the worker disconnects before acknowledgement, sends an invalid result
or names another archive, the live authority reports `worker_unconfirmed`.
The status is `indeterminate`, both durations are null and no verifier
reference is issued. A receive timeout retains the `timeout` code. The
Compose trial exits the worker immediately after pg_restore succeeds. An
existing witness session sees the committed row. The authority must still
quarantine the allocation and refuse reuse after restart.

The guest trial adds a row to the synthetic source after backup. It compares
the source identity, fixture columns, constraints and rows before and after
the guest runs. The sealed reader expects only the signed snapshot contents.
This checks the fixture at both endpoints. Deployment isolation, independent
expiry and live access control remain open in
[#46](https://github.com/wjyi0615/finrecover/issues/46) under
[ADR 0009](decisions/0009-alpha-admission.md).

If the authority dies it cannot send a final result. The interrupted Compose
drill reports `indeterminate` during quarantine inspection, with only the
restore ID and null durations. This applies even when a committed row was
observed without acknowledgement. Never retry, adopt or claim verification
from a reservation or an earlier pending result.

### Sealed reader

After restore the authority withdraws the loader socket and disables login.
It opens a restricted repeatable-read, read-only transaction, closes admission
again and checks that only this reader remains. The restore worker receives
a reference and exits. The authority retains the original session, epoch,
route and signed evidence. A later client requests verification through
a one-use Unix socket. It cannot provide SQL, credentials or a database path.

The reference selects the service, restore epoch and full snapshot. Its
digest covers the epoch, registration, live target identity and signed receipt,
including the backup run and archive digest. Both peers check OS credentials.
Only the dedicated guest requester may redeem the exact reference. Invalid
requests cannot extend the deadline. Before reading, the authority checks
policy, quarantine, route identity, admission and the existing reader again.
The saved record and current evidence must match the original in-memory
reference at handoff, before reading and before confirming verification.
No other process can resume a lost authority.

### Signed comparison in the disposable guest

The same repeatable-read, read-only transaction checks the closed database
OID, restricted verifier and full PG15 object inventory. It requires exactly
the signed tables, ordered int4 columns, nullability and named primary keys.
Only validated identifiers from the live catalog enter the fixed COPY query.
For each table the reader streams rows in primary-key order, checks an
independent count and compares the canonical SHA-256 digest with the receipt.
Receipt data cannot supply SQL. The trial still admits only its synthetic
fixture. Separate disposable tests cover other layouts and multi-chunk reads.

The authority rechecks the seal after comparison. Only after reader completion,
cluster shutdown and final binding checks can the requester receive the exact
reference with `status=verified` and a positive `verification_ns`. This monotonic
interval covers comparison, the final live seal check and reader commit. It
excludes restore, client wait and cluster disposal. Missing confirmation
never proves verification. Mismatch leaves the allocation quarantined.
The guest changes one value before sealing in a separate fault trial. The
row count stays constant, verification fails and the reference cannot be reused.
Installed recovery commands remain disabled under ADR 0009.

The runner first tests changed rows, changed storage after loader exit, expiry and route
substitution on a separate disposable disk. Both that disk and a cold copy
must reject the old registration and reuse on reboot. These independent
cases run outside the fixed commit observation window.
The timed guest checks a competing bootstrap write, a wrong requester,
altered fields, cross-run and duplicate use, authority death and interruption
during verification. After abrupt authority loss the
database can remain running with admission closed until external removal.
An absent result is indeterminate. Interrupted allocations must reject reuse
and ordinary access after reboot and on the cold copy.

This bounded experiment relies on the live authority, trusted guest setup
and external expiry. It has no durable product history or restart adoption.
Endpoint checks cannot prove continuous protection against a privileged
attacker. Track deployment evidence in
[#46](https://github.com/wjyi0615/finrecover/issues/46).

### Disposable recovery history

Each disposable authority uses a private trial database. The installed
`history SERVICE` and `status` readers understand both schema versions.
No trial rows are imported into operator state. No installed command can
start recovery. See [ADR 0005](decisions/0005-local-job-history.md#phase-54-decision).

| Commit | Evidence and boundary |
| --- | --- |
| Restore running | After authenticated reservation and before loader admission. Record the signed backup ID, snapshot, archive digest, restore ID and a one-way allocation reference. |
| Restored pending verification | After load acknowledgement and live seal checks. Record both restore intervals before handing off. This remains the historical load outcome even after a later check. |
| Verify running | After authenticating the request and matching the live attempt. Commit a new job linked to the pending load, then recheck isolation before comparison. |
| Verified | After comparison, reader completion, shutdown and final binding checks. Commit the verification interval before replying. Delivery can still fail. |
| Failed or indeterminate | A proven pre-admission interruption or a comparison mismatch can fail definitively. Lost completion after possible admission remains indeterminate. No confirmed durations are inferred. |

SQLite transactions never span external work. A failed write stops progress
and withholds success. The last committed row may remain running after a crash
or failed terminal write. Neither a pending load nor a verified observation
permits adoption, automatic retry or access. The live authority and independent
expiry remain mandatory. Backup reconciliation ignores recovery rows.

## Admission decision for Phase 5.2

The [revised decision](decisions/0009-alpha-admission.md) allows work on
restore, verification and history in disposable synthetic trials. Reuse the
sealed handoff above. The deployment checks below still apply before either
installed command can run. Track them in #46 through Phase 5.5.

Keep product recovery disabled. A passing shared admission test reproduces
two unsafe conditions in a disposable fixture. It must never grant access.

1. Publish the same socket without a catalog conflict. Require rejection of
   an unrelated UID. A separate client sharing the worker UID and mount must
   be able to take the first loader session without receiving the inspected
   archive. The role limit rejects the next client. It cannot choose the first.
2. Withdraw the route, disable login and close database admission. Suspend
   the authority and both host timers while PostgreSQL keeps running. After
   the confirmation window, require a commit and read the row in a new
   transaction. Terminate the allocation and check denied reuse and restart.
   Quarantine cannot undo a commit. This models lost supervision with a live
   database. The separate guest power cut tests closed restart.

Before enabling recovery, independently qualify a dedicated Linux deployment
with one isolated worker identity and private route per run. Prove another
process cannot reach that route or inherit access, including before the first
connection. Bind the live source and policy to the enrolled host and exclude
production routes and clones. Demonstrate that loss of supervision prevents
late writes through verification, including a stalled runtime. Two timers
on that runtime cannot establish this. Preserve quarantine on uncertainty.
The guest drill combines private access and external expiry with synthetic
enrollment. Repeat both on the independently enrolled deployment through
the end of verification.
Track evidence in [#21](https://github.com/wjyi0615/finrecover/issues/21).

## Deployment preflight

Start with the component that can stop **every possible writer** if the
recovery host and its runtime stop responding. Identify its administrator,
clock, failure domain and restart policy. If the answer depends on the stalled
host running another command, stop before admitting a loader. Keep using
synthetic development tests only.

For example, a candidate could use one expendable, single-supply Linux host
with an independently controlled power cutoff armed before admission.
The cutoff must remain effective through controller and communications loss.
Exclude alternate power, failover, live copies and automatic restart. A power
switch alone proves none of these properties. Never run a power-loss trial on
a workstation, a shared host or a production resource.

A second VM or timer on one development Mac shares the host failure domain.
The [Linux guest experiment](https://github.com/wjyi0615/finrecover/actions/runs/47972201168/job/147160780714)
deliberately missed primary expiry and demonstrated later removal and closed
restart. It cannot supply the missing host-loss evidence.

### First site trial

1. Use a dedicated disposable host and synthetic data. Fix the original lease
   deadline on an independent clock. Establish upper bounds for actuation,
   observation delay and clock uncertainty. Arm the cutoff at least their sum
   before expiry, with a positive margin. Refuse admission if any bound is
   unknown, arming is unconfirmed or the worker can extend the deadline.
2. With a real transaction active, test loss of the controller, primary timer,
   runtime and their combined failure. Include a pending commit. Exercise loss
   of the external control path as well. Observe exclusion independently.
   A stop request, lost connection or missing acknowledgement proves neither
   exclusion nor rollback.
3. Record the original deadline, armed cutoff, latest confirmed exclusion
   including uncertainty, restart and replay results, and disposition for
   each fault. Use relative times and sanitized evidence in
   [#46](https://github.com/wjyi0615/finrecover/issues/46). Keep identities,
   credentials and raw traces private. Late or missing proof rejects the site.
   Quarantine uncertain attempts and forbid retry or reuse.
4. Only after expiry passes, qualify live source and signing policy freshness,
   exclusive accounts and routes, clone resistance and continuous isolation
   through verifier exit on the same deployment. Review all evidence under
   [#21](https://github.com/wjyi0615/finrecover/issues/21) and
   [ADR 0009](decisions/0009-alpha-admission.md) before any activation PR.

## Session eviction trial

Run the commands above on a disposable Linux Docker host with GNU timeout.
Use a fresh project for each run. Always run the final cleanup command, even
after a failed assertion. The script uses a separate synthetic volume and
never reads backup data. It deliberately interrupts private test processes.

The proposed host authority must own the lifetime of the entire disposable
PostgreSQL instance. The controller must have no power to extend its deadline,
move a worker outside containment or reuse the epoch. The trial tests just one
mechanism. When the init process in a private [Linux PID namespace](https://man7.org/linux/man-pages/man7/pid_namespaces.7.html)
exits, the kernel terminates the remaining processes there. This sacrifices the
whole allocation on uncertainty. Product recovery remains disabled.

The controller starts PostgreSQL inside that namespace. A second container
uses the same synthetic bootstrap UID and socket to insert a row in an open
transaction. The controller checks for a real transaction ID and a sleeping
backend before triggering each fault. The observer survives outside the
namespace and must see both the inserted value and a lost connection.

| Fault | Required observation |
| --- | --- |
| Controller killed | Supervisor observes child death and exits |
| Deadline expires | Controller is stopped and the independent supervisor exits at its deadline |
| Supervisor exits abruptly | Active controller and database lose their namespace without SQL cleanup |
| Supervisor stopped | The same transaction can insert again after the deadline while the supervisor remains stopped |
| Supervisor stopped with external termination | The external observer must lose its session before the original deadline |

Each case must also refuse reuse of the interrupted epoch. A separate test
process starts the same data directory normally, without repairing lock files
or overriding authentication. PostgreSQL must explicitly reject the bootstrap
peer on both databases. A timeout or unreachable server fails the check.

The suspension cases stop only the namespace supervisor. The negative control
requires an observed late insert inside an uncommitted transaction. The positive
control uses a separate host timer to terminate the disposable container early.
The five-second delay leaves room to observe disconnection before the original
30-second test deadline. Neither number defines a supported lease or service RTO.

This experiment uses a shared test UID and writable fixture volume. It proves
neither authority separation nor an exact commit cutoff. The host timer is a
test action. Its own failure or suspension remains outside the experiment.
Continuous route protection, transaction outcome and a sealed handoff remain open.
Keep uncertain jobs quarantined. Before admission, qualify these properties on
the dedicated host under [#21](https://github.com/wjyi0615/finrecover/issues/21).

## Abrupt Linux guest reboot

The x86_64 CI job starts a networkless QEMU guest on a synthetic ext4 disk.
Before backup the fixture administrator generates a disposable signing key
and queries the selected PostgreSQL instance directly for its system ID,
database OID and name. The administrator pins these values, the public key,
service, profile and validity window outside the producer. Only the signing
fixture receives the private key on temporary storage. The guest receives
the administrator policy separately from the archive, snapshot ID and signed
bundle. No sender policy or private key enters the guest.
Before launch the host fixes two deadlines. Separate host processes hold
Linux process descriptors for this emulator. The test suspends the primary
timer before its 220-second deadline. The fallback must remove the guest at
240 seconds with another ten seconds to confirm exit. Neither timer waits
for guest progress. The interval after the missed deadline is unsafe.

Guest init installs the fixture registration. The authority and worker drop
capabilities and use distinct accounts. Private mount and PID namespaces hide
both sockets from a competing client with the same UID. Before each handoff
that client must fail to reach the published socket. One allocation completes
the signed restore and restricted reader checks. A second loses its authority.
The last stops its authority
inside verification with database admission closed. A separate observer must
still see the stopped authority and sealed reader during the final sample.

The separate writer cluster keeps one transaction open. Another session
issues a real commit with synchronous replication configured to wait for an
absent standby. This deliberately holds acknowledgement after local WAL flush.
Guest init confirms supervisor suspension. An observer must see the open
writer, pending commit and interrupted reader before primary expiry and
again in the final ten seconds before external removal.

Before PostgreSQL restarts, the test uses pg_waldump on the recorded transaction
and WAL range to require a local commit record. This is offline diagnostic
evidence only. The interrupted operation remains indeterminate. Never infer
rollback from lost acknowledgement, report recovery success or retry it.
Both interrupted allocations must refuse admission again after the restart
check and retain their original quarantine without a replacement allocation.
This tests the allocation boundary. Product recovery remains disabled.

The second
boot must have a new kernel boot ID and the original interrupted epoch. The
old host fields must pass against the old boot and fail against the current
one. Reuse must fail and ordinary PostgreSQL restart must explicitly deny
both bootstrap connections for each interrupted allocation. Missing evidence
fails the job. The interrupted reader never counts as successful verification.
Before restarting, the host copies the powered-off disk. The copy must also
reject both stale registrations with the same machine identity and valid time
window, refuse epoch reuse and deny ordinary access. A live memory clone can
retain a boot ID. This cold-copy check cannot detect such a clone.

To repeat, use a disposable Ubuntu x86_64 runner with Docker, Python, GNU tar,
fakeroot, e2fsprogs and qemu-system-x86. Run from the repository root.

```sh
docker build -t finrecover-integration:local -f tests/integration/Dockerfile .
bash tests/integration/reboot.sh
```

The test uses software emulation, a fresh temporary disk and synthetic host
fields. It does not reboot the runner or mount host devices. The disposable
runner owns the temporary image and serial logs. This covers one abrupt guest
restart after the marker was persisted. It cannot prove physical storage
durability, site boot policy, full enrollment or isolation through verification.
The guest trusts its synthetic installer and namespace setup. The same CI
administrator controls both sides. A deployment still needs independent
administrator enrollment, authenticated source access, current key revocation
information, exclusive control inside the worker namespace and an external
way to reject live clones or replay. A matching local registration alone
cannot establish those properties. Keep product admission disabled.
Both timers share the external host, kernel and clock. Their simultaneous
loss remains outside this guarantee. The observation is sampled. The test
spans expiry during acknowledgement and cannot guarantee an exact cutoff
for durable writes. A deployment requiring such a cutoff must stay closed
unless independent enforcement can establish it.

## Phase 3.1 decision for Issue #7

The first supported destination is a dedicated, single-tenant PostgreSQL recovery
instance under a trusted local provisioner. An operator-supplied server URL,
an empty catalog, an advisory lock, or a caller-set "isolated" flag cannot authorize
writes. The existing `recovery.target_env` can select an enrolled destination.
It cannot enroll one. Arbitrary network endpoints, connection pools, shared
clusters and physical clones are outside the initial profile.

### Isolation contract before any restore writes

- A trusted provisioner owns the target bootstrap capability, separate from
  the CLI and absent on the source. It provisions a fresh instance from initdb,
  an exclusive local Unix socket in protected directories, no TCP listener,
  no untrusted co-tenants or background writers, restricted client authentication
  and a one-use restore identity. The service's source credentials never reach
  the target or pg_restore. Source identification needs a read-only connection.
- Require authenticated, out-of-band enrollment binding service, source cluster
  identity at backup time, allowed target instance identity, immutable socket
  route, database, role, snapshot ID, run ID and lease lifetime. Only the
  provisioner can issue it. An identity query may use a specific EXECUTE grant
  on pg_catalog.pg_control_system(). No general superuser grant to the CLI.
  Compare live source and target system_identifier values to their enrolled
  values. Reject missing evidence, equal IDs (including clones), inaccessible
  source, or mismatches before allowing target provisioning or restore.
- The provisioner creates a **new uniquely named** database from pristine
  template0 with ALLOW_CONNECTIONS false. A name collision fails. Never adopt
  or erase a previously used database, even if tables look empty. Revoke PUBLIC
  database privileges, grant only CONNECT to the dedicated login and open the
  database under the exclusive lease. Bootstrap grants only the schema rights
  needed for the supported archive profile. Use a NOLOGIN administrative owner.
  The restore role has no source login, memberships, elevated attributes, or
  ability to administer the cluster. Separate setup authority from archive SQL.
- Validate database OID/name, cluster ID, role, absence of unexpected sessions,
  and baseline catalogs against the provisioned template. Include user schemas,
  relations/sequences, routines, types, extensions and large objects. Baseline
  objects such as public and plpgsql are expected. A table-only scan misses data
  and executable objects. The fresh-allocation receipt is required even when
  all catalog checks pass.
- Hold the exclusive destination lease across setup, checks, pg_restore, and
  verification. The provisioner must prevent new writers (including another
  invocation using the same role), route replacement, process restart/failover,
  and privileged administrative changes throughout. Only the provisioner and
  per-run controller may access the socket and credentials. Use a private
  immutable mount/namespace, dedicated OS identities and denied source egress.
  A local flock additionally serializes this controller. Reconnecting through
  the same path or checking pg_stat_activity once does not bind later commands.
  If exclusivity or route continuity cannot be enforced, refuse the operation.
  After lease loss or interruption, fence/quarantine the instance, terminate
  workers, and require a new allocation. Never reopen an old target on retry.

### Implementation gates for the same feature branch

1. **3.2 — Authenticate and materialize the artifact.** Require the full 64-hex
   ID and an exact single snapshot. Match application, selected service and one
   canonical run tag to a strict, bounded manifest. Match version, service,
   run_id, positive byte count and SHA-256. Reject ambiguous/missing tags, type
   coercion, duplicate fields, unexpected archive paths/types and size overflow.
   Read only the two fixed regular files. Stream archive bytes to an exclusively
   created 0600 file in an owned 0700 workspace, count and hash while reading,
   enforce an independent disk quota and manifest size, and require tool exit
   zero before use. Keep the 4 MiB diagnostic/metadata budget and deadline
   separate from archive bytes. Pin verified bytes through execution and clean
   up on every handled failure. No DB write during this step.
2. **3.3 — Execute against the leased target.** Accept only trusted source SQL
   and snapshots from an explicitly authorized producer. Restic authentication
   and a matching internal hash cannot distinguish a malicious authorized writer.
   For the basic table/data profile, run pg_restore as the restricted role with
   --single-transaction, --exit-on-error, --no-owner and --no-privileges. No
   --clean, --create, DROP DATABASE, parallel workers or automatic retry.
   Fail closed on unsupported privileged objects/extensions or side effects.
   Keep credentials out of arguments, use minimal child environments, bound
   output and terminate the process group on timeout/cancellation.
3. **3.4 — Verify the actual outcome.** Bind subsequent verify to the same
   provisioned run, full snapshot ID, target identity and sealed post-restore
   state. Reconnect read-only using fixed, qualified checks and a safe search
   path. Compare approved schema/keys and stable ordered data counts/digests
   with trusted expected values captured at the dump's consistent snapshot.
   No user-supplied SQL. Missing expected evidence means verification cannot
   succeed. Emit sanitized JSON and distinguish download/integrity, DB restore,
   and verification times. DB restore duration ends at successful transaction
   completion. Service RTO requires separate application evidence.
4. **3.5 — Review and PR.** Require real Restic/PostgreSQL positive and negative
   integration cases, including credential isolation, a populated destination,
   route change, existing/concurrent writers, clone, lost lease, corrupted and
   cross-service archives, large files, rollback and post-restore mismatch.
   Publish observed outcomes with tested versions and limits before review.

**Open prerequisites.** The Phase 2 version-1 manifest contains neither source
cluster identity nor a backup-consistent schema/data expectation. Do not infer
them from current live rows. A trusted snapshot-specific sidecar or a versioned
producer contract with an exported PostgreSQL snapshot shared by dump and
evidence collection is needed. Legacy snapshots require equivalent independent
evidence or must be rejected. Define signing/provisioner key custody, lease and
receipt validation, OS isolation enforcement, approved object profile, canonical
digest semantics and supported versions before enabling restore. A timestamp,
DSN comparison or SQL probe cannot substitute for those external guarantees.

### Reproduce the design probe

Run `python3 tests/design/probe_recovery.py` as a non-root user with PostgreSQL
15 server/client tools on PATH. The probe creates its own disposable clusters
under a private temporary directory with TCP disabled. It ignores inherited
PostgreSQL connection variables. Local trust authentication is test-only and
assumes sole control of the OS account. This probe exercises database semantics,
not the future isolation provider, Restic downloader or product commands.

References: [PostgreSQL 15 CREATE DATABASE](https://www.postgresql.org/docs/15/sql-createdatabase.html),
[client authentication](https://www.postgresql.org/docs/15/auth-pg-hba-conf.html),
[pg_restore flags and archive trust](https://www.postgresql.org/docs/15/app-pgrestore.html).

### Observed in 3.1

The standalone probe passed on PostgreSQL 15.20 (macOS ARM64), built from the
checksum-verified upstream source. Three real local servers exercised these cases:

| Probe | Observed result | Design consequence |
| --- | --- | --- |
| Separately initialized instances, another DB in the source, and an offline physical copy | Independent instances had distinct system IDs. A second database, socket alias and physical copy reported the source ID. | Reject equality. Require independent enrollment even for distinct IDs. |
| Replace a disposable socket alias between connections | The second query reached another cluster. | Pin routing for the entire lease, including the separate pg_restore connection. |
| Remove/grant EXECUTE on the control function | The restricted login was denied and then obtained the same ID as bootstrap after a narrow grant. The loader login did not exist on source. | Fail on unavailable evidence. Grant only the identity capability where required. |
| Create closed from template0, revoke PUBLIC, then open | Closed database rejected loader. After opening, outsider was denied. Loader could neither create roles nor create public tables before its schema grant. An existing DB name was rejected. | Provision a new DB and grant privileges before admitting the restore login. |
| Revoke CONNECT from an already connected writer | A new connection failed, but the original session inserted a row. | Exclude writers from birth and retain exclusivity. ACL changes alone cannot fence existing sessions. |
| Restricted-role restore of two simple tables | A separate read confirmed fixture row 7 and its primary key. Source still returned row 7. On a deliberate target name conflict the earlier table creation rolled back and the pre-existing witness row remained. | Transactional restore works for this tested profile. Failures still quarantine the dedicated destination. |

The experiment used a locally generated trusted custom archive. Live Restic
retrieval, OS-level lease fencing, large archives and recovery timing remain for
the later implementation and integration gates.

### Phase 3.2 implementation

`artifact.verified_archive(config, service, full_id, state)` is an internal context
manager. It checks the exact snapshot ID in both lookup and inventory, requires
the three Phase 2 tags, and accepts only the regular files /manifest.json and
/database.dump. Manifest v1 has a 64 KiB cap. Its service, run ID, declared size,
UTC timestamps and SHA-256 must satisfy the producer contract.

Archive stdout goes to a private temporary file and incremental hash in 64 KiB
chunks. The 4 MiB diagnostic budget still applies to archive stderr and to
metadata commands. A separate 32 GiB per-archive cap can be lowered by the
caller; the operator must provision free space for concurrent operations.
Only a successful download with matching byte count, digest and PGDMP signature
yields the rewound open file. Consume it inside the context; exit closes it.

This check assumes a trusted Restic repository and writer. It establishes
artifact integrity and consistency of metadata. Source identity at backup time,
independent data expectations and the exclusive destination lease remain the
3.1 prerequisites for a DB restore.

### Phase 3.3 admission decision

**Product restore is disabled.** The default CLI rejects a restore request
before reading its configuration or contacting PostgreSQL. There is no override.
Issue #7 tracks independent backup-time producer/source evidence, archive-profile
approval, authenticated target enrollment and an enforceable lease covering
route continuity and commit. [ADR 0004](decisions/0004-restore-authorization.md)
lists the concrete evidence each authority must supply. Phase 3.2 accepts
self-consistent repository metadata and does not issue these authorizations.

The opt-in real-tool trial uses a private repository, independently initialized
clusters, a locally generated two-table fixture and a restricted target role.
It removes the named dump before using the verified open file as pg_restore
stdin. It checks an independent target row and primary key and rereads the
source fixture. A conflicting uncommitted table creation holds pg_restore
inside its transaction for the client-timeout and server-cancellation tests.
After timeout, test bootstrap terminates any remaining restore backend before
checking rollback. A separate trial releases a controller advisory lock while
a writer is in a transaction and checks whether that writer can still commit.
This controlled writer is test fault injection. In production, admitting it
would violate the lease before restore starts.

Run as a non-root user with PostgreSQL 15 server/client binaries and Restic on
PATH: `FINRECOVER_RESTORE_PROBE=1 uv run --locked pytest -qs tests/design/test_restore_boundary.py`.
The trial reports pg_restore wall time (including client startup and exit) and
elapsed time from archive lookup through independent reads. Provisioning, backup
creation and service startup are outside both measurements.

Enabling Phase 3.4 also requires a sealed, lease-bound target and trusted schema
and data expectations captured at the dump's consistent snapshot. The fixture
assertions do not supply such evidence for an operator's backup.

On macOS ARM64 with PostgreSQL 15.20, Restic 0.14.0 and Python 3.13.10, the
2,158-byte fixture took 0.0960 s in pg_restore and 2.7708 s from lookup through
the independent reads in one trial. The source row remained 7, the target had
row 7 and its primary key, and the interrupted transactions left no fixture
tables. In the advisory-lock experiment the existing writer committed after the
controller lost the lock. The full local suite passed 194 tests, including ten
integration tests. These timings apply only to this fixture.

### Local 3.3 producer and fencing trials

The opt-in trial also needs OpenSSH with `ssh-keygen -Y sign` and `-Y verify`.
The source session opens a read-only repeatable-read transaction, reads the
PostgreSQL system identifier and database OID/name, and exports its snapshot.
The session stays open until pg_dump finishes importing and using that snapshot.
A table created through a second connection after export exists on the source
and is absent from the restored fixture.

After Restic returns the full snapshot ID, the trial signs a detached receipt
with an ephemeral Ed25519 key. Its fields bind the service, run ID, snapshot ID,
archive SHA-256, captured source identity and fixture profile. Verification uses
a separate service-scoped allowed-signers file and signature namespace. It
exercises an unlisted signer, modified fields and a revoked key. These keys
share the test OS account. Operating the signing service, protecting the trust
policy and approving archive contents remain prerequisites for a real enrollment.

At the end of the trial, a bootstrap connection to the maintenance database
closes the dedicated target database to new connections, then terminates its
remaining backend and waits for termination. An already connected writer with
an open transaction cannot acknowledge a subsequent commit. The test checks
that no target sessions remain and leaves connections disabled. This exercises
the fencing action after the decision to quarantine. Automatic detection of
lease loss, authority over the entire instance and prevention of route changes
still need an independent provider. A commit already in flight at the decision
boundary has an unknown outcome and requires quarantine.

### 3.3 lease loss and 3.4 recovery verification in the local trial

A separate bootstrap process watches the controller's pipe for EOF and imposes
a deadline. Killing the controller or reaching the deadline while it is alive
causes bootstrap to close the fixture database and evict existing sessions.
The commit-race case sends COMMIT near controller death and requires quarantine
regardless of which operation wins. An unacknowledged commit remains ambiguous.
Each case allocates a fresh target. A failed or killed watchdog, host failure,
privileged neighbors and socket-route replacement are outside this enforcement.

For the two-table int4 fixture, the producer reads column order, types,
nullability, constraints, row counts and ordered SHA-256 values in the
transaction that exports the pg_dump snapshot. Each nullable integer contributes
a presence byte and, when present, four network-order bytes. These aggregate
queries operate on tiny fixtures. Expectations are part of the signed backup
receipt. A separate temporary enrollment key binds the fixture target cluster,
database OID/name, login names, service, full snapshot ID, digest and run ID.

After pg_restore exits, bootstrap disables the writer login and checks for
remaining target sessions. A fresh SELECT-only login reads the target identity
and observations in one read-only repeatable-read transaction with a fixed
catalog search path. Tests compare the clean result, a changed value with
unchanged count, and an added column. All three cases use actual restored data.
The DB restore interval and the subsequent verification interval are recorded
separately. Neither interval measures application readiness.

These are local tests under one OS account with trusted test bootstrap.
Production restore and verify still require externally enrolled authorities,
enforced archive admission, protected routes, durable lease fencing and a
sealed target bound to a real authorized run. In the verification trial the watcher is armed before the database opens,
stays active through restore and comparison, and closes admission on exit.

A native PostgreSQL 15.20 / Restic 0.14.0 run on macOS ARM64 passed 200 tests.
The final seven design cases also passed together. For the unchanged 2,158-byte
fixture, the pg_restore process took 0.0105 s and the separate read-only
comparison took 0.0069 s in one run. The other two restored fixtures reported
the expected data-only and schema-only differences.

The commit-race trial also stops the disposable PostgreSQL server immediately
after quarantine and starts it on the same data directory. It checks for a new
postmaster start time, the same database OID with connections disabled, and
rejection of the old login. This covers crash recovery after the fence committed.
A host or watchdog failure before fencing completes remains an open condition.

## Closed handoff in the signed fixture

The clean disposable trial deliberately blocks the real single-transaction
`pg_restore` on a catalog conflict. A second connection as the loader must
fail. Bootstrap disables loader login and closes database admission before
releasing the conflict. The admitted restore connection can finish. Its
measured duration includes this deliberate wait and cannot estimate service RTO.

After the writer exits, bootstrap checks that no target sessions remain.
It opens the database for grant preparation with the loader still disabled.
The verifier has SELECT access and starts a repeatable-read, read-only
transaction. Bootstrap closes admission again and disables verifier login.
Only the existing verifier session may remain. That session checks target
identity and the signed expectations. The database stays closed on exit.
The separate damage cases intentionally alter rows or schema before this
reader step to prove that both discrepancies are still detected.

This establishes PostgreSQL behavior in the trusted synthetic fixture. A
connection limit cannot authenticate the first caller. The catalog conflict
only synchronizes the test. Production admission still requires protected
route ownership, authenticated single-use access, independent expiry enforcement
and quarantine on uncertain outcomes. Keep #7 and #21 open.

## Detached producer check

The optional [producer mode](backup.md#issue-a-signed-producer-receipt)
issues receipts during a new backup. Enrollment remains manual. Ordinary
v1 backups lack independent evidence by default. Issue #7 still gates writes.

The caller supplies the selected service and full snapshot ID, an independently
enrolled source and profile, current OpenSSH allowed-signers and revocation
bytes, and the detached message and signature. An empty revocation list must be
an explicit policy decision. Never derive these trust inputs from Restic or
SQLite. The caller owns policy freshness, key custody and service scoping.
The test uses disposable keys and an explicit service principal.

1. Require the exact canonical JSON bytes used by the experiment (sorted keys,
   compact separators, ASCII escapes, no trailing newline, duplicate keys or
   non-finite values). Limit the receipt to 64 KiB and signature to 16 KiB.
   Require service, full snapshot ID, run ID, archive SHA-256, profile, source
   and a nonempty object of expected observations.
2. Match the source system identifier (decimal string), database OID (positive
   JSON integer) and database name against the independent selection. Verify
   the exact bytes with `ssh-keygen -Y verify`, principal `backup/SERVICE`,
   namespace `finrecover-backup-receipt-v1` and mandatory revocation input.
   Errors suppress raw diagnostics. Temporary evidence files are private.
3. Check the Restic identity, tags, inventory, manifest and streamed digest.
   Match the signed run ID and digest to those checks. Open both handles on
   the same private inode, unlink it while empty, then close the writer before
   returning the read-only handle at offset zero. The fixture passes that
   handle to pg_restore and compares observations with the signed expectations.

For the PG15 profile use the internal `issuance.enrolled_archive` reader with
an independently provisioned, current policy file. It verifies the detached
message, checks complete archive definitions and row counts, rechecks policy
and yields a rewound read-only descriptor. It never executes archive SQL.
The generic low-level signature check alone cannot establish freshness or
coverage. The signed row digests still need independent post-restore comparison.
The historical disposable fixture uses its own profile and policy inputs.
A production authority must still constrain capture, enforce the approved
object profile, independently enroll the producer and target, protect routes
and fence the lease through sealing and verification, including watchdog or
host failure. Recheck policy freshness at admission. Do not enable restore or
verify until the complete chain is demonstrated.
