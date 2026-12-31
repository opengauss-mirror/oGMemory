# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Construction and registration for vector providers."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from threading import RLock
from typing import Any

from core.connection_locator import endpoint_locator, sql_locator
from core.errors import WriteRejectedBeforePersistenceError
from core.interfaces import VectorIndex

VectorFactory = Callable[[Any], VectorIndex]
MigrationBinding = Callable[[Any], dict]

_PROVIDERS: dict[str, tuple[VectorFactory, MigrationBinding | None]] = {}
_PROVIDER_LOCK = RLock()


class VectorProviderConfigurationError(ValueError, WriteRejectedBeforePersistenceError):
    """Vector configuration rejected before constructing a provider."""


def canonical_vector_name(name: str | None) -> str | None:
    return name.strip().casefold() if name is not None else None


def _normalize_provider_name(name: str) -> str:
    key = canonical_vector_name(name)
    if not key:
        raise VectorProviderConfigurationError("vector provider name must not be empty")
    return key


def register_vector_provider(name: str, provider_factory: VectorFactory, *,
                             migration_binding: MigrationBinding | None = None) -> None:
    """Register construction and, optionally, a credential-free offline migration locator."""

    key = _normalize_provider_name(name)
    if not callable(provider_factory):
        raise TypeError("vector provider factory must be callable")
    if migration_binding is not None and not callable(migration_binding):
        raise TypeError("migration binding must be callable")
    with _PROVIDER_LOCK:
        if key in _PROVIDERS:
            raise ValueError(f"vector provider {key!r} is already registered")
        _PROVIDERS[key] = provider_factory, migration_binding


def _create_memory(config) -> VectorIndex:
    from providers.vector_index.in_memory_index import InMemoryVectorIndex

    return InMemoryVectorIndex(dimension=config.opengauss_dimension)


def _create_opengauss(config) -> VectorIndex:
    if not config.opengauss_connection_string:
        raise VectorProviderConfigurationError(
            "OPENGAUSS_CONNECTION_STRING is required when vector_db_type='opengauss'"
        )

    from providers.vector_index.opengauss_index import OpenGaussVectorIndex

    return OpenGaussVectorIndex(
        connection_string=config.opengauss_connection_string,
        dimension=config.opengauss_dimension,
        table_name=config.opengauss_table_name,
        pool_size=config.opengauss_pool_size,
        dialect=getattr(config, "vector_db_dialect", None),
        schema_connection_string=getattr(config, "sql_schema_connection_string", None),
        enforce_db_isolation=getattr(config, "tenancy_enforce_db_isolation", False),
    )



def _create_chroma(config) -> VectorIndex:
    from providers.vector_index.chroma_index import ChromaVectorIndex

    return ChromaVectorIndex(
        collection_name=config.chroma_collection_name,
        persist_directory=config.chroma_persist_directory,
        dimension=config.embedding_dimension,
    )


def _create_faiss(config) -> VectorIndex:
    from providers.vector_index.faiss_index import FaissVectorIndex

    return FaissVectorIndex(
        persist_directory=config.faiss_persist_directory,
        dimension=config.embedding_dimension,
    )


def _create_milvus(config) -> VectorIndex:
    from providers.vector_index.milvus_index import MilvusVectorIndex

    return MilvusVectorIndex(
        uri=config.milvus_uri,
        token=config.milvus_token,
        collection_name=config.milvus_collection_name,
        dimension=config.embedding_dimension,
        db_name=config.milvus_db_name,
        timeout=config.milvus_timeout,
    )


def vector_migration_binding(name: str | None) -> MigrationBinding | None:
    """Look up a canonical manifest name without creating an SDK client."""
    with _PROVIDER_LOCK:
        entry = _PROVIDERS.get(canonical_vector_name(name))
        return entry[1] if entry else None


def _milvus_binding(cfg):
    return {"milvus": endpoint_locator(cfg.milvus_uri), "milvus_collection_name": cfg.milvus_collection_name,
            "milvus_db_name": cfg.milvus_db_name}


def _sql_binding(cfg):
    return {"vector_sql": sql_locator(cfg.opengauss_connection_string), "vector_db_dialect": cfg.vector_db_dialect,
            "opengauss_table_name": cfg.opengauss_table_name}


def _chroma_binding(cfg):
    return {"chroma_directory": str(Path(cfg.chroma_persist_directory).resolve()),
            "chroma_collection_name": cfg.chroma_collection_name}


def _faiss_binding(cfg):
    return {"faiss_directory": str(Path(cfg.faiss_persist_directory).expanduser().resolve())}


register_vector_provider("faiss", _create_faiss, migration_binding=_faiss_binding)
register_vector_provider("milvus", _create_milvus, migration_binding=_milvus_binding)
register_vector_provider("memory", _create_memory)
register_vector_provider("opengauss", _create_opengauss, migration_binding=_sql_binding)
register_vector_provider("chroma", _create_chroma, migration_binding=_chroma_binding)


def create_vector_index(config) -> VectorIndex:
    """Create the configured vector index."""

    name = _normalize_provider_name(str(config.vector_db_type))
    with _PROVIDER_LOCK:
        entry = _PROVIDERS.get(name)
        if entry is None:
            available = ", ".join(sorted(_PROVIDERS))
            raise VectorProviderConfigurationError(
                f"Unknown vector_db_type: {name!r}; available providers: {available}"
            )
    provider_factory, _ = entry
    return provider_factory(config)
