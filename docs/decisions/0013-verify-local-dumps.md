# ADR 0013: Verify dump files on disk

## Status

Accepted. Extends [ADR 0012](0012-verify-existing-backups.md).

## Context

Many people keep `pg_dump` files without Restic. ADR 0012 needs a Restic repository, so they
had to adopt another tool before they could check one backup.

## Decision

`finrecover verify --local PATH` runs the checks of ADR 0012 on one file on this machine. Only the
way the dump arrives differs. The outcomes and exit codes are the same.

- `--file` keeps meaning a path inside a Restic snapshot, so existing cron jobs do not change.
- The file is copied into the private work directory first. The original is never written, and
  the restored bytes are the ones that were hashed and counted.
- If its size or modification time changes during the copy, the run stops without a verdict,
  because the backup is probably still being written.

## Consequences

- Free disk space of up to twice the unpacked dump is needed, as with `--file`.
- A local file has no history. FinRecover shows its modification time, not when the dump began.
- `pg_dumpall`, directory-format dumps and MySQL or MariaDB dumps are still not supported.
