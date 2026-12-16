from types import SimpleNamespace

import pytest

from providers.lexical_index import factory, register_lexical_provider


def _config(provider="opengauss_native", options=None):
    return SimpleNamespace(
        retrieval_lexical_provider=provider,
        retrieval_lexical_options=options or {},
        sql_connection_string="host=sql dbname=ogmemory",
        opengauss_connection_string="host=gauss dbname=ogmemory",
    )


def test_factory_routes_open_gauss_connection_and_options(monkeypatch):
    constructed = {}

    class FakeOpenGaussLexicalIndex:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

    import providers.lexical_index.native_sql_index as native

    monkeypatch.setattr(native, "OpenGaussLexicalIndex", FakeOpenGaussLexicalIndex)
    factory.create_lexical_index(
        _config(
            options={
                "table_name": "lexical_custom",
                "bm25_topk": 25,
                "max_query_chars": 4096,
            }
        )
    )

    assert constructed["connection_string"] == "host=gauss dbname=ogmemory"
    assert constructed["table_name"] == "lexical_custom"
    assert constructed["bm25_topk"] == 25
    assert constructed["max_query_chars"] == 4096


def test_factory_allows_explicit_lexical_connection(monkeypatch):
    constructed = {}

    class FakeOpenGaussLexicalIndex:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

    import providers.lexical_index.native_sql_index as native

    monkeypatch.setattr(native, "OpenGaussLexicalIndex", FakeOpenGaussLexicalIndex)
    factory.create_lexical_index(
        _config(options={"connection_string": "host=override dbname=ogmemory"})
    )

    assert constructed["connection_string"] == "host=override dbname=ogmemory"


def test_factory_falls_back_to_sql_connection(monkeypatch):
    constructed = {}

    class FakeOpenGaussLexicalIndex:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

    import providers.lexical_index.native_sql_index as native

    monkeypatch.setattr(native, "OpenGaussLexicalIndex", FakeOpenGaussLexicalIndex)
    config = _config()
    config.opengauss_connection_string = None
    factory.create_lexical_index(config)

    assert constructed["connection_string"] == "host=sql dbname=ogmemory"


def test_factory_rejects_unrelated_provider():
    with pytest.raises(
        ValueError,
        match="unsupported lexical provider 'memory'; available providers: opengauss_native, sqlite_fts",
    ):
        factory.create_lexical_index(_config(provider="memory"))


def test_factory_creates_shared_sqlite_projection(tmp_path):
    config = _config(provider="sqlite_fts", options={"path": str(tmp_path / "index.db")})
    projection = factory.create_lexical_index(config)
    assert projection.health() == {"provider": "sqlite_fts", "available": True, "records": 0}
    assert projection.close()


def test_factory_rejects_unknown_options():
    with pytest.raises(ValueError, match="unknown openGauss lexical provider options"):
        factory.create_lexical_index(_config(options={"typo": True}))


def test_factory_normalizes_provider_name(monkeypatch):
    constructed = {}

    class FakeOpenGaussLexicalIndex:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

    import providers.lexical_index.native_sql_index as native

    monkeypatch.setattr(native, "OpenGaussLexicalIndex", FakeOpenGaussLexicalIndex)
    factory.create_lexical_index(_config(provider=" OpenGauss_Native "))

    assert constructed["provider_name"] == "opengauss_native"


def test_register_lexical_provider_routes_config(monkeypatch):
    monkeypatch.setattr(factory, "_PROVIDERS", dict(factory._PROVIDERS))
    received = []
    sentinel = object()

    def create_custom(config):
        received.append(config)
        return sentinel

    config = _config(provider=" Custom ")
    register_lexical_provider("custom", create_custom)

    assert factory.create_lexical_index(config) is sentinel
    assert received == [config]


def test_register_lexical_provider_rejects_duplicate(monkeypatch):
    monkeypatch.setattr(factory, "_PROVIDERS", dict(factory._PROVIDERS))

    with pytest.raises(ValueError, match="already registered"):
        factory.register_lexical_provider(" OPENGAUSS_NATIVE ", lambda config: None)


def test_register_lexical_provider_rejects_empty_name():
    with pytest.raises(ValueError, match="name must not be empty"):
        factory.register_lexical_provider("  ", lambda config: None)


def test_register_lexical_provider_rejects_non_callable():
    with pytest.raises(TypeError, match="factory must be callable"):
        factory.register_lexical_provider("broken", None)


@pytest.mark.parametrize("lexical_dsn", [
    "host=db dbname=lex user=ogmem_app options='-c search_path=main_ns,public'",
    "host=db dbname=main user=ogmem_app options='-c search_path=lex_ns,public'",
])
def test_factory_rejects_main_schema_connection_when_lexical_target_differs(lexical_dsn):
    cfg = SimpleNamespace(
        retrieval_lexical_provider="opengauss_native",
        sql_schema_connection_string="host=db dbname=main user=ogmem_owner options='-c search_path=main_ns,public'",
        retrieval_lexical_options={"connection_string": lexical_dsn},
        tenancy_enforce_db_isolation=True,
    )
    with pytest.raises(ValueError, match="schema_connection_string"):
        factory.create_lexical_index(cfg)


@pytest.fixture
def lexical_constructor_args(monkeypatch):
    import providers.lexical_index.native_sql_index as native

    constructed = {}
    def capture(**kwargs):
        constructed.update(kwargs)

    monkeypatch.setattr(native, "OpenGaussLexicalIndex", capture)
    return constructed


def test_factory_accepts_matching_explicit_lexical_schema_connection(lexical_constructor_args):
    cfg = SimpleNamespace(
        retrieval_lexical_provider="opengauss_native",
        retrieval_lexical_options={
            "connection_string": "host=db dbname=lex user=ogmem_app options='-c search_path=lex_ns,public'",
            "schema_connection_string": "host=db dbname=lex user=ogmem_owner options='-c \"search_path=lex_ns, public\"'",
        },
        sql_connection_string="host=db dbname=main user=ogmem_app",
        sql_schema_connection_string="host=db dbname=main user=ogmem_owner",
        sql_worker_connection_string="host=db dbname=main user=ogmem_worker",
        tenancy_enforce_db_isolation=True,
    )
    factory.create_lexical_index(cfg)
    assert lexical_constructor_args["connection_string"].startswith("host=db dbname=lex user=ogmem_app")
    assert lexical_constructor_args["schema_connection_string"].startswith("host=db dbname=lex user=ogmem_owner")
    assert lexical_constructor_args["schema_grant_roles"] == ("ogmem_app", "ogmem_worker")


@pytest.mark.parametrize(("schema_dsn", "message"), [
    ("host=db dbname=other user=ogmem_owner", "same database and schema"),
    ("host=db dbname=lex user=ogmem_app", "distinct explicit SQL users"),
])
def test_factory_rejects_mismatched_or_same_role_explicit_lexical_schema_connection(schema_dsn, message):
    cfg = SimpleNamespace(
        retrieval_lexical_provider="opengauss_native",
        retrieval_lexical_options={
            "connection_string": "host=db dbname=lex user=ogmem_app",
            "schema_connection_string": schema_dsn,
        },
        tenancy_enforce_db_isolation=True,
    )
    with pytest.raises(ValueError, match=message):
        factory.create_lexical_index(cfg)


def test_factory_inherits_main_schema_connection_when_target_matches(lexical_constructor_args):
    cfg = SimpleNamespace(
        retrieval_lexical_provider="opengauss_native",
        retrieval_lexical_options={"table_name": "scene_lexical_v1"},
        sql_connection_string="host=db dbname=main user=ogmem_app options='-c search_path=app_ns,public'",
        sql_schema_connection_string="host=db dbname=main user=ogmem_owner options='-c search_path=app_ns,public'",
        sql_worker_connection_string="host=db dbname=main user=ogmem_worker options='-c search_path=app_ns,public'",
        tenancy_enforce_db_isolation=True,
    )
    factory.create_lexical_index(cfg)
    assert lexical_constructor_args["schema_connection_string"] == cfg.sql_schema_connection_string
    assert lexical_constructor_args["schema_grant_roles"] == ("ogmem_app", "ogmem_worker")


def test_sql_lexical_parse_search_path_expands_dollar_user_and_borrow_skips_scope(monkeypatch):
    from unittest.mock import Mock
    from core.tenant_scope import DBTenantScope, tenant_scope
    from providers.lexical_index.sql_index import SQLNativeProjectionStore

    from fs.sql_adapter.resource_identity import _parse_search_path as parse
    assert parse('"$user",public', "ogmem_owner") == ["ogmem_owner", "public"]
    assert parse('"$user", public', "ogmem_app") == ["ogmem_app", "public"]
    assert parse('Lex_NS, "MixedCase"', "ogmem_app") == ["lex_ns", "MixedCase"]

    store = SQLNativeProjectionStore.__new__(SQLNativeProjectionStore)
    store._closed = False
    store._closing = False
    store._enforce_db_isolation = False
    conn = Mock()
    store._shared_pool = Mock(get_connection=Mock(return_value=conn))
    bind_scope = Mock()
    monkeypatch.setattr("providers.lexical_index.sql_index.PoolAdapterMixin.bind_scope", bind_scope)
    with tenant_scope(DBTenantScope("acct-a", "strict", ("user:alice",), user_id="alice")):
        assert store._borrow_unscoped() is conn
        bind_scope.assert_not_called()
        assert store._borrow() is conn
        bind_scope.assert_called_once()


def test_connection_target_respects_current_schema_and_usage_privileges():
    from unittest.mock import MagicMock
    from providers.lexical_index.sql_index import SQLNativeProjectionStore

    store = SQLNativeProjectionStore.__new__(SQLNativeProjectionStore)

    def _conn(first_row, nsp_rows=(), *, address="127.0.0.1"):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = (*first_row, address, "5432")
        cur.fetchall.return_value = nsp_rows
        return conn, cur

    conn_same, cur_same = _conn(("lexdb", "ogmem_app", "shared_lex", "hidden_ns,shared_lex"))
    assert store._connection_target(
        conn_same, grant_target_schema="shared_lex", grant_roles=("ogmem_app",),
    ) == ("lexdb", "shared_lex")
    assert cur_same.execute.call_count == 1

    conn_boot, _ = _conn(("lexdb", "ogmem_app", "public", "hidden_ns,bootstrap_lex,public"),
                        nsp_rows=[("hidden_ns", False), ("bootstrap_lex", False), ("public", True)])
    assert store._connection_target(
        conn_boot, grant_target_schema="bootstrap_lex", grant_roles=("ogmem_app",),
    ) == ("lexdb", "bootstrap_lex")

    conn_shadow, _ = _conn(("lexdb", "ogmem_app", "other_ns", "other_ns,bootstrap_lex"),
                          nsp_rows=[("other_ns", True), ("bootstrap_lex", False)])
    assert store._connection_target(
        conn_shadow, grant_target_schema="bootstrap_lex", grant_roles=("ogmem_app",),
    ) == ("lexdb", "other_ns")

    from fs.sql_adapter.resource_identity import sql_database_target

    local, _ = _conn(("memory", "ogmem_app", "shared", "shared,public"), address=None)
    local.info.host = "/run/ogmemory"
    assert sql_database_target(local) == ("memory", "shared", "/run/ogmemory", "5432")
