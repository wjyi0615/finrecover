"""Fixed verification query for the two synthetic int4 tables, PostgreSQL 15."""


# Binary int4 is fixed-width and network ordered. A presence byte distinguishes
# NULL from every integer. Aggregation is for these tiny test fixtures only.
def rows_for(table):
    assert table in {"a_first", "sample"}
    return f"""(SELECT json_build_array(count(*), encode(sha256(COALESCE(
        string_agg(CASE WHEN id IS NULL THEN decode('00','hex') ELSE
        decode('01','hex') || int4send(id) END, ''::bytea ORDER BY id NULLS FIRST),
        ''::bytea)), 'hex')) FROM public.{table})"""


EVIDENCE = f"""SELECT json_build_object(
    'columns', (SELECT json_agg(json_build_array(c.relname, c.relkind, a.attname,
        a.atttypid::regtype::text, a.attnotnull) ORDER BY c.relname COLLATE "C", a.attnum)
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_attribute a ON a.attrelid=c.oid
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')
        AND a.attnum>0 AND NOT a.attisdropped),
    'constraints', (SELECT json_agg(json_build_array(conrelid::regclass::text,
        pg_get_constraintdef(oid)) ORDER BY conrelid::regclass::text COLLATE "C", conname)
        FROM pg_constraint WHERE connamespace='public'::regnamespace),
    'a_first', {rows_for("a_first")}, 'sample', {rows_for("sample")})"""
