# Contributing

Start with an Issue describing Problem, Goal, Scope, Acceptance Criteria and
Testing Requirements. Keep each PR independently reviewable and within the current
milestone. Follow [AGENTS.md](AGENTS.md) and the [conduct policy](CODE_OF_CONDUCT.md).

Use Python 3.12+ and uv. Run the README checks before proposing a change. After
initial setup, branch from current main using `feat/`, `fix/`, `docs/` or `refactor/`.
Use Conventional Commits. Push follow-up fixes to the same PR. Do not push features
directly to main. A maintainer must approve merging; agents never auto-merge.

Install [Gitleaks](https://github.com/gitleaks/gitleaks) and run both working-tree
and Git-history scans before every push:

```sh
gitleaks dir . --redact --no-banner
gitleaks git . --redact --no-banner
uv export --locked --all-groups --no-emit-project --format requirements-txt --output-file /tmp/finrecover-audit.txt
uv run --locked pip-audit --strict --disable-pip -r /tmp/finrecover-audit.txt
```

Inspect `git diff --check`, the full proposed diff and `git ls-files` as well.
Never commit dumps, `.env`, production settings, histories, logs or credentials.
Use synthetic data in disposable environments. Never relax tests or protections to
obtain green CI. Report unexecuted checks and their blockers explicitly.

PRs use the provided template. Describe behavior and evidence, including negative
paths. Declare new dependencies and architectural tradeoffs. Do not claim a real
recovery based on mocks. Package publication, releases, destructive actions and
history changes require separate explicit approval.

Release policy: initial development is Experimental; 0.1/0.2 are Alpha. Follow
Semantic Versioning for releases, and document breaking changes. There is no
automated publication workflow in Phase 0.
