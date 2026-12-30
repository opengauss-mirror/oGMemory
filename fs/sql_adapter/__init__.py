# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# oGMemory is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#          http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

"""Dialect-aware SQL-backed ContextFS implementation."""

from .dialect import (
    MYSQL,
    OPENGAUSS,
    POSTGRESQL,
    DialectCapabilities,
    SQLDialect,
    infer_sql_dialect_from_dsn,
    normalize_sql_dialect,
    register_sql_dialect,
    resolve_sql_dialect,
)
from .driver import SQLDriver, get_sql_driver
from .pool import SharedConnectionPool
from .sql_context_fs import SQLContextFS, parse_uri

__all__ = ["DialectCapabilities", "MYSQL", "OPENGAUSS", "POSTGRESQL", "SQLContextFS", "SQLDialect", "SQLDriver", "SharedConnectionPool", "get_sql_driver", "infer_sql_dialect_from_dsn", "normalize_sql_dialect", "parse_uri", "register_sql_dialect", "resolve_sql_dialect"]
