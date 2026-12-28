"""Knowledge-base and document policies shared by resource schema initialization."""


def resource_policy_sql(dialect: str) -> str:
    def setting(name):
        suffix = "" if dialect == "opengauss" else ", true"
        return f"current_setting('app.{name}'{suffix})"

    worker = f"{setting('scope_mode')} = 'system_worker'"
    admin = f"{setting('scope_mode')} IN ('tenant_admin', 'system_worker')"

    def account(table):
        return f"{table}.account_id = {setting('account_id')}"

    def user(table):
        return f"{table}.user_id = {setting('user_id')} AND {table}.user_generation = {setting('user_generation')}"

    def owner(table):
        return (f"{table}.visibility = 'private' AND {table}.owner_user_id = {setting('user_id')} "
                f"AND {table}.owner_user_generation = {setting('user_generation')}")

    grant = ("EXISTS (SELECT 1 FROM knowledge_base_members m WHERE "
             "m.account_id = knowledge_bases.account_id "
             "AND m.knowledge_base_id = knowledge_bases.knowledge_base_id "
             f"AND {user('m')})")
    kb_read = f"{account('knowledge_bases')} AND ({worker} OR ({owner('knowledge_bases')}) OR (knowledge_bases.visibility = 'shared' AND ({admin} OR {grant})))"
    kb_write = f"{account('knowledge_bases')} AND ({worker} OR ({owner('knowledge_bases')}) OR (knowledge_bases.visibility = 'shared' AND {admin}))"
    policies = {
        "knowledge_bases": (kb_read, kb_write),
        "knowledge_base_members": (f"{account('knowledge_base_members')} AND ({admin} OR ({user('knowledge_base_members')}))",
                                   f"{account('knowledge_base_members')} AND {admin}"),
    }
    for table in ("document_resource_bindings", "document_resource_pending_uploads"):
        base = ("EXISTS (SELECT 1 FROM knowledge_bases kb "
                f"WHERE kb.account_id = {table}.account_id "
                f"AND kb.knowledge_base_id = {table}.knowledge_base_id")
        write = (f"({owner('kb')}) "
                 f"OR (kb.visibility = 'shared' AND ({admin} OR EXISTS ("
                 "SELECT 1 FROM knowledge_base_members m WHERE m.account_id = kb.account_id "
                 "AND m.knowledge_base_id = kb.knowledge_base_id "
                 f"AND {user('m')} AND m.permission = 'write')))" )
        policies[table] = (
            f"{account(table)} AND ({worker} OR {base}))",
            f"{account(table)} AND ({worker} OR {base} AND ({write})))",
        )
    statements = []
    for table, (read, write) in policies.items():
        statements += [f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;",
                       f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;"]
        for operation, expression in (("SELECT", read), ("INSERT", write), ("UPDATE", write), ("DELETE", write)):
            if dialect == "opengauss" and table == "knowledge_bases" and operation == "UPDATE":
                expression = read
            policy = f"{table}_{operation.lower()}"
            statements.append(f"DROP POLICY IF EXISTS {policy} ON {table};")
            clause = "" if operation == "INSERT" else f" USING ({expression})"
            if operation in {"INSERT", "UPDATE"} and dialect != "opengauss":
                clause += f" WITH CHECK ({expression})"
            if operation == "INSERT" and dialect == "opengauss":
                continue
            statements.append(f"CREATE POLICY {policy} ON {table} FOR {operation}{clause};")
        if dialect == "opengauss":
            new_expression = write.replace(f"{table}.", "NEW.")
            old_guard = ""
            if table == "knowledge_bases":
                old_expression = write.replace(f"{table}.", "OLD.")
                old_guard = f"""
    IF TG_OP = 'UPDATE' AND NOT COALESCE(({old_expression}), FALSE) THEN
        RAISE EXCEPTION 'resource scope access denied' USING ERRCODE = '42501';
    END IF;
"""
            function = f"{table}_resource_write_guard"
            statements.append(f"""
CREATE OR REPLACE FUNCTION {function}() RETURNS trigger AS $$
BEGIN
{old_guard}
    IF NOT COALESCE(({new_expression}), FALSE) THEN
        RAISE EXCEPTION 'resource scope access denied' USING ERRCODE = '42501';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS {function} ON {table};
CREATE TRIGGER {function} BEFORE INSERT OR UPDATE ON {table}
    FOR EACH ROW EXECUTE PROCEDURE {function}();
""")
    return "\n".join(statements)
