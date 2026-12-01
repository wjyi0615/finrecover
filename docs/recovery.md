# Recovery safety design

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
