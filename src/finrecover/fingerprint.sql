-- One session exports the snapshot, reads it and keeps its ACCESS SHARE locks
-- until pg_dump has finished. TRUNCATE is not snapshot-safe without them.
\set ON_ERROR_STOP on
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
-- The session waits idle while pg_dump runs. Some settings are version-specific.
SELECT set_config(name, '0', true) IS NULL FROM pg_catalog.pg_settings
WHERE name IN ('idle_in_transaction_session_timeout', 'transaction_timeout') \g /dev/null
SET LOCAL statement_timeout = :limit_ms;
-- Pin everything that changes how a stored value is rendered as text.
SET LOCAL search_path = pg_catalog;
SET LOCAL client_encoding = 'UTF8';
SET LOCAL standard_conforming_strings = on;
SET LOCAL row_security = off;
SET LOCAL TimeZone = 'UTC';
SET LOCAL DateStyle = 'ISO, YMD';
SET LOCAL IntervalStyle = 'postgres';
SET LOCAL extra_float_digits = 1;
SET LOCAL bytea_output = 'hex';
SET LOCAL lc_monetary = 'C';
SET LOCAL xmloption = 'content';

SELECT json_build_array('database', pg_export_snapshot(),
  current_setting('server_version_num')::int, current_setting('server_encoding'),
  (SELECT count(*) FROM pg_largeobject_metadata),
  (SELECT coalesce(json_agg(extname ORDER BY extname COLLATE "C"), '[]') FROM pg_extension));

-- (r.*) is the whole row even if the table has a column called r.
SELECT format('SELECT json_build_array(''table'', %L, %L, count(*), '
  'coalesce(sum(hashtextextended((r.*)::text COLLATE "C", 0)::numeric), 0)::text) FROM ONLY %I.%I r',
  n.nspname, c.relname, n.nspname, c.relname)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'r' AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
  AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                  AND d.objid = c.oid AND d.deptype = 'e')
ORDER BY n.nspname COLLATE "C", c.relname COLLATE "C" \gexec

-- Names and types only. PostgreSQL rewrites some expressions, including CHECK
-- definitions, when a dump is loaded, so comparing their text gives false alarms.
WITH member AS (
  SELECT classid, objid FROM pg_depend WHERE deptype = 'e'
), rel AS (
  SELECT c.oid, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_index i ON i.indexrelid = c.oid
  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    -- pg_dump omits invalid indexes left by a failed CREATE INDEX CONCURRENTLY.
    AND (i.indexrelid IS NULL OR i.indisvalid OR c.relkind = 'I')
    AND NOT EXISTS (SELECT FROM member WHERE classid = 'pg_class'::regclass
                    AND objid IN (c.oid, i.indrelid))
), item(kind, line) AS (
  SELECT 'relations', oid::regclass || ' ' || relkind::text FROM rel
  UNION ALL
  SELECT 'columns', a.attrelid::regclass || ' ' || quote_ident(a.attname) || ' '
         || format_type(a.atttypid, a.atttypmod) || ' ' || a.attnotnull
  FROM pg_attribute a JOIN rel ON rel.oid = a.attrelid
  WHERE rel.relkind IN ('r', 'p', 'v', 'm', 'f', 'c') AND a.attnum > 0 AND NOT a.attisdropped
  UNION ALL
  SELECT 'constraints', conrelid::regclass || ' ' || quote_ident(conname) || ' '
         || contype::text || ' ' || convalidated
  FROM pg_constraint JOIN rel ON rel.oid = conrelid
  -- Only PostgreSQL 18 and newer list NOT NULL here. Columns already cover it.
  WHERE contype <> 'n'
  UNION ALL
  SELECT 'triggers', tgrelid::regclass || ' ' || quote_ident(tgname) || ' ' || tgenabled::text
  FROM pg_trigger JOIN rel ON rel.oid = tgrelid WHERE NOT tgisinternal
  UNION ALL
  SELECT 'policies', polrelid::regclass || ' ' || quote_ident(polname)
  FROM pg_policy JOIN rel ON rel.oid = polrelid
  UNION ALL
  SELECT 'functions', p.oid::regprocedure::text
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
    AND NOT EXISTS (SELECT FROM member WHERE classid = 'pg_proc'::regclass AND objid = p.oid)
  UNION ALL
  SELECT 'enums', e.enumtypid::regtype || ' ' || quote_literal(e.enumlabel) || ' '
         || row_number() OVER (PARTITION BY e.enumtypid ORDER BY e.enumsortorder)
  FROM pg_enum e WHERE NOT EXISTS (SELECT FROM member WHERE classid = 'pg_type'::regclass
                                   AND objid = e.enumtypid)
)
SELECT json_build_array('schema', kind, count(*), encode(sha256(convert_to(
  string_agg(line, E'\n' ORDER BY line COLLATE "C"), 'UTF8')), 'hex'))
FROM item GROUP BY kind ORDER BY kind COLLATE "C";
\echo END
