# ADR 0003: sequential PostgreSQL/Restic backup

Status: proposed in Phase 2, Issue #5.

Keep config.py and the Typer application. backup.py owns the local lock, workspace,
credential environments, sequential dump/upload, curated metadata and snapshot
selection. process.py owns the shared operational subprocess deadline, pipe byte
budget and process-group cleanup. No provider/plugin or general job framework.

Considered streaming pg_dump directly into Restic versus staging a private custom
archive. Staging costs disk space and one hash pass, but proves pg_dump exited
successfully before uploading and provides archive size/hash. Only the archive and
manifest are uploaded; credential files remain outside that explicit input list.

A stable flock inode and inherited descriptor prevent a second backup racing an
orphan tool. Persistent lock-file existence is not evidence of an active job.
The next lock owner reclaims the one known temporary workspace after a hard kill.
A PID file would introduce stale PID/reuse races; no SQLite/history is needed for
this phase. Same-service locking is local to one user/state directory.

A small POSIX selector loop caps combined stdout/stderr while draining both, with
one deadline and kill/reap on failure/cancellation. Capturing then truncating would
not bound memory. Fixed executable arguments and minimal per-tool environments
avoid credential-bearing argv and inherited backend commands. Errors name a stage
and failure class/exit code without publishing arbitrary external messages.

Local and HTTPS REST repositories cover the current configuration's repository
and password references. Cloud SDK/SSH backend environment policies are deferred.
Repository initialization remains an explicit operator action. No restore, history,
scheduler or retention code is introduced. A repository snapshot after a lost
response is possible; failure means success unconfirmed, not automatic rollback.
