from types import SimpleNamespace

import pytest

from providers.vector_index import factory, register_vector_provider


def _config(provider="memory"):
    return SimpleNamespace(
        vector_db_type=provider,
        opengauss_connection_string="postgres://db",
        opengauss_dimension=16,
        opengauss_table_name="vectors",
        opengauss_pool_size=9,
        chroma_collection_name="memories",
        chroma_persist_directory=".vectors",
        embedding_dimension=32,
    )


def test_factory_builds_memory_provider():
    index = factory.create_vector_index(_config())

    assert index._dimension == 16


def test_factory_builds_opengauss_provider(monkeypatch):
    constructed = {}

    class FakeOpenGaussVectorIndex:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

    import providers.vector_index.opengauss_index as opengauss

    monkeypatch.setattr(opengauss, "OpenGaussVectorIndex", FakeOpenGaussVectorIndex)
    factory.create_vector_index(_config("opengauss"))

    assert constructed == {
        "connection_string": "postgres://db",
        "dimension": 16,
        "table_name": "vectors",
        "pool_size": 9,
        "dialect": None,
        "schema_connection_string": None,
        "enforce_db_isolation": False,
    }


def test_factory_requires_opengauss_connection():
    config = _config("opengauss")
    config.opengauss_connection_string = None

    with pytest.raises(ValueError, match="OPENGAUSS_CONNECTION_STRING"):
        factory.create_vector_index(config)


def test_factory_builds_chroma_provider(monkeypatch):
    constructed = {}

    class FakeChromaVectorIndex:
        def __init__(self, **kwargs):
            constructed.update(kwargs)

    import providers.vector_index.chroma_index as chroma

    monkeypatch.setattr(chroma, "ChromaVectorIndex", FakeChromaVectorIndex)
    factory.create_vector_index(_config(" ChRoMa "))

    assert constructed == {
        "collection_name": "memories",
        "persist_directory": ".vectors",
        "dimension": 32,
    }


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({}, 1024),
        ({"embedding_dimension": 384}, 384),
        ({"opengauss_dimension": 768}, 768),
        ({"embedding_dimension": 128, "opengauss_dimension": 128}, 128),
    ],
)
def test_faiss_index_accepts_configured_embedder_output(monkeypatch, kwargs, expected):
    from providers.config import ProviderConfig

    monkeypatch.setattr(
        "providers.vector_index.faiss_index.FaissVectorIndex",
        lambda **config: config["dimension"],
    )
    config = ProviderConfig(vector_db_type=" FAISS ", **kwargs)
    vector = config.create_embedder().embed_texts(["hello"])[0]
    assert len(vector) == config.create_vector_index() == expected
    assert config.to_ogmem_config().opengauss_dimension == expected


@pytest.mark.parametrize("legacy, current", [(1024, 384), (384, 1024), (384, 768)])
def test_faiss_rejects_conflicting_explicit_dimensions(legacy, current):
    from providers.config import ProviderConfig

    with pytest.raises(ValueError, match="opengauss_dimension.*embedding_dimension"):
        ProviderConfig(
            vector_db_type="faiss", opengauss_dimension=legacy, embedding_dimension=current
        )


def test_other_backends_keep_independent_dimension_defaults():
    from providers.config import ProviderConfig

    config = ProviderConfig(vector_db_type="memory", opengauss_dimension=8)
    assert config.embedding_dimension == 1024
    assert config.create_vector_index()._dimension == 8


def test_register_vector_provider_routes_config(monkeypatch):
    monkeypatch.setattr(factory, "_PROVIDERS", dict(factory._PROVIDERS))
    received = []
    sentinel = object()

    def create_custom(config):
        received.append(config)
        return sentinel

    config = _config(" Custom ")
    register_vector_provider("custom", create_custom)

    assert factory.create_vector_index(config) is sentinel
    assert received == [config]


def test_register_vector_provider_rejects_duplicate(monkeypatch):
    monkeypatch.setattr(factory, "_PROVIDERS", dict(factory._PROVIDERS))

    with pytest.raises(ValueError, match="already registered"):
        register_vector_provider(" MEMORY ", lambda config: None)


def test_register_vector_provider_rejects_empty_name():
    with pytest.raises(ValueError, match="name must not be empty"):
        register_vector_provider("  ", lambda config: None)


def test_register_vector_provider_rejects_non_callable():
    with pytest.raises(TypeError, match="factory must be callable"):
        register_vector_provider("broken", None)


def test_factory_rejects_unknown_provider():
    with pytest.raises(
        ValueError,
        match=(
            "Unknown vector_db_type: 'missing'; available providers: "
            "chroma, faiss, memory, milvus, opengauss"
        ),
    ):
        factory.create_vector_index(_config("missing"))


@pytest.mark.parametrize(
    "provider,class_name",
    [
        ("chroma", "ChromaVectorIndex"),
        ("faiss", "FaissVectorIndex"),
        ("milvus", "MilvusVectorIndex"),
    ],
)
def test_yaml_type_selects_backend_through_shared_factory(
    tmp_path, monkeypatch, provider, class_name
):
    from unittest.mock import MagicMock

    from providers.unified_config import OgMemConfig

    monkeypatch.setenv("VECTOR_DB_TYPE", "opengauss")
    monkeypatch.setenv("FAISS_PERSIST_DIR", str(tmp_path / "faiss"))
    path = tmp_path / "ogmem.yaml"
    path.write_text(
        f"vector_db:\n  type: {provider}\n  dimension: 3\n"
        "  milvus_uri: http://vectors:19530\n  milvus_collection: memories\n"
    )
    constructor = MagicMock()
    monkeypatch.setattr(f"providers.vector_index.{provider}_index.{class_name}", constructor)
    config = OgMemConfig.load(str(path))
    assert config.vector_db_type == provider  # Explicit YAML wins over environment.
    provider_config = config.to_provider_config()
    assert provider_config.create_vector_index() is constructor.return_value
    assert constructor.call_args.kwargs["dimension"] == 3
    if provider == "faiss":
        assert constructor.call_args.kwargs["persist_directory"] == str(tmp_path / "faiss")
        assert provider_config.opengauss_dimension == provider_config.embedding_dimension == 3
    if provider == "milvus":
        assert constructor.call_args.kwargs["uri"] == "http://vectors:19530"
        assert constructor.call_args.kwargs["collection_name"] == "memories"
