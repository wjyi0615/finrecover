# FinRecover engineering rules

FinRecover is an experimental, self-hosted, agentless-first operations CLI.
Recovery readiness is the product direction. Phase 0 established the scaffold.
Phase 5 Recovery Core targets the v0.1.0 Backup Core Alpha milestone.
Follow docs/requirements-v0.1.md and ADR 0004. Keep recovery gated by Issue #7.
Stop after the requested subphase. Planning never authorizes implementation.

## Engineering and language policy

- Prioritize an installed backup → restore → verify → history workflow. Measure
  completion by observable outcomes. Narrow support before adding complexity.
  Never weaken mandatory isolation, authorization or verification.
- Reuse tested components. Justify new dependencies with a current requirement.
  Keep experiments visibly separate from supported commands. Record deferred
  work without building speculative infrastructure.
- Use English for code, identifiers, comments, technical documentation, branches,
  commits, GitHub issues, PRs, reviews and release notes. Preserve and maintain
  existing Korean documentation, including README.ko.md.
- Communicate with the maintainer in Korean for plans, progress, explanations,
  risks, decisions, approval requests and completion reports.

## Work sequence

- Read existing code and documents before changing them. Preserve user changes.
- Use one Issue with explicit acceptance criteria per independently testable change.
- After initial repository setup, fetch current main and create a feature branch:
  `feat/project-bootstrap`, `feat/config-validation`, `fix/restore-target-validation`.
- Use Conventional Commits. Additional fixes belong on the same PR branch.
- Before each push: inspect the exact diff and tracked files, run Ruff, tests,
  Gitleaks, and dependency audit. Stop for exposed secrets. Deleting an exposed
  secret is insufficient: notify the maintainer, revoke/rotate it, and plan history
  cleanup with explicit authorization.
- Initial public repository creation and first push require user approval.
  Subsequent feature pushes and PRs are allowed within the approved scope.
- Never merge without user approval. Never force-push, rewrite history, delete a
  repository, release, or publish a package without separate approval.
- Do not develop or push features directly on main after initial setup.
- PRs must state Summary, Motivation, Changes, Related Issue, Acceptance Criteria,
  Testing, Security Considerations, Breaking Changes, and Known Limitations.

## Simplicity and maintainability

- Use KISS and YAGNI: choose the smallest structure that solves today's requirement.
- Prefer ordinary functions and standard-library facilities. Do not add speculative
  factories, managers, providers, adapters, plugin APIs, or empty future modules.
- Keep names and ownership clear, changes focused, and style consistent.
- Explain non-obvious intent and constraints in comments; avoid narrating code.
- Remove unused code, imports, settings and dependencies. Explain each dependency.
- Record architecture decisions and their concrete tradeoffs in docs/decisions.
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
  success from an artifact's existence. Document single-controller limitations.
- Never restore to production or a non-empty target. Connection-string inequality
  does not prove isolation. Require trustworthy target identity and isolation;
  uncertainty must stop restoration. Retain SSH host-key validation when implemented.
- Destructive operations require explicit authorization. Fault experiments and
  integration tests use disposable infrastructure and synthetic data only.
- Treat paths, symlinks, ownership and permissions as security boundaries.
- CI uses minimum permissions, pinned actions and no production secrets. Never use
  privileged workflows to execute untrusted pull-request code.

## Evidence

- Do not guess library APIs: consult installed APIs or official documentation.
- Never claim a test, CI run, recovery, benchmark, deployment or user adoption that
  was not observed. Mock tests cannot prove actual database restoration.
- Fix test failures; do not delete tests or weaken assertions to obtain a pass.
- Prefer real verification over additional code. Review for unnecessary code after
  implementation. Code volume and commit count are not measures of progress.
- Record tested platforms and limitations. Distinguish backup start, consistency
  point and finish, DB restore duration and service RTO, targets and measurements.

## Required checks

`uv sync --locked --group dev`

`uv run --locked ruff check .`

`uv run --locked ruff format --check .`

`uv run --locked pytest`

`uv build --no-sources`

`gitleaks dir . --redact --no-banner`

`gitleaks git . --redact --no-banner` (after the initial commit exists)

`uv export --locked --no-dev --no-emit-project --format requirements-txt --output-file /tmp/finrecover-requirements.txt`

`uv run --locked pip-audit --strict --disable-pip -r /tmp/finrecover-requirements.txt`
