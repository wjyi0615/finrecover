# FinRecover

**Your PostgreSQL backups are in Restic. Would they actually restore?**

FinRecover restores a PostgreSQL backup from a Restic repository into a throwaway container,
checks every table, and throws the container away. It works on the backups you already make,
with one command and no server, so it fits in cron or CI next to your existing backup job.

| Question | Command |
| --- | --- |
| Does the dump my cron job stores restore? | `finrecover verify --file /shop.dump` |
| Does it hold what the database held? | `finrecover backup shop` then `finrecover verify shop` |
| Bring it back after an incident | `finrecover restore shop --into shop_restored` |

[한국어](https://github.com/wjyi0615/finrecover/blob/main/README.ko.md) · [Roadmap](https://github.com/wjyi0615/finrecover/blob/main/ROADMAP.md) · [Architecture](https://github.com/wjyi0615/finrecover/blob/main/docs/architecture.md)

## Check the backups you already have

If a script already runs `pg_dump -Fc shop | restic backup --stdin --stdin-filename shop.dump`,
or backs up a `shop.sql.gz` file, point FinRecover at that file. It uses the same
`RESTIC_REPOSITORY` and `RESTIC_PASSWORD_FILE` variables as `restic`, and needs no
configuration file and no database credentials.

```sh
export RESTIC_REPOSITORY=s3:s3.amazonaws.com/my-backups RESTIC_PASSWORD_FILE=~/.restic-pw
finrecover verify --file /shop.dump
```

```text
/shop.dump  74acbed7570a  2026-12-26T19:44:22+09:00

Read from Restic         PASS   custom dump
Restore in container     PASS   PostgreSQL 16, 0.1s
Compare with dump        PASS   4 tables, 3,717 rows

RESTORABLE
Every table holds the rows in the dump. FinRecover did not see the source database,
so changes made before the dump cannot be detected.
```

- It picks the newest snapshot that contains the file. Narrow it with `--host`, `--tag` or
  `--snapshot`.
- Custom (`-Fc`) and tar (`-Ft`) archives and plain SQL dumps work, gzipped or not.
  Directory-format dumps and `pg_dumpall` output do not.
- Restic runs only read-only commands with `--no-lock`, so read-only and append-only
  repository credentials work. Any Restic backend works.
- A truncated or damaged dump fails with exit code 1. Exit 3 means it could not be judged,
  for example when the official image lacks an extension.

## Prove it holds what the database held

A dump can restore perfectly and still be missing rows, if it was taken from the wrong
database or cut short in a way that still parses. When FinRecover takes the backup, it also
records each table's row count and contents from the same database snapshot, and `verify`
compares the restored data with that record.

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

`verify` never connects to your database and has no option to choose a restore target.

## How this differs from other tools

Several tools now restore backups to test them, for example
[Databasus](https://github.com/databasus/databasus) and
[BackupDrill](https://github.com/backupdrill/cli). They verify the backups that they
themselves create. FinRecover also verifies dumps that another tool or a plain script
stored in Restic, so you can add a restore check without replacing your backup setup.
It is a single CLI with no service, web UI or agent to run.

## Bring it back

```sh
finrecover restore shop --into shop_restored
```

This creates a **new** database on the source's server, or on another one with `--server ENV_NAME`,
and compares it with the backup. It stops if the name exists and has no overwrite option.
The new name appears only once the data is complete and matches. You switch the application over
yourself, after setting ownership and grants. The backup's SQL runs on that server, so use only
repositories you trust and an account with `CREATEDB`, not a superuser.

## Also: compare two databases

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
| `verify --file`: dumps made by other tools, from any Restic repository | Supported |
| `verify`: restore into a disposable container and compare with the backup-time record | Supported |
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
- [Verify backups another tool made](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0012-verify-existing-backups.md): read-only Restic access, and a separate `RESTORABLE` outcome because the source was never seen.
- [Verify in a disposable container](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0010-disposable-verify.md): the tool creates its own target, so it cannot write to yours.

All decisions are in [docs/decisions](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/).

## Contributing and security

Read [CONTRIBUTING.md](https://github.com/wjyi0615/finrecover/blob/main/CONTRIBUTING.md), [AGENTS.md](https://github.com/wjyi0615/finrecover/blob/main/AGENTS.md),
[SECURITY.md](https://github.com/wjyi0615/finrecover/blob/main/SECURITY.md) and [the conduct policy](https://github.com/wjyi0615/finrecover/blob/main/CODE_OF_CONDUCT.md).
Keep production configuration, credentials, dumps and operation logs out of Git.
Security boundaries and known risks are in [docs/security.md](https://github.com/wjyi0615/finrecover/blob/main/docs/security.md).

Licensed under [Apache-2.0](https://github.com/wjyi0615/finrecover/blob/main/LICENSE). Dependency and external-tool licenses are
listed in [docs/dependencies.md](https://github.com/wjyi0615/finrecover/blob/main/docs/dependencies.md).
