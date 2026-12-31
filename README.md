# FinRecover

[![PyPI](https://img.shields.io/pypi/v/finrecover)](https://pypi.org/project/finrecover/)
[![CI](https://github.com/wjyi0615/finrecover/actions/workflows/ci.yml/badge.svg)](https://github.com/wjyi0615/finrecover/actions/workflows/ci.yml)
[![License](https://img.shields.io/pypi/l/finrecover)](https://github.com/wjyi0615/finrecover/blob/main/LICENSE)

**Check the PostgreSQL backups you already have.**

A restore can finish without an error and still lose half of your data.

FinRecover takes a `pg_dump` file, on disk or in a Restic repository, restores it into a throwaway
container, checks that nothing was cut off and throws the container away. Your backup job stays as
it is. FinRecover is one command with no server to run, so it fits next to your backup job in
cron or CI.

[한국어](https://github.com/wjyi0615/finrecover/blob/main/README.ko.md) · [Changelog](https://github.com/wjyi0615/finrecover/blob/main/CHANGELOG.md) · [Roadmap](https://github.com/wjyi0615/finrecover/blob/main/ROADMAP.md)

| Damaged backup | `psql` / `pg_restore` | FinRecover |
| --- | --- | --- |
| Plain SQL cut inside a table | success, 9,999 of 20,000 rows | `FAILED` |
| Plain SQL cut between tables | success, two tables empty | `FAILED` |
| Tar archive cut | does not finish | `FAILED` |
| Custom archive cut | error | `FAILED` |
| One row removed from the file | success | not noticed |

[All 13 cases, what FinRecover misses and how to try it](https://github.com/wjyi0615/finrecover/blob/main/docs/broken-backups.md)

Looking for a tool that also makes and schedules your backups? [Databasus](https://github.com/databasus/databasus)
does that. FinRecover checks the ones you have.

## Quick start

```sh
pipx install finrecover        # or: uv tool install finrecover

finrecover verify --local ./shop.dump
```

```text
./shop.dump  2026-12-26T19:44:22+09:00

Read local file          PASS   custom dump
Restore in container     PASS   PostgreSQL 16, 0.1s
Compare with dump        PASS   4 tables, 3,717 rows

RESTORABLE
Every table holds as many rows as the dump. FinRecover did not see the source database,
so changes made before the dump cannot be detected.
```

You need Docker, and `pg_restore` for custom and tar archives. The dump file is only read. Run it
after the backup has finished: a file that changes while it is read is reported, not judged.

### Dumps in Restic

```sh
# The same variables restic itself reads
export RESTIC_REPOSITORY=s3:s3.amazonaws.com/my-backups
export RESTIC_PASSWORD_FILE=~/.restic-password

finrecover verify --file /shop.dump
```

`--file` is the path inside the snapshot, as `restic ls` shows it. A backup made with
`pg_dump -Fc shop | restic backup --stdin --stdin-filename shop.dump` is at `/shop.dump`.
A file in a backed-up directory keeps its full path, such as `/var/backups/shop.sql.gz`.

- FinRecover uses the newest snapshot that contains the file. Narrow it down with `--host`,
  `--tag` or `--snapshot`.
- Custom (`-Fc`) and tar (`-Ft`) archives and plain SQL dumps all work, gzipped or not.
  Directory-format dumps and `pg_dumpall` output do not. Dumps made with `--inserts` are
  reported as `UNSUPPORTED`, because FinRecover counts the rows in `COPY` data.
- Restic runs only read-only commands, with `--no-lock`. Read-only and append-only credentials
  work, and so does any backend Restic supports.
- No configuration file and no database credentials are needed. FinRecover never connects
  to your database.

No database at hand? In a checkout, `./demo/run-recovery-drill.sh` runs backup, a later change
and a restore into a new database with only Docker. See the [drill](https://github.com/wjyi0615/finrecover/blob/main/demo/README.md).

## Run it every day

FinRecover exits with 0 when the backup restores, 1 when it is broken or the check could not run
(for example, the file is missing or Docker is off), 2 for invalid input and 3 when it could not
be judged, for example when the official image lacks an extension. With `--track` it exits with 4
when the backup restores but lost data since the last one. Alert on anything but 0.

**cron**, after the nightly backup:

```cron
30 4 * * *  . /etc/finrecover.env && finrecover verify --file /shop.dump --json >> /var/log/finrecover.log 2>&1 || /usr/local/bin/alert "shop backup failed its restore check"
```

For a dump file on disk, use `--local /var/backups/shop.dump` instead of `--file`. It needs no
Restic variables.

**GitHub Actions**, on a schedule. The runner already has Docker. This is an example to adapt,
not a tested workflow:

```yaml
name: Restore check
on:
  schedule:
    - cron: '30 19 * * *'   # 04:30 in Seoul
jobs:
  verify:
    runs-on: ubuntu-24.04
    steps:
      - run: sudo apt-get update && sudo apt-get install -y restic postgresql-client
      - run: pipx install finrecover
      - run: finrecover verify --file /shop.dump
        env:
          RESTIC_REPOSITORY: ${{ secrets.RESTIC_REPOSITORY }}
          RESTIC_PASSWORD: ${{ secrets.RESTIC_PASSWORD }}
          AWS_ACCESS_KEY_ID: ${{ secrets.AWS_ACCESS_KEY_ID }}
          AWS_SECRET_ACCESS_KEY: ${{ secrets.AWS_SECRET_ACCESS_KEY }}
```

`pg_restore` must be at least as new as the `pg_dump` that made the archive. Ubuntu 24.04's
`postgresql-client` is version 16, so for dumps from PostgreSQL 17 or later, install the newer
client from the [PostgreSQL apt repository](https://www.postgresql.org/download/linux/ubuntu/).

## Notice when a backup lost data

A dump that skipped a table, or was made after someone emptied one, still restores. Add
`--track` with a name of your choice, and FinRecover compares each dump with the last one it
accepted under that name:

```sh
finrecover verify --local ./shop-2026-12-31.dump --track shop
```

```text
./shop-2026-12-31.dump  2026-12-31T04:30:02+09:00

Read local file          PASS   custom dump
Restore in container     PASS   PostgreSQL 16, 0.4s
Compare with dump        PASS   2 tables, 2,300 rows
Compare with last dump   FAIL   2026-12-30T04:30:02+09:00
  - table public.orders: 20,000 -> 300 rows (-98.5%)
  - table public.payments: no data in the dump, had 15,000 rows

SHRUNK
The dump restores completely, but holds less data than the last accepted one. If that is intended, run once with --accept.
```

- The first run has nothing to compare with. It says so and saves the row counts.
- A table may lose up to 20% of its rows. Change that with `--max-drop PERCENT`.
- `--ignore-table 'public.sessions'` skips a table that shrinks normally. Patterns such as
  `'public.events_*'` work, and the option can be repeated.
- The alert repeats on every run until the data is back or you run once with `--accept`.
- Table names and row counts are kept in `~/.local/state/finrecover`, or in `--state-dir`. A CI
  runner that starts empty must save and restore that directory, or every run is a first run.

It does not notice data that was missing at the first run, changed values, or a slow loss that
stays under the limit each time.

## What `RESTORABLE` proves, and what it does not

`RESTORABLE` means PostgreSQL restored the whole dump without an error, and each table holds as
many rows as the dump's `COPY` data. A truncated dump fails. Row contents are not compared one by
one. A dump without any table data is `UNSUPPORTED`.

It cannot tell whether the dump matched your database when it was taken. A dump from the wrong
database, or one that silently skipped a schema, still restores. `--track` notices when a later
dump holds less than an earlier one. For a stricter check, let
FinRecover take the backup. It then records each table's row count and contents from the same
database snapshot as the dump, and `verify` compares the restored data with that record:

```sh
finrecover init                          # writes finrecover.yaml; name the service shop
export DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/shop?sslmode=require'
finrecover backup shop
finrecover verify shop
```

```text
shop  d9c5feb990d7  2026-12-23T12:46:11+00:00

Backup integrity         PASS
Restore in container     PASS   PostgreSQL 16, 4.0s
Compare with backup      PASS   4 tables, 1,020,105 rows

VERIFIED
```

Neither check covers extensions missing from the official `postgres` image, roles and grants,
or the contents of large objects. See [the full limits](https://github.com/wjyi0615/finrecover/blob/main/docs/backup.md#verify-a-backup).

## Bring it back

```sh
finrecover restore shop --into shop_restored
```

This creates a **new** database on the source's server, or on another server with
`--server ENV_NAME`, and compares it with the backup. It stops if the name already exists and
has no overwrite option. The new name appears only once the data is complete and matches. You
switch the application over yourself, after setting ownership and grants. The backup's SQL runs
on that server, so use only repositories you trust, and an account with `CREATEDB` rather than a
superuser.

## How it differs from other tools

Several tools now restore backups to test them, for example
[Databasus](https://github.com/databasus/databasus) and
[BackupDrill](https://github.com/backupdrill/cli). They verify the backups that they make
themselves. FinRecover verifies dumps that another tool or a plain script made, on disk or in
Restic, so you can add a restore check without replacing your backup setup. It is a single CLI with no
service, web UI or agent.

[restore-drill](https://hub.docker.com/r/mrvi0/restore-drill) and
[restoredrill](https://github.com/ahmadpiran/restoredrill) also test existing dumps, from disk or
S3, and can check how fresh the data is or run your own SQL. FinRecover does neither. It reads
Restic repositories and compares each table's rows with the dump itself and, with `--track`, with
the last accepted dump.

## Requirements

| Command | Needs |
| --- | --- |
| `verify --local` | Docker, `pg_restore` (for custom and tar archives) |
| `verify --file` | Docker, Restic, `pg_restore` (for custom and tar archives) |
| `backup`, `verify`, `restore` | Docker (`verify` only), Restic, PostgreSQL client tools |
| `compare` | `psql` for a PostgreSQL side |

Python 3.12 or later, on Linux or macOS. `verify` uses the official `postgres` image that
matches the dump's major version and downloads it if needed. `finrecover doctor` checks what is
installed and whether the Docker engine answers.

On macOS with Homebrew, `pg_restore` comes with `libpq`, which Homebrew does not put on PATH:

```sh
brew install restic libpq
export PATH="$(brew --prefix libpq)/bin:$PATH"   # add this line to ~/.zshrc
```

Any Docker engine with a local socket works, such as Docker Desktop or OrbStack. `verify --local`
and `verify --file` have been run on a Mac with OrbStack; CI covers Linux.

## Also: compare two databases

After an upgrade or a migration, check that the new database holds the same rows. PostgreSQL,
MySQL and MariaDB work in any combination. The command is read-only.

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

Row counts match here, so counting alone would have missed all three differences.

- Stop writes, or let replication catch up, before comparing. Every table is read in full.
- Between different engines, floats, JSON and arrays have no exact common form. They are listed
  as `not compared` and the result is `INCOMPLETE`, never `SAME`.
- A date and time without a zone that became `timestamptz` needs `--timezone`: the zone the
  migration tool ran in.
- Rows are named by primary key, so key values appear in the output.
- MySQL tables must use InnoDB for a consistent read. Sequences, auto-increment counters and
  large objects are not compared.

## Design decisions

- [Verify in a disposable container](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0010-disposable-verify.md): the tool creates its own target, so it cannot write to yours.
- [Verify backups another tool made](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0012-verify-existing-backups.md): read-only Restic access, and a separate `RESTORABLE` outcome because the source was never seen.
- [Compare with the last accepted dump](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0014-track-row-counts.md): a loss keeps alerting until someone accepts it.
- [Restore only into a new database](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0011-restore-into-new-database.md): the server itself refuses a name that is taken.
- [Stage the dump before upload](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0003-backup-boundary.md): costs disk space and a hash pass, but proves `pg_dump` succeeded first.
- [One conditional update per job record](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/0005-local-job-history.md): two finishers cannot both claim a job.

All decisions are in [docs/decisions](https://github.com/wjyi0615/finrecover/blob/main/docs/decisions/).

## Contributing and security

FinRecover is experimental. Do not make it your only backup of production data.

Read [CONTRIBUTING.md](https://github.com/wjyi0615/finrecover/blob/main/CONTRIBUTING.md) and
[SECURITY.md](https://github.com/wjyi0615/finrecover/blob/main/SECURITY.md). Security boundaries and
known risks are in [docs/security.md](https://github.com/wjyi0615/finrecover/blob/main/docs/security.md).
Licensed under [Apache-2.0](https://github.com/wjyi0615/finrecover/blob/main/LICENSE).
