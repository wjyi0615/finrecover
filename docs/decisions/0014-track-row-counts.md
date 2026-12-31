# ADR 0014: Compare a dump with the last accepted one

## Status

Accepted. Extends [ADR 0012](0012-verify-existing-backups.md) and
[ADR 0013](0013-verify-local-dumps.md).

## Context

A dump that left out a table, or was made after a table was emptied, is complete and restores, so
`verify` reports `RESTORABLE`. The source database could show the loss, but FinRecover does not
connect to it. An earlier dump can show it too.

## Decision

`--track NAME`, with `--local` or `--file`, saves the row count of each table after a dump
restores and compares the next dump with it. A table without data in the new dump, or one that
lost more than `--max-drop` percent of its rows (20 by default), makes the outcome `SHRUNK` with
exit code 4.

- **Opt-in.** Tables shrink for good reasons, and existing cron jobs must not start to fail.
- **An explicit name.** Many scripts put the date in the file name. A key made from the path would
  find no earlier check each day and pass. The first check says that it compared nothing.
- **A `SHRUNK` dump does not replace the saved counts.** Otherwise the alert would appear once and
  the loss would become normal. `--accept` replaces them.
- **An older dump stops the run**, because comparing backwards proves nothing and may mean that
  the newest backup is gone. `--snapshot` is refused with `--track` for the same reason.
- **An unreadable record is an error**, never a first check.

The record is a private JSON file in the state directory. It holds table names, row counts and the
time of the dump, but no row contents.

## Consequences

- Losses that were there at the first check, and rows that changed while the count stayed, are not
  noticed.
- A slow loss below the limit on every run is not noticed, because each accepted dump becomes the
  new reference.
- Losing the state directory starts over with a first check. CI runners need to keep it.
- Queues, session tables and dropped partitions need `--ignore-table`.
- `verify SERVICE` does not support it yet.
