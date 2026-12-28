"""Credential-free identity of actual SQL resources used for recovery binding."""


from dataclasses import dataclass


def sql_resource_identity(conn, tables):
    with conn.cursor() as cur:
        cur.execute("SELECT current_database(),current_schema(),inet_server_addr()::text,"
                    "current_setting('port'),(SELECT oid FROM pg_database WHERE datname=current_database()),"
                    "(SELECT system_identifier::text FROM pg_catalog.pg_control_system())")
        database, schema, address, port, database_oid, cluster = cur.fetchone()
        socket = conn.info.host if address is None else None
        if not cluster or (address is None and not socket):
            raise ValueError("cannot identify the SQL recovery cluster or socket endpoint")
        resources = []
        for table in sorted(tables):
            if isinstance(table, tuple):
                namespace_name, table_name = table
                where = "n.nspname=%s AND c.relname=%s"
                parameters = (namespace_name, table_name)
            else:
                where = "c.relname=%s AND pg_catalog.pg_table_is_visible(c.oid)"
                parameters = (table.lower(),)
            cur.execute("SELECT n.nspname,c.relname,c.oid FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid=c.relnamespace "
                        "WHERE " + where, parameters)
            row = cur.fetchone()
            if row is None:
                raise ValueError('recovery table is missing')
            namespace, name, oid = row
            cur.execute("SELECT attname,format_type(atttypid,atttypmod) FROM pg_attribute "
                        "WHERE attrelid=%s AND attnum>0 AND NOT attisdropped ORDER BY attnum", (oid,))
            resources.append({'schema': namespace, 'name': name, 'oid': oid,
                              'columns': [list(column) for column in cur]})
    return {'database': database, 'database_oid': database_oid, 'schema': schema,
            'cluster': cluster, 'server_address': address, 'server_port': int(port),
            'socket_directory': socket, 'tables': resources}


def _parse_search_path(raw: str, current_user: str) -> list[str]:
    schemas: list[str] = []
    for part in str(raw or "").split(","):
        token = part.strip()
        if not token:
            continue
        if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
            name = token[1:-1].replace('""', '"')
        else:
            name = token.lower()
        schemas.append(current_user if name == "$user" else name)
    return schemas


def probe_owner_namespace(conn, query: str, *, deadline=None) -> str:
    """Resolve the DDL target on the owner session, including first startup."""
    with conn.cursor() as cur:
        cur.execute(query)
        if deadline is not None:
            from fs.sql_adapter.pool import wait_for_postgres
            wait_for_postgres(conn, deadline)
        namespace, = cur.fetchone()
        if not namespace:
            raise ValueError("owner search_path has no usable schema")
        return namespace


def sql_database_target(
    conn,
    *,
    grant_target_schema: str = "",
    grant_roles: tuple[str, ...] | None = (),
    planned_schema: bool = False,
    deadline=None,
) -> tuple[str, str, str | None, str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_database(), current_user, current_schema(), current_setting('search_path'),"
            "inet_server_addr()::text, current_setting('port')"
        )
        if deadline is not None:
            from fs.sql_adapter.pool import wait_for_postgres
            wait_for_postgres(conn, deadline)
        row = cur.fetchone()
        if not row:
            return ("", "", None, "")
        database, user, current, search_path, address, port = row
        endpoint = address if address is not None else conn.info.host
        if (
            grant_target_schema
            and current != grant_target_schema
            and (grant_roles is None or user in grant_roles)
        ):
            candidates = _parse_search_path(search_path, user)
            if grant_target_schema in candidates:
                cur.execute(
                    "SELECT nspname, pg_catalog.has_schema_privilege(oid, 'USAGE') "
                    "FROM pg_catalog.pg_namespace WHERE nspname = ANY(%s)",
                    (candidates,),
                )
                if deadline is not None:
                    wait_for_postgres(conn, deadline)
                accessible = {
                    str(item[0]) for item in cur.fetchall()
                    if item[1] or str(item[0]) == grant_target_schema
                }
                # A fresh database may not yet contain the schema that DDL will
                # create. Respect any earlier, already accessible search_path entry.
                if planned_schema:
                    accessible.add(grant_target_schema)
                resolved = next((name for name in candidates if name in accessible), "")
                return (database, resolved, endpoint, port)
        return (database, current or "", endpoint, port)


@dataclass(frozen=True)
class RuntimeSchema:
    """Apply one namespace and grant plan to owner-backed runtime connections.

    None means the initializer grants the connected role. An explicit tuple
    only anticipates grants for its members, including when the tuple is empty.
    """
    namespace: str | None
    grant_roles: tuple[str, ...] | None = ()

    def dsn(self, dsn: str) -> str:
        """Set implicit paths only. Explicit paths are checked on the connection."""
        if not self.namespace:
            return dsn
        namespace = self.namespace
        import re
        from psycopg2.extensions import make_dsn, parse_dsn

        options = parse_dsn(dsn).get("options", "")
        if re.search(r"\bsearch_path\s*=", options, re.IGNORECASE):
            return dsn
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_$-]*", namespace):
            raise ValueError("Configure an explicit search_path for this openGauss schema")
        path = f'"{namespace}",public' if namespace != "public" else "public"
        return make_dsn(dsn, options=f"{options} -c search_path={path}".strip())

    def target(self, conn, *, deadline=None, existing_schema=""):
        return sql_database_target(
            conn, grant_target_schema=self.namespace or existing_schema,
            grant_roles=self.grant_roles, planned_schema=bool(self.namespace), deadline=deadline,
        )


def runtime_grant_roles(conn, configured):
    if configured:
        return tuple(configured)
    with conn.cursor() as cur:
        cur.execute("SELECT current_user")
        return (cur.fetchone()[0],)


def validate_sql_role_targets(config):
    """Check the SQL target shared by the application, worker and optional owner."""
    from contextlib import closing

    from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn, supports_namespace_probe

    app = config.sql_connection_string
    worker = config.sql_worker_connection_string
    owner = config.sql_schema_connection_string
    if not app:
        raise ValueError("an independent SQL worker requires storage.connection_string")
    driver = infer_sql_driver_for_dialect_or_dsn(config.sql_dialect, app)

    if owner and supports_namespace_probe(driver):
        from fs.sql_adapter.pool import resolve_connection_dialect
        query = resolve_connection_dialect(config.sql_dialect, owner, 5).namespace_query()
    else:
        query = None

    def target(dsn, owner_schema=""):
        plan = RuntimeSchema(owner_schema if query else None, None if owner else ())
        with closing(driver.connect(plan.dsn(dsn), connect_timeout=5)) as conn:
            if driver.name == "pymysql":
                with conn.cursor() as cur:
                    cur.execute("SELECT DATABASE(), DATABASE(), @@server_uuid, @@port")
                    return cur.fetchone()
            database, schema, host, port = plan.target(conn, existing_schema=owner_schema)
            if query and not owner_schema:
                schema = probe_owner_namespace(conn, query)
            return database, schema, host, port

    expected = target(owner or app)
    runtime = (app, worker) if owner else (worker,)
    if not expected[1] or any(target(dsn, expected[1]) != expected for dsn in runtime):
        raise ValueError("SQL application, worker and owner must resolve to the same database and schema")
