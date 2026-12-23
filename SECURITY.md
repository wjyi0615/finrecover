# Security policy

There are no supported production releases. FinRecover is an experimental CLI that backs up
PostgreSQL and restores backups into disposable containers or new databases, never over existing ones. Security fixes are developed against main.

Do not post credentials, production data, exploit payloads or sensitive logs in
public Issues. Use GitHub's **Security -> Report a vulnerability**
for a [private report](https://github.com/wjyi0615/finrecover/security/advisories/new).
Private vulnerability reporting is enabled for this repository.

If that control is absent, request a private reporting channel from the maintainer
without disclosing vulnerability details publicly. No response-time guarantee or
dedicated private address has been established during Phase 0.

A report should privately identify the version/commit, impact, minimal reproduction
with synthetic data and suggested mitigations. Redact all secrets.

If a credential was exposed, revoke/rotate it promptly; deleting the text or closing
the Issue is insufficient. Coordinate any Git history cleanup with explicit approval.
See [the security design](docs/security.md) for engineering boundaries and open risks.
