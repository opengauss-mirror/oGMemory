"""Render transactional column migrations for PostgreSQL-family schema initializers."""

from __future__ import annotations

import re


def _identifier(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise ValueError("Invalid table or column name")
    return value.lower()


def column_upgrade_sql(
    targets: dict[tuple[str, str], int | None],
    policies: set[tuple[str, str]],
    *,
    triggers: tuple[tuple[str, str, str], ...] = (),
) -> str:
    """Widen bounded columns. The caller must reinstall its policies in this transaction.

    A positive length requests A-mode character semantics. None requests TEXT
    for derived projection paths. Keep wider and unbounded columns intact.
    """
    if not targets:
        return ""
    values = []
    for (table, column), width in sorted(targets.items()):
        if width is not None and (type(width) is not int or width < 1):
            raise ValueError("Invalid column width")
        values.append(f"('{_identifier(table)}','{_identifier(column)}',{width or 0})")
    # Only policies declared in this schema may be removed. Some reference
    # another table, e.g. edge_projection_jobs depends on context_nodes.uri.
    removals = "\n".join(
        f"            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() "
        f"AND table_name='{_identifier(table)}') THEN "
        f"DROP POLICY IF EXISTS {_identifier(policy)} ON {_identifier(table)}; END IF;"
        for table, policy in sorted(policies)
    )
    # openGauss revalidates foreign keys as the DDL owner. Give the owner
    # full visibility of both ends only for this ALTER, under its DDL locks.
    before = after = ""
    if any(width is not None for width in targets.values()):
        before = """
        SELECT array_agg(DISTINCT related.relname::text ORDER BY related.relname::text)
          INTO forced
          FROM pg_constraint fk
          JOIN pg_class related ON related.oid IN (fk.conrelid, fk.confrelid)
          JOIN pg_namespace ns ON ns.oid=related.relnamespace
         WHERE fk.contype='f' AND ns.nspname=current_schema()
           AND EXISTS (
               SELECT 1 FROM pg_attribute a
                WHERE a.attrelid=format('%I.%I', current_schema(), change.rel)::regclass
                  AND a.attname::text=ANY(change.columns_to_alter)
                  AND ((a.attrelid=fk.conrelid AND a.attnum=ANY(fk.conkey))
                    OR (a.attrelid=fk.confrelid AND a.attnum=ANY(fk.confkey)))
           )
           AND 'force_rowsecurity=true'=ANY(related.reloptions);
        IF forced IS NOT NULL THEN
            FOREACH rel_name IN ARRAY forced LOOP
                EXECUTE format('ALTER TABLE %I.%I NO FORCE ROW LEVEL SECURITY', current_schema(), rel_name);
            END LOOP;
        END IF;"""
        after = """
        IF forced IS NOT NULL THEN
            FOREACH rel_name IN ARRAY forced LOOP
                EXECUTE format('ALTER TABLE %I.%I FORCE ROW LEVEL SECURITY', current_schema(), rel_name);
            END LOOP;
        END IF;"""
    # Only detach UPDATE OF triggers that the same schema will reinstall.
    detach = ""
    if triggers:
        dependencies = ", ".join(
            f"('{_identifier(table)}','{_identifier(trigger)}','{_identifier(column)}')"
            for table, trigger, column in sorted(triggers)
        )
        detach = f"""
        FOR rel_name IN
            SELECT DISTINCT t.name FROM (VALUES {dependencies}) AS t(rel, name, col)
             WHERE t.rel=change.rel AND t.col=ANY(change.columns_to_alter)
        LOOP
            EXECUTE format('DROP TRIGGER IF EXISTS %I ON %I.%I', rel_name, current_schema(), change.rel);
        END LOOP;"""
    return f"""
DO $width$
DECLARE
    change RECORD;
    forced text[];
    rel_name text;
    detached BOOLEAN := FALSE;
BEGIN
    FOR change IN
        SELECT c.table_name AS rel, array_agg(c.column_name::text) AS columns_to_alter,
               string_agg(format('ALTER COLUMN %I TYPE %s', c.column_name,
                   CASE WHEN t.width=0 THEN 'TEXT' ELSE 'NVARCHAR2(' || t.width || ')' END),
                   ', ' ORDER BY c.ordinal_position) AS changes
        FROM information_schema.columns c
        JOIN (VALUES {','.join(values)}) AS t(rel, col, width)
          ON c.table_name=t.rel AND c.column_name=t.col
        WHERE c.table_schema=current_schema() AND c.character_maximum_length IS NOT NULL
          AND ((t.width=0 AND c.data_type IN ('character varying','nvarchar2'))
            OR (c.data_type='character varying' AND c.character_maximum_length <= t.width)
            OR (c.data_type='nvarchar2' AND c.character_maximum_length < t.width))
        GROUP BY c.table_name ORDER BY c.table_name
    LOOP
        IF NOT detached THEN
{removals}
            detached := TRUE;
        END IF;
{detach}{before}
        EXECUTE format('ALTER TABLE %I.%I %s', current_schema(), change.rel, change.changes);{after}
    END LOOP;
END $width$;
"""
