# ADR 0010: Verify backups in a disposable container

Status: accepted. Supersedes [ADR 0004](0004-restore-authorization.md) and
[ADR 0009](0009-alpha-admission.md) for `finrecover verify` only.

## Context

ADR 0004 closed all database writes because FinRecover could not prove that an
operator-supplied target was isolated and empty. The conditions for reopening
them need a dedicated recovery host, so nobody could check their own backup.
The existing signed profile also accepts integer columns on PostgreSQL 15 only.

## Decision

`verify` creates its own target, uses it once and removes it. There is no option,
setting or environment variable that names a restore target, so there is no route
to a production database. This removes the risk that ADR 0004 guards against.
[ADR 0011](0011-restore-into-new-database.md) covers restoring on a real server.

The archive is untrusted SQL. The container runs as `postgres` with no network,
no published port, no host mount, no capabilities, `no-new-privileges`, and memory
and process limits. It receives no source address, repository password or signing
key. Only a Docker engine on a local Unix socket is accepted.

`backup` records a fingerprint by default. One read-only, repeatable-read session
exports the snapshot that `pg_dump` uses, reads every table and holds its
ACCESS SHARE locks until the dump ends, because TRUNCATE ignores older snapshots.
It does not block reads or writes. Manifest version 2 stores, in the encrypted repository:

- per table, the row count and the sum of `hashtextextended` over each row's text
- per object kind, a count and a SHA-256 over sorted names and types

Sums need no primary key or ordering and run inside the server. Output settings
such as time zone and date style are pinned. Definitions of constraints are not
compared: PostgreSQL rewrites some CHECK expressions on load, which would report
healthy backups as damaged.

A failed fingerprint never fails a backup. The result says `unavailable`.

The container uses the newer of the source server's and `pg_dump`'s major versions,
because older servers reject settings written by a newer `pg_dump`.

## Consequences

- A match shows that the backup restores and has the recorded contents. The hash
  finds damage and omissions. It does not stop someone who can write to the
  repository from replacing a backup and its fingerprint together.
- Access to Docker is equivalent to root on many hosts. A container escape is not
  prevented. Restored plaintext exists in the container until it is removed.
- A killed run can leave a container. The next `verify` for that service removes it
  and closes its history rows as `indeterminate`.
- Backups read each table once more. `--no-fingerprint` turns this off.
- `verify` has its own lock, so a long check does not block a scheduled backup.
