# What a restore does not tell you

A restore that ends without an error can still have lost data. This page damages backups on
purpose and compares two checks:

- **Plain restore**: `psql -v ON_ERROR_STOP=1` or `pg_restore --exit-on-error`, looking only at
  the exit code.
- **FinRecover**: `finrecover verify --local`.

The database has three tables: `orders` (20,000 rows), `payments` (15,000) and `users` (2,000).

| Backup | Plain restore | FinRecover |
| --- | --- | --- |
| Plain SQL, cut between two tables | success, `payments` and `users` empty | `FAILED` |
| Plain SQL, cut inside a table | success, 9,999 of 20,000 `orders`, the rest empty | `FAILED` |
| `--inserts` SQL, cut between two tables | success, `payments` and `users` empty | `FAILED` |
| Tar, cut | does not finish (stopped after 30 s) | `FAILED` |
| Custom, cut | error | `FAILED` |
| Custom, 64 bytes flipped | error | `FAILED` |
| Plain SQL, gzipped, cut | error (with `pipefail`) | `FAILED` |
| Empty file | error | error, exit 1 |

## What FinRecover does not catch

These files are complete. They hold the wrong data.

| Backup | Plain restore | FinRecover |
| --- | --- | --- |
| Made with `--schema-only` | success, no rows | `UNSUPPORTED` |
| One row removed from the SQL file | success | `RESTORABLE` |
| One value changed in the SQL file | success | `RESTORABLE` |
| A table left out with `--exclude-table` | success | `RESTORABLE` |
| A table emptied before the backup | success | `RESTORABLE` |

With `--track`, FinRecover also compares a dump with the last accepted one. After one check of a
good dump, the table left out and the emptied table are both `SHRUNK`. The single removed row and
the changed value are still not noticed: the default limit is 20% of a table.

`finrecover backup` records row counts and contents when the backup is made, so `verify SERVICE`
notices a row or value that changed in the stored backup later. Nothing here notices data that was
already gone from the source at the first check.

An intact `--inserts` dump is also `UNSUPPORTED`: FinRecover cannot count its rows yet.

## Try it

```sh
createdb shop
psql -d shop -c "CREATE TABLE orders AS SELECT g AS id, md5(g::text) AS note FROM generate_series(1, 20000) g"
pg_dump shop > full.sql
head -n 10000 full.sql > cut.sql

createdb restored
psql -X -v ON_ERROR_STOP=1 -d restored -f cut.sql; echo "exit code: $?"
psql -d restored -c "SELECT count(*) FROM orders"
```

The cases run in CI against the official `postgres` images 14, 16 and 18:
[`tests/integration/test_broken_backups.py`](../tests/integration/test_broken_backups.py).
We chose these cases ourselves, and versions of FinRecover up to 0.1.1 missed several of them.
