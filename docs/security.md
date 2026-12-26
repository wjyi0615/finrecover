# Security boundaries

Private staged backups, bounded process diagnostics, per-service locking and
local SQLite history are implemented. See [backup boundaries](backup.md).
Restores go only into targets the run creates: a disposable container for `verify` and a new
database for `restore` ([ADR 0010](decisions/0010-disposable-verify.md), [ADR 0011](decisions/0011-restore-into-new-database.md)).

| Threat | Required control | Test before operational release |
| --- | --- | --- |
| Credentials exposed in Git/output/argv | Environment references, private credential files, safe error codes, Gitleaks | Canary secret tests and inspection of process arguments |
| Malicious YAML/config | Safe loading, strict Pydantic schema, duplicates/unknown keys rejected | Malformed types/tags/keys, secret-valued errors |
| Shell or argument injection | Fixed executables, argument arrays, constrained identifiers | Metacharacters, leading option names, paths |
| Source or live DB overwritten | Positive identity/isolation checks, empty dedicated target, restricted role | Alias/proxy/same-cluster and non-empty cases |
| Target changes after validation | Isolation policy and protection against concurrent writers/routing changes | Race tests with real DBs |
| Dump theft or unsafe cleanup | Private owned directories, 0600 files, symlink checks, bounded cleanup | Permission, path escape and interruption tests |
| False successful backup | Checked pg_dump before upload; validate snapshot result; history transaction | Failed/partial dump, upload and SQLite failures |
| Concurrent jobs or controller crashes | Per-service local lock and explicit interrupted state | Competing processes, termination and stale-job reconciliation |
| Dependency/CI compromise | Locked packages, pinned actions/download hashes, least privilege | Audit every resolved runtime dependency, scan Git history and working tree |

The initial controller is trusted and local. Host administrators can access its
environment and data; environment variables do not protect secrets from the host.
Restic encryption does not protect temporary plaintext dumps. No privileged CI
runner or production secret is made available to external PR code.

## Local state and upgrades

Keep controller state outside the checkout and on a private local filesystem.
The database contains service names, job identifiers, times, digests and snapshot
identifiers. Treat these as operational metadata. A trusted account can alter
records, so export evidence separately if tamper detection is required.
Backup admission requires writable state. Before upgrading, stop new requests,
let existing workers finish and inspect unfinished records. An older running
row can block new backups when its lock lacks matching evidence. Follow the
[interruption procedure](backup.md#after-a-controller-crash).

## Public repository policy

Never commit `.env`, private keys, tokens, production configuration, real dumps,
Restic data, SQLite histories, logs, temporary test artifacts or personal data.
`.gitignore` reduces accidental staging but is not a security boundary. Before
each push inspect tracked files and the exact diff, run Gitleaks with redaction,
and review generated artifacts. An explicit `git add -f` can bypass ignore rules.

For an exposed credential: stop pushing, notify the maintainer privately, revoke
and replace the credential, assess exposure, and plan any history cleanup with
explicit approval. Removing a file alone does not revoke a leaked credential.

Retention deletion, arbitrary remote commands, restoration to populated
DBs, automatic remediation and execution of AI-generated shell are not provided.
