# Dependency inventory

Captured from the locked Phase 1 environment on 2026-12-01. These are declared
package licenses, not a substitute for reviewing redistribution notices when packaging
third-party binaries. FinRecover does not vendor PostgreSQL or Restic.

Typer, Pydantic and PyYAML are direct runtime dependencies for CLI, schema and safe
YAML loading. PyMySQL (pure Python) reads MySQL and MariaDB in one consistent snapshot for
`compare`. pytest, Ruff and pip-audit are development tools. Rich is already a
Typer dependency and its ANSI parser is used by help-output tests.
Hatchling is an isolated build dependency (MIT). Revisit its resolved version at release.

| Installed distribution | Version | Declared license |
| --- | --- | --- |
| annotated-doc | 0.0.7 | MIT |
| annotated-types | 0.8.0 | MIT |
| boolean.py | 5.0 | BSD-2-Clause |
| CacheControl | 0.15.0 | Apache-2.0 |
| certifi | 2026.11.20 | MPL-2.0 |
| charset-normalizer | 3.5.3 | MIT |
| cyclonedx-python-lib | 11.14.0 | Apache-2.0 |
| defusedxml | 0.7.1 | PSFL |
| filelock | 4.3.2 | MIT |
| idna | 3.20 | BSD-3-Clause |
| iniconfig | 2.3.1 | MIT |
| license-expression | 30.4.4 | Apache-2.0 |
| markdown-it-py | 4.3.0 | MIT License |
| mdurl | 0.1.2 | MIT License |
| msgpack | 1.2.4 | Apache-2.0 |
| packageurl-python | 0.17.6 | MIT |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause |
| pip | 26.3 | MIT |
| pip-requirements-parser | 32.0.1 | MIT |
| pip_api | 0.0.35 | Apache License |
| pip_audit | 2.10.1 | Apache Software License |
| platformdirs | 4.14.9 | MIT |
| pluggy | 1.7.0 | MIT |
| py-serializable | 2.2.0 | Apache-2.0 |
| pydantic | 2.14.4 | MIT |
| pydantic_core | 2.50.5 | MIT |
| Pygments | 2.21.0 | BSD-2-Clause |
| PyYAML | 6.0.4 | MIT |
| pyparsing | 3.3.3 | MIT |
| PyMySQL | 1.2.4 | MIT |
| pytest | 9.2.0 | MIT |
| requests | 2.34.2 | Apache-2.0 |
| rich | 15.0.0 | MIT |
| ruff | 0.17.6 | MIT |
| shellingham | 1.5.4 | ISC License |
| sortedcontainers | 2.4.0 | Apache 2.0 |
| tomli | 2.5.0 | MIT |
| tomli_w | 1.2.0 | MIT License |
| typer | 0.29.3 | MIT |
| typing-inspection | 0.4.5 | MIT |
| typing_extensions | 4.16.0 | PSF-2.0 |
| urllib3 | 2.8.0 | MIT |

## External tools and redistribution

- PostgreSQL tools: [PostgreSQL License](https://www.postgresql.org/about/licence/).
- Restic: [BSD-2-Clause](https://github.com/restic/restic/blob/master/LICENSE).
- uv: [MIT or Apache-2.0](https://github.com/astral-sh/uv).
- GitHub CLI: [MIT](https://github.com/cli/cli/blob/trunk/LICENSE).
- Gitleaks CLI: [MIT](https://github.com/gitleaks/gitleaks/blob/master/LICENSE). The CI
  uses the CLI directly, not the separately licensed Gitleaks GitHub Action.
- Docker Desktop is an optional host tool with separate distribution terms; use
  the official installation terms for your environment. No Docker binaries are shipped.

Preserve applicable notices when redistributing dependencies. Review the complete
lockfile and built artifacts before release; this inventory is not a claim that all
future dependencies are covered. No release or PyPI publication is authorized.
