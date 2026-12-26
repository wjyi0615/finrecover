# Run a recovery drill

This drill runs FinRecover's own commands against a throwaway PostgreSQL cluster and Restic
repository. You need Docker and a checkout. You do not need a database, a repository,
credentials or a configuration file. The first build needs internet access.

```sh
git clone https://github.com/wjyi0615/finrecover.git
cd finrecover
./demo/run-recovery-drill.sh
cat recovery-report.json
```

The drill creates an inventory ledger: 10 opening units, a receipt of 5 and a shipment of 2,
so **13** units. Then it:

1. runs `finrecover backup shop`,
2. records a later receipt of 7 in the source only, so the source now holds 20 units,
3. runs `finrecover restore shop --into shop_restored`, and
4. checks that the new database holds the backup's 13 units and the source still holds 20.

A restore that copied the live source instead of the backup would show 20 and fail.

```text
Backup                         PASS
Restore into a new database    PASS
Compare with backup            PASS
Source unchanged               PASS
Restored stock: 13 units   |   Source after later receipt: 20 units
Recovery drill completed.
Report: recovery-report.json
```

## Read the report

Exit code 0 and a top-level `status` of `passed` mean that every check passed.
`python3 tests/integration/check_demo.py` checks the expected fields. Snapshot IDs, sizes,
timings and timestamps vary by run.

| Check | What passed |
| --- | --- |
| Backup | `pg_dump` and Restic stored an encrypted snapshot, with a fingerprint of both tables. |
| Restore into a new database | `restore` created `shop_restored`, which did not exist before, and loaded the backup into it. |
| Compare with backup | The restored tables match the backup's fingerprint, and the stock is 13. |
| Source unchanged | The source still holds the later receipt: 20 units. |

## What stays local

The launcher takes no arguments. With Docker, the drill runs in one container with no network,
no host mounts, no capabilities and a read-only root file system. The cluster listens only on
the container's loopback. Every database, password and repository is created for the run and
removed when it ends. The built image may stay cached. Each run replaces the previous report.

The drill uses an application account with `CREATEDB`, not a superuser, as the
[README](../README.md#bring-it-back) recommends for `restore`.

## Without Docker

If the Docker CLI is absent, the launcher runs the drill natively as the current non-root user.
Put these on PATH or link them into the ignored `.demo-bin/` directory:

- uv with Python 3.12 or 3.13
- PostgreSQL client and server tools: `initdb`, `pg_ctl`, `postgres`, `psql`, `createdb`,
  `pg_dump` and `pg_restore`. On macOS the launcher also looks in Homebrew's
  `opt/postgresql@15/bin`.
- Restic

If Docker is installed but stopped, start it. The launcher does not switch to native execution
after a Docker failure.

## If a run stops

Invalid arguments exit 2. A failed drill exits 1, and the report marks the first failed check
and leaves later checks `not_run`. An interrupted run can leave `incomplete`. A rejected
invocation can leave an older report untouched; never count that as a new pass. After a hard
kill, check that the container or native processes have stopped before removing a stale
`.recovery-report.lock`.
