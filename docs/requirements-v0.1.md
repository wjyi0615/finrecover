# v0.1.0 acceptance contract

Status: Phase 2 implements PostgreSQL backup and Restic snapshots in addition to
configuration/init/doctor. Phase 4.4 reconciles interrupted SQLite backup jobs on the next
backup request. History and status remain read-only. Product restore and verification remain pending. Every feature needs an Issue,
observable acceptance criteria and positive/negative tests before merge.

| Area | Required behavior | Evidence |
| --- | --- | --- |
| Installation | Python 3.12+, console entry point, useful help and stable exits | Built wheel installed into a clean environment; exercised outside checkout |
| Configuration | Safe YAML, version 1, PostgreSQL/Restic only, strict keys, valid unique names, env references only | Reject malformed YAML, duplicates, extras, missing/empty env vars and plaintext secrets without echoing values |
| CLI | `init`, `doctor`, `validate`, `backup SERVICE`, `snapshots SERVICE`, `restore SERVICE --snapshot ID --target TARGET`, `verify SERVICE`, `status`, `history SERVICE` | Help, success/failure exit codes and JSON behavior tested per implemented command |
| Registration | Configuration registers an existing DB without application changes | Synthetic app DB connects using env-only configuration |
| Backup | Successful `pg_dump` custom archive before Restic upload; timeouts and private temporary data | Real dump/upload plus dump failure proving no upload follows |
| Snapshots | Identify service and application provenance; reject unrelated snapshot restore | Real Restic snapshot listing and cross-service negative cases |
| Restore | Proven isolated, empty test DB; fail closed for source/non-empty/unknown identity | Two actual PostgreSQL instances; aliases, identical source and unsafe targets rejected |
| Verify | Reconnect, check expected schema and approved read-only query results | Exact synthetic row/schema comparison after real restore; corrupt/missing data fails |
| History | SQLite records UTC start/finish, safe status, snapshot linkage and failures | Successful, failed, timed out, cancelled and interrupted jobs tested |
| Concurrency | Same-service operations cannot overlap on a single controller | Two processes; second fails safely; crash releases lock without inventing success |
| Security | No secrets in args/output/history; private temp files; cleanup; no shell interpolation | Canary credentials, path/symlink cases, file permissions and subprocess inspection |
| Portability | Linux AMD64/ARM64; identify untested combinations | CI matrix plus native integration evidence; no inference from macOS tests |

Planned exits: 0 success, 1 execution failure, 2 usage/configuration error. Each
command's implementation must define error/JSON schemas before freezing a public
automation contract. `--target` will select the configured recovery environment
reference, never accept a password-bearing URL on the command line.

Timing fields distinguish start/end and an optional consistency point. If no exact
snapshot time is obtained, store it as unknown with a stated reason; never equate
`pg_dump` start with exact data freshness. DB restore duration is not service RTO.

## Phase 0 completion gate

- Main contains the approved baseline policies and Apache-2.0 license.
- Public repository, milestone, Issue and one focused bootstrap PR exist.
- Bootstrap includes installable help/version CLI, locked dependencies, tests,
  Ruff, package build, Gitleaks and dependency audit CI.
- Local checks run with actual outcomes recorded; failures are resolved.
- PR CI is observed; untested environments are identified.
- No backup/restore implementation, dummy command, web framework or scheduler.
- Merge awaits explicit user approval. No release or PyPI publication.

## Integration sequence (later)

Use disposable PostgreSQL source/recovery containers and a temporary encrypted
Restic repository. Seed synthetic rows and schema; dump, upload, list and restore;
compare the saved expected rows/schema and check history. Exercise unreachable DB,
bad authentication, unavailable repository, failed dump/upload, corrupt archive,
wrong snapshot/service, identical source, non-empty target and concurrent jobs.
Scan output for synthetic credential canaries. A mock-only run never satisfies
the recovery acceptance criteria.
