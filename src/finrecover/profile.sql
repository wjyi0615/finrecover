-- Both paths require the same closed object inventory. Only the producer
-- locks tables and exports a snapshot. The verifier already holds its reader.
\if :sealed_reader
SET LOCAL search_path = pg_catalog;
SET LOCAL row_security = off;
\else
-- Lock first, then inspect and export in ONE read-committed statement.
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL search_path = pg_catalog;
SELECT format('LOCK TABLE ONLY public.%I IN SHARE MODE NOWAIT', relname)
FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'
  AND relname COLLATE "C" ~ '^[a-z][a-z0-9_]*$' ORDER BY oid
\gexec
\endif

WITH tables AS (
 SELECT c.oid, c.relname, c.reltype, t.typarray, k.oid AS constraint_id,
        k.conname, k.conindid, a.attname AS pk, a.attnum AS key_num
 FROM pg_class c
 JOIN pg_type t ON t.oid = c.reltype
 JOIN pg_constraint k ON k.conrelid = c.oid AND k.contype = 'p'
 JOIN pg_attribute a ON a.attrelid = c.oid AND k.conkey = ARRAY[a.attnum]
 JOIN pg_index i ON i.indexrelid = k.conindid AND i.indrelid = c.oid
 JOIN pg_class idx ON idx.oid = i.indexrelid
 JOIN pg_opclass op ON op.oid = i.indclass[0]
 WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
   AND c.relpersistence = 'p' AND c.relam = (SELECT oid FROM pg_am WHERE amname='heap')
   AND NOT (c.relispartition OR c.relrowsecurity OR c.relforcerowsecurity)
   AND c.reloptions IS NULL AND c.reltablespace = 0
\if :sealed_reader
   AND c.relowner <> current_user::regrole
   AND has_table_privilege(c.oid, 'SELECT')
   AND NOT EXISTS (SELECT FROM aclexplode(c.relacl) acl WHERE acl.grantee <> c.relowner
       AND (acl.grantee <> current_user::regrole OR acl.privilege_type <> 'SELECT'
            OR acl.is_grantable))
\else
   AND c.relacl IS NULL
\endif
   AND k.convalidated AND NOT k.condeferrable AND a.attnotnull
   AND i.indisprimary AND i.indisunique AND i.indisvalid AND i.indisready AND i.indislive
   AND i.indnatts = 1 AND i.indkey[0] = a.attnum AND i.indoption[0] = 0
   AND i.indexprs IS NULL AND i.indpred IS NULL AND idx.reloptions IS NULL
   AND idx.reltablespace = 0 AND idx.relname = k.conname
   AND idx.relam = (SELECT oid FROM pg_am WHERE amname='btree')
   AND op.opcnamespace = 'pg_catalog'::regnamespace AND op.opcname = 'int4_ops'
\if :sealed_reader
   AND current_user = 'verifier' AND session_user = current_user
   AND EXISTS (SELECT FROM pg_roles r WHERE r.rolname=current_user
               AND NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                        OR r.rolbypassrls)
               AND NOT EXISTS (SELECT FROM pg_auth_members WHERE member=r.oid))
   AND current_setting('transaction_read_only') = 'on'
   AND current_setting('transaction_isolation') = 'repeatable read'
\else
   AND EXISTS (SELECT FROM pg_locks WHERE pid=pg_backend_pid() AND relation=c.oid
               AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
               AND mode='ShareLock' AND granted)
\endif
), cols AS (
 SELECT a.* FROM pg_attribute a JOIN tables t ON t.oid=a.attrelid WHERE a.attnum>0
), expected_deps AS (
 -- The row type, its array, namespace, primary constraint and backing index
 -- are the only non-bootstrap dependency edges for this profile.
 SELECT 'pg_type'::regclass::oid, reltype, 0, 'pg_class'::regclass::oid, oid, 0, 'i'::text FROM tables
 UNION ALL SELECT 'pg_type'::regclass, typarray, 0, 'pg_type'::regclass, reltype, 0, 'i' FROM tables
 UNION ALL SELECT 'pg_class'::regclass, oid, 0, 'pg_namespace'::regclass,
                  'public'::regnamespace, 0, 'n' FROM tables
 UNION ALL SELECT 'pg_constraint'::regclass, constraint_id, 0, 'pg_class'::regclass,
                  oid, key_num, 'a' FROM tables
 UNION ALL SELECT 'pg_class'::regclass, conindid, 0, 'pg_constraint'::regclass,
                  constraint_id, 0, 'i' FROM tables
), actual_deps AS (
 SELECT classid,objid,objsubid,refclassid,refobjid,refobjsubid,deptype::text
 FROM pg_depend WHERE objid>=16384 OR refobjid>=16384
)
SELECT json_build_array(
\if :sealed_reader
 NULL,
\else
 pg_export_snapshot(),
\endif
 json_agg(json_build_array(
 relname, conname, pk, (SELECT json_agg(json_build_array(attname,attnotnull) ORDER BY attnum)
                        FROM cols WHERE attrelid=t.oid)) ORDER BY t.oid),
\if :sealed_reader
 (SELECT oid::bigint FROM pg_database WHERE datname=current_database() AND NOT datallowconn)
\elif :capture_identity
 (SELECT json_build_object('system_id', system_identifier::text,
                           'database_oid', d.oid::bigint, 'database_name', d.datname)
  FROM pg_control_system(), pg_database d WHERE d.datname=current_database())
\else
 NULL
\endif
)
FROM tables t
HAVING count(*) > 0
 AND current_setting('server_version_num')::int BETWEEN 150020 AND 159999
 AND current_setting('server_encoding')='UTF8'
 AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspname NOT IN
                 ('public','pg_catalog','information_schema','pg_toast'))
 AND (SELECT count(*) FROM pg_extension)=1
 AND EXISTS (SELECT FROM pg_extension WHERE extname='plpgsql' AND oid<16384)
 AND NOT EXISTS (SELECT FROM pg_largeobject_metadata)
 AND NOT EXISTS (SELECT FROM pg_publication)
 AND NOT EXISTS (SELECT FROM pg_subscription WHERE subdbid =
                 (SELECT oid FROM pg_database WHERE datname=current_database()))
 AND NOT EXISTS (SELECT FROM pg_event_trigger)
 AND NOT EXISTS (SELECT FROM pg_language WHERE oid>=16384)
 AND NOT EXISTS (SELECT FROM pg_foreign_data_wrapper)
 AND NOT EXISTS (SELECT FROM pg_cast WHERE oid>=16384)
 AND NOT EXISTS (SELECT FROM pg_collation WHERE oid>=16384)
 AND NOT EXISTS (SELECT FROM pg_default_acl)
 AND NOT EXISTS (SELECT FROM pg_inherits)
 AND NOT EXISTS (SELECT FROM pg_proc WHERE oid>=16384)
 AND NOT EXISTS (SELECT FROM pg_class WHERE oid>=16384 AND oid NOT IN
                 (SELECT oid FROM tables UNION ALL SELECT conindid FROM tables))
 AND NOT EXISTS (SELECT FROM cols WHERE attisdropped OR atttypid<>23 OR atttypmod<>-1
                 OR atthasdef OR attidentity<>'' OR attgenerated<>'' OR attacl IS NOT NULL)
 AND NOT EXISTS (SELECT * FROM actual_deps EXCEPT ALL SELECT * FROM expected_deps)
 AND NOT EXISTS (SELECT * FROM expected_deps EXCEPT ALL SELECT * FROM actual_deps);
\echo END
