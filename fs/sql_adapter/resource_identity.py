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
