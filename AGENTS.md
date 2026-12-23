# FinRecover engineering rules

FinRecover checks that restored or migrated data is the same as the original. It backs up
PostgreSQL, proves that a backup restores, brings it back when needed and compares databases.
ROADMAP.md holds the current target.

## Never

These protect data that cannot be recovered. No flag or option may bypass them.

- Never overwrite, clean or drop a database that this run did not create. `verify` uses its own
  container and `restore` creates a new database (ADR 0010, ADR 0011).
- Never put credentials in YAML, code, command arguments, logs, exceptions, fixtures or commits.
  Do not print raw subprocess stderr, which may contain them.
- Never report success that was not confirmed. Say so when something could not be compared.
- Never use `shell=True` or production data in tests.
- Never merge, release, publish, force-push or delete a repository without the maintainer's approval.

## Working

- Read the existing code first and preserve the maintainer's changes.
- Work on a branch and use Conventional Commits. An Issue is optional.
- A PR says what changed and why, how it was tested, and any known limitation.
- Before a push, run the checks below. CI runs Gitleaks, the dependency audit and the real databases.
- If a secret was exposed, stop and tell the maintainer. Deleting it is not enough. Rotate it.
- Write code, comments, commits and technical documents in English. Keep README.ko.md in step with
  README.md. Talk to the maintainer in Korean.

## Code

- Choose the smallest structure that solves today's problem. Prefer plain functions and the
  standard library. Justify a new dependency.
- Use proven tools. Do not reimplement Restic or PostgreSQL.
- Validate input at the boundary. Use argument lists, timeouts and checked exit codes for tools,
  and clean up after failure and cancellation.
- Keep plaintext dumps in private directories and remove them.
- Test changes to backup, restore and comparison against real servers. Mocks cannot prove them.
  Fix a failing test instead of weakening it.
- Record a decision in docs/decisions when it changes a safety boundary or would surprise a reader.

## Checks

```sh
uv sync --locked --group dev
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```
