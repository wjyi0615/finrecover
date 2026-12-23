# ADR 0011: Restore only into a new database

Status: accepted. Supersedes [ADR 0004](0004-restore-authorization.md) for `finrecover restore`.

ADR 0004 required an authenticated, exclusively leased recovery host before any write. That is out
of reach for the people this tool is for, and without a restore command a verified backup still
had to be recovered by hand.

`restore SERVICE --into NAME` loads the backup into a database with a random name on the chosen
server, compares it with the fingerprint and then renames it. `CREATE DATABASE` and `RENAME` fail
if a name is taken, so the server prevents overwriting even when two runs race. A failed or
interrupted run drops only the random name. There is no overwrite option. Data that differs from
the backup record is kept under the random name and never gets the requested one.

## Consequences

- The backup's SQL runs on a real server. Use only trusted repositories, and an account with
  CREATEDB instead of a superuser. The command warns about a superuser but does not refuse it.
- The load shares disk, memory and I/O with other databases on that server.
- After SIGKILL or a lost connection a database named `finrecover_...` can remain. Drop it by hand.
- Ownership, grants, subscriptions and roles are not restored. Switching over stays manual.
- `restore` and `verify` for one service do not run at the same time.
