-- Only the A-mode dialect allowlist can relax these optional text columns.
DO $upgrade$
DECLARE
    col RECORD;
BEGIN
    FOR col IN
        SELECT c.relname, a.attname
          FROM pg_catalog.pg_attribute a
          JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
          JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = current_schema() AND c.relkind = 'r'
           AND a.attnotnull AND NOT a.attisdropped
           AND (c.relname, a.attname) IN (__EMPTY_TEXT_COLUMNS__)
    LOOP
        EXECUTE 'ALTER TABLE ' || quote_ident(current_schema()) || '.' || quote_ident(col.relname)
             || ' ALTER COLUMN ' || quote_ident(col.attname) || ' DROP NOT NULL';
    END LOOP;
END $upgrade$;
