CREATE TABLE jobs (
    job_id TEXT PRIMARY KEY NOT NULL CHECK(length(job_id)=32 AND job_id NOT GLOB '*[^0-9a-f]*'),
    service TEXT NOT NULL CHECK(length(service) BETWEEN 1 AND 63 AND service GLOB '[a-z]*'
        AND service NOT GLOB '*[^a-z0-9_-]*'),
    operation TEXT NOT NULL CHECK(operation IN ('backup','restore','verify')),
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    elapsed_ms INTEGER CHECK(elapsed_ms IS NULL OR
                             (typeof(elapsed_ms)='integer' AND elapsed_ms>=0)),
    snapshot_id TEXT CHECK(length(snapshot_id)=64 AND snapshot_id NOT GLOB '*[^0-9a-f]*'),
    archive_bytes INTEGER CHECK(archive_bytes IS NULL OR
                                (typeof(archive_bytes)='integer' AND archive_bytes>0)),
    archive_sha256 TEXT CHECK(length(archive_sha256)=64 AND archive_sha256 NOT GLOB '*[^0-9a-f]*'),
    failure_code TEXT,
    backup_id TEXT CHECK(length(backup_id)=32 AND backup_id NOT GLOB '*[^0-9a-f]*'),
    restore_id TEXT REFERENCES jobs(job_id),
    allocation_ref TEXT CHECK(length(allocation_ref)=64 AND allocation_ref NOT GLOB '*[^0-9a-f]*'),
    database_restore_ns INTEGER CHECK(database_restore_ns IS NULL OR
        (typeof(database_restore_ns)='integer' AND database_restore_ns>0)),
    restore_total_ns INTEGER CHECK(restore_total_ns IS NULL OR
        (typeof(restore_total_ns)='integer' AND restore_total_ns>=database_restore_ns)),
    verification_ns INTEGER CHECK(verification_ns IS NULL OR
        (typeof(verification_ns)='integer' AND verification_ns>0)),
    UNIQUE(restore_id, operation),
    CHECK ((status='running') = (finished_at IS NULL)),
    CHECK ((status IN ('failed','interrupted','indeterminate')) = (failure_code IS NOT NULL)),
    CHECK (operation!='backup' OR (
        status IN ('running','succeeded','failed','interrupted')
        AND (status!='running' OR elapsed_ms IS NULL)
        AND (status IN ('running','interrupted') OR elapsed_ms IS NOT NULL)
        AND (status='succeeded') = (snapshot_id IS NOT NULL)
        AND (status='succeeded') = (archive_bytes IS NOT NULL)
        AND (status='succeeded') = (archive_sha256 IS NOT NULL)
        AND (failure_code IS NULL OR failure_code IN
            ('tool_failed','timeout','cancelled','io_error','outcome_unknown','interrupted'))
        AND backup_id IS NULL AND restore_id IS NULL AND allocation_ref IS NULL
        AND database_restore_ns IS NULL AND restore_total_ns IS NULL AND verification_ns IS NULL
    )),
    CHECK (operation='backup' OR (
        backup_id IS NOT NULL AND restore_id IS NOT NULL AND allocation_ref IS NOT NULL
        AND backup_id!=restore_id AND backup_id!=job_id
        AND snapshot_id IS NOT NULL AND archive_sha256 IS NOT NULL
        AND archive_bytes IS NULL AND elapsed_ms IS NULL
        AND (failure_code IS NULL OR failure_code IN ('timeout','cancelled')
             OR (status='indeterminate' AND failure_code='outcome_unknown')
             OR (operation='restore' AND status='indeterminate' AND failure_code='worker_unconfirmed')
             OR (operation='restore' AND status='failed' AND failure_code='tool_failed')
             OR (operation='verify' AND status='failed' AND failure_code='mismatch'))
        AND (status IN ('running','failed','indeterminate')
             OR (operation='restore' AND status='restored_pending_verification')
             OR (operation='verify' AND status='verified'))
        AND (operation='restore') = (job_id=restore_id)
        AND (status='restored_pending_verification') = (database_restore_ns IS NOT NULL)
        AND (status='restored_pending_verification') = (restore_total_ns IS NOT NULL)
        AND (status='verified') = (verification_ns IS NOT NULL)
    ))
)
