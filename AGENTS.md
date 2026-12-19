# FinRecover engineering rules

FinRecover is an experimental, self-hosted CLI that answers one question for a
PostgreSQL database: **can this backup actually be restored, and how fast?**
It backs up, rehearses restores in isolation, and recovers after an incident.
Recovery targets follow ADR 0010 (disposable Docker container) and ADR 0011
(new database on a server). The ROADMAP ends at 0.1.0 Alpha.

## Engineering and language policy

- Prioritize the installed backup → verify → recover → history workflow. Measure
  completion by observable outcomes. Narrow support before adding complexity.
  Never weaken isolation, authorization or verification.
- Reuse tested components. Justify new dependencies with a current requirement.
  Keep experiments visibly separate from supported commands.
- Use English for code, identifiers, comments, technical documentation, branches,
  commits, GitHub issues, PRs, reviews and release notes. Preserve and maintain
  existing Korean documentation, including README.ko.md.
- Communicate with the maintainer in Korean for plans, progress, explanations,
  risks, decisions, approval requests and completion reports.

## Work sequence

- Read existing code and documents before changing them. Preserve user changes.
- Work on a feature branch from current main (`feat/…`, `fix/…`, `docs/…`).
  Never develop or push directly on main.
- When the maintainer asks for a change, implement it to a working, tested state
  in one go. Ask first only when a choice is costly to undo or genuinely ambiguous.
- Open an Issue for larger features or open questions. Small fixes do not need one.
- Use Conventional Commits. Follow-up fixes go on the same PR branch.
- Before each push: inspect the diff, run the required checks below, and stop for
  exposed secrets. Deleting an exposed secret is not enough: tell the maintainer,
  rotate it, and plan history cleanup with explicit authorization.
- Feature pushes and PRs are allowed. Merging, force-pushing, rewriting history,
  deleting a repository, releasing or publishing a package need separate approval.
- A PR describes: Summary, Testing (what was actually run), Risks and limitations.
  Add Breaking changes and Related issue when they apply.

## Simplicity and maintainability

- Use KISS and YAGNI: choose the smallest structure that solves today's requirement.
- Prefer ordinary functions and standard-library facilities. Do not add speculative
  factories, managers, providers, adapters, plugin APIs, or empty future modules.
- Keep names and ownership clear, changes focused, and style consistent.
- Explain non-obvious intent and constraints in comments; avoid narrating code.
- Remove unused code, imports, settings and dependencies.
- Record significant architecture decisions and their tradeoffs in docs/decisions.
- Integrate proven tools; do not reimplement Restic, PostgreSQL or monitoring tools.

## Reliability and security

- Validate untrusted input at boundaries. Reject unknown settings and duplicate names.
- Never store credentials in YAML, code, command arguments, logs, exceptions, fixtures,
  or commits. Use environment references or private credential files. Do not render
  raw validation inputs or subprocess stderr that might contain credentials.
- No `shell=True`. Use explicit argument lists, timeouts, and checked exit codes.
- Handle cancellation and subprocess cleanup; test normal and failure paths.
- Never hide failures behind broad exception handling or retry indefinitely.
- Plaintext dumps require private directories/files and cleanup on success/failure.
- Serialize operations per service. Record interrupted jobs honestly; never infer
  success from an artifact's existence.
- **Never write into an existing database.** Restore only into a target this run
  created: a new container (ADR 0010) or a new database whose name did not exist
  (ADR 0011). If emptiness or ownership of the target is uncertain, stop.
  On failure, clean up only what this run created.
- Recovery that writes to a real server requires explicit confirmation by the
  operator (an interactive prompt or `--yes`).
- Fault experiments and integration tests use disposable infrastructure and
  synthetic data only.
- Treat paths, symlinks, ownership and permissions as security boundaries.
- CI uses minimum permissions, pinned actions and no production secrets. Never use
  privileged workflows to execute untrusted pull-request code.

## Evidence

- Do not guess library APIs: consult installed APIs or official documentation.
- Never claim a test, CI run, recovery, benchmark, deployment or user adoption that
  was not observed. Mock tests cannot prove actual database restoration.
- Fix test failures; do not delete tests or weaken assertions to obtain a pass.
- Prefer real verification over additional code. Code volume and commit count are
  not measures of progress.
- Record tested platforms and limitations. Distinguish DB restore duration from
  service recovery time.

## Required checks

`uv sync --locked --group dev`

`uv run --locked ruff check .`

`uv run --locked ruff format --check .`

`uv run --locked pytest`

`uv build --no-sources`

`gitleaks dir . --redact --no-banner` (CI also runs it; if it cannot run locally, say so)

`uv export --locked --no-dev --no-emit-project --format requirements-txt --output-file /tmp/finrecover-requirements.txt`

`uv run --locked pip-audit --strict --disable-pip -r /tmp/finrecover-requirements.txt`
