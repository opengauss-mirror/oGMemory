"""Credential-free identity of actual SQL resources used for recovery binding."""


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


def sql_database_target(
    conn,
    *,
    grant_target_schema: str = "",
    grant_roles: tuple[str, ...] = (),
) -> tuple[str, str, str | None, str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_database(), current_user, current_schema(), current_setting('search_path'),"
            "inet_server_addr()::text, current_setting('port')"
        )
        row = cur.fetchone()
        if not row:
            return ("", "", None, "")
        database, user, current, search_path, address, port = row
        endpoint = address if address is not None else conn.info.host
        if (
            grant_target_schema
            and current != grant_target_schema
            and grant_roles
            and user in grant_roles
        ):
            candidates = _parse_search_path(search_path, user)
            if grant_target_schema in candidates:
                cur.execute(
                    "SELECT nspname, pg_catalog.has_schema_privilege(oid, 'USAGE') "
                    "FROM pg_catalog.pg_namespace WHERE nspname = ANY(%s)",
                    (candidates,),
                )
                accessible = {
                    str(item[0]) for item in cur.fetchall()
                    if item[1] or str(item[0]) == grant_target_schema
                }
                resolved = next((name for name in candidates if name in accessible), "")
                return (database, resolved, endpoint, port)
        return (database, current or "", endpoint, port)


def validate_sql_role_targets(config):
    """Check the SQL target shared by the application, worker and optional owner."""
    from contextlib import closing

    from fs.sql_adapter.dialect import infer_sql_driver_for_dialect_or_dsn

    app = config.sql_connection_string
    worker = config.sql_worker_connection_string
    owner = config.sql_schema_connection_string
    if not app:
        raise ValueError("an independent SQL worker requires storage.connection_string")
    driver = infer_sql_driver_for_dialect_or_dsn(config.sql_dialect, app)
    roles = tuple(filter(None, (driver.parse_dsn(dsn).get("user") for dsn in (app, worker)))) if owner else ()

    def target(dsn, owner_schema=""):
        with closing(driver.connect(dsn, connect_timeout=5)) as conn:
            if driver.name == "pymysql":
                with conn.cursor() as cur:
                    cur.execute("SELECT DATABASE(), DATABASE(), @@server_uuid, @@port")
                    return cur.fetchone()
            return sql_database_target(conn, grant_target_schema=owner_schema, grant_roles=roles)

    expected = target(owner or app)
    runtime = (app, worker) if owner else (worker,)
    if not expected[1] or any(target(dsn, expected[1]) != expected for dsn in runtime):
        raise ValueError("SQL application, worker and owner must resolve to the same database and schema")
