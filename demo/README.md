# Run a PostgreSQL recovery drill

Use a trusted checkout on a development machine. Start Docker Desktop on macOS
or Docker Engine on Linux. The first build needs internet access. You do not
need a running database, a Restic repository, credentials or a YAML file.

```sh
git clone https://github.com/wjyi0615/finrecover.git
cd finrecover
./demo/run-recovery-drill.sh
cat recovery-report.json
```

The drill creates an inventory ledger with 10 opening units, a receipt of 5
and a shipment of 2. It backs up **13** units, then adds 7 only to the source.
An accidental copy of the latest source would therefore fail verification.

Expected successful output after setup

```text
PostgreSQL backup         PASS
Encrypted snapshot        PASS
Isolated restore          PASS
Schema verification       PASS
Data hash verification    PASS
Source preservation       PASS
Restored stock: 13 units   |   Source after later receipt: 20 units
Recovery drill completed.
Evidence: recovery-report.json
```

## Read the evidence

Check exit code 0 and top-level `status` equal to `passed`. Open the report in
the repository root or run `python3 tests/integration/check_demo.py` to check
the expected fields. IDs, archive bytes, timestamps and timings vary by run.

| Check | What passed |
| --- | --- |
| PostgreSQL backup | A real custom dump completed with a signed receipt. The report includes its size and SHA-256. |
| Encrypted snapshot | Restic listed the exact snapshot in a new password-protected repository, checked repository data and returned the archive for signature and integrity checks. |
| Isolated restore | A restricted role loaded that archive in one transaction into a fresh, distinct cluster with a private socket and no TCP listener. |
| Schema verification | A separate read-only session matched the restored catalog against the signed two-table profile. |
| Data hash verification | Ordered rows matched signed counts and SHA-256 values. Compare `sha256` with `signed_sha256` for each table. The drill also checked the balance and the three SQLite job outcomes. |
| Source preservation | Source identity, ledger structure and rows matched the state after the later receipt. All 20 units remained. |

`database_restore_ns` measures the restore process. `restore_total_ns` also
covers target setup through opening the sealed reader. Verification has its
own timer. None measures service RTO.

## What stays local

The launcher takes no arguments. It creates disposable databases, keys,
history and storage, then removes them on normal exit. Docker runs as a
non-root user with no external network, host mounts or published ports.
The built image may stay cached. The private report contains synthetic
metadata and hashes. Save a copy before rerunning because each new drill
replaces the previous demo report.

One trusted account controls this exercise. Its temporary signing policy and
editable report cannot prove independent producer trust, host fencing or
protection against cloned credentials. `production_authorized` is always false.
To check your own backups instead, use `finrecover verify SERVICE`
([ADR 0010](../docs/decisions/0010-docker-recovery-target.md)).

## Native macOS option

When the Docker CLI is absent the same command uses a local non-root account,
loopback for the synthetic source and private Unix sockets. Use a simple lowercase
account name. Provide the following tools on PATH or as trusted local links in
the ignored `.demo-bin/` directory.

- uv with Python 3.12 or 3.13. It syncs the checkout environment from the lock.
- PostgreSQL 15.20 or newer **within 15**, including `initdb`, `postgres`,
  `psql`, `pg_dump` and `pg_restore`. The launcher checks Homebrew's
  `opt/postgresql@15/bin` when available.
- Restic and OpenSSH `ssh-keygen` with Ed25519 signing support.

If Docker is installed but stopped, start it. The launcher does not silently
switch to native execution after a Docker failure.

## If a run stops

Invalid arguments exit 2. Setup or drill failure exits nonzero. A failed
report identifies the first unsuccessful stage and marks later checks
`not_run`. A setup failure or interruption may leave `incomplete`. A rejected
invocation can leave an older report untouched. Never count that as a new pass.

After a hard kill, check that the old container or native processes have
stopped before removing a stale `.recovery-report.lock` or private scratch
directory belonging to that run. Never reuse its databases. Start a fresh
drill only after resolving the failure.
