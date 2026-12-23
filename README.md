# FinRecover

**Is the restored or migrated data really the same as the original?**

FinRecover is a command-line tool that answers this. It backs up PostgreSQL, proves that the backup
restores, brings it back when you need it, and compares databases after a move or an upgrade.

| Question | Command |
| --- | --- |
| Will this backup restore? | `finrecover verify shop` |
| Bring it back | `finrecover restore shop --into shop_restored` |
| Does the new database hold the same rows? | `finrecover compare OLD_DB NEW_DB` |

[한국어](https://github.com/wjyi0615/finrecover/blob/main/README.ko.md) · [Roadmap](https://github.com/wjyi0615/finrecover/blob/main/ROADMAP.md) · [Architecture](https://github.com/wjyi0615/finrecover/blob/main/docs/architecture.md)

## Is my backup any good?

```sh
finrecover backup shop
finrecover verify shop
```

```text
shop  d9c5feb990d7  2026-12-23T12:46:11.011169+00:00

Backup integrity         PASS
Restore in container     PASS   PostgreSQL 16, 4.0s
Compare with backup      PASS   4 tables, 1,020,105 rows

VERIFIED
```

`verify` restores the backup into a throwaway PostgreSQL container with no network,
compares every table with what was recorded at backup time, and removes the container.
It never connects to your database and has no option to choose a restore target.

## Bring it back

```sh
finrecover restore shop --into shop_restored
```

This creates a **new** database on the source's server, or on another one with `--server ENV_NAME`,
and compares it with the backup. It stops if the name exists and has no overwrite option.
The new name appears only once the data is complete and matches. You switch the application over
yourself, after setting ownership and grants. The backup's SQL runs on that server, so use only
repositories you trust and an account with `CREATEDB`, not a superuser.

## Compare two databases

After an upgrade or a migration, check that the new database holds the same rows. PostgreSQL,
MySQL and MariaDB work in any combination.

```sh
export OLD_DB='mysql://USER:PASSWORD@HOST:3306/shop'
export NEW_DB='postgresql://USER:PASSWORD@HOST:5432/shop'
finrecover compare OLD_DB NEW_DB --timezone Asia/Seoul
```

```text
DIFFERENT  customers  20,000 rows
           only in OLD_DB: id=500
           only in NEW_DB: id=99999
DIFFERENT  orders  500,000 rows
           contents differ: id=77777 (amount)

DIFFERENT (2 of 2 tables)
```

Row counts match here, so counting alone would have missed all three. The command is read-only
and needs only `psql` for a PostgreSQL side.

- Stop writes, or let replication catch up, before comparing. Every table is read in full.
- Between different engines, floats, JSON and arrays have no exact common form. They are listed as
  `not compared` and the result is `INCOMPLETE`, never `SAME`.
- A date and time without a zone that became `timestamptz` needs `--timezone`: the zone the
  migration tool ran in.
- Rows are named by primary key, so key values appear in the output. Tables without one
  are compared, but their rows cannot be named.
- MySQL tables must use InnoDB for a consistent read. Sequences, auto-increment counters and
  large objects are not compared.

Exit 0 means same, 1 different, 2 invalid input, 3 incomplete or could not compare.

## Set up

You need Python 3.12+, [uv](https://docs.astral.sh/uv/getting-started/installation/), Docker,
[Restic](https://restic.net) and the PostgreSQL client tools. `compare` needs only `psql`, and only for a PostgreSQL side.

```sh
uv tool install finrecover  # or: pip install finrecover
finrecover init             # writes finrecover.yaml; change the service name to shop
export DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require'
export RESTIC_REPOSITORY=/path/to/repository RESTIC_PASSWORD=...
restic init                 # once, for a new repository
finrecover doctor
```

No database at hand? In a checkout, `./demo/run-recovery-drill.sh` needs only Docker. See the
[synthetic drill](https://github.com/wjyi0615/finrecover/blob/main/demo/README.md).

## What works today

| Capability | Status |
| --- | --- |
| `backup`, `snapshots`: PostgreSQL dumps in encrypted Restic snapshots | Supported |
| `compare`: PostgreSQL, MySQL and MariaDB, in any combination | Supported |
| `verify`: restore into a disposable container and compare | Supported |
| `restore`: into a new database on a server, never over an existing one | Supported |
| `status`, `history`: job records in local SQLite | Supported |

This is experimental software. Do not make it your only backup of production data.
`verify` does not cover extensions outside the official image, roles and grants, or
large object contents. See [the full limits](https://github.com/wjyi0615/finrecover/blob/main/docs/backup.md#verify-a-backup).

## How it works

```mermaid
flowchart LR
  S[(Your PostgreSQL)] -->|one snapshot| D[pg_dump + fingerprint]
  D -->|encrypted| R[(Restic repository)]
  R -->|SHA-256 checked| C[(Throwaway container<br/>no network)]
  C -->|same queries| V{Fingerprints match?}
```

## Design decisions

- [Small synchronous CLI first](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0001-minimal-cli.md): a server and queue are not needed to establish correctness.
- [Stage the dump before upload](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0003-backup-boundary.md): costs disk space and a hash pass, but proves `pg_dump` succeeded before uploading.
- [Restore only into a new database](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0011-restore-into-new-database.md): the server itself refuses a name that is taken.
- [One conditional update per job record](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0005-local-job-history.md): two finishers cannot both claim a job.
- [A fresh cluster per trial](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0007-closed-allocation.md): never adopt an existing or ambiguous server as a restore target.
- [Verify in a disposable container](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0010-disposable-verify.md): the tool creates its own target, so it cannot write to yours.

All decisions are in [docs/decisions](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/).

## Contributing and security

Read [CONTRIBUTING.md](https://github.com/wjyi0615/finrecover/blob/main/CONTRIBUTING.md), [AGENTS.md](https://github.com/wjyi0615/finrecover/blob/main/AGENTS.md),
[SECURITY.md](https://github.com/wjyi0615/finrecover/blob/main/SECURITY.md) and [the conduct policy](https://github.com/wjyi0615/finrecover/blob/main/CODE_OF_CONDUCT.md).
Keep production configuration, credentials, dumps and operation logs out of Git.
Security boundaries and known risks are in [docs/security.md](https://github.com/wjyi0615/finrecover/blob/main/docs/security.md).

Licensed under [Apache-2.0](https://github.com/wjyi0615/finrecover/blob/main/LICENSE). Dependency and external-tool licenses are
listed in [docs/dependencies.md](https://github.com/wjyi0615/finrecover/blob/main/docs/dependencies.md).
