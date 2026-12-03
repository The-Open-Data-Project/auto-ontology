# SPDX-FileCopyrightText: Copyright (c) 2024-2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import TYPE_CHECKING

from auto_ontology.connectors.base import SQLDatabase
from auto_ontology.connectors.registry import (
    get_connectors,
    invalidate_connectors_cache,
)

if TYPE_CHECKING:
    from auto_ontology.connectors.bigquery import BigQueryDatabase
    from auto_ontology.connectors.clickhouse import ClickHouseDatabase
    from auto_ontology.connectors.databricks import DatabricksDatabase
    from auto_ontology.connectors.duckdb import DuckDBDatabase
    from auto_ontology.connectors.heavydb import HeavyDBDatabase
    from auto_ontology.connectors.kyuubi import KyuubiDatabase
    from auto_ontology.connectors.mysql import MySQLDatabase
    from auto_ontology.connectors.postgres import PostgresDatabase
    from auto_ontology.connectors.snowflake import SnowflakeDatabase
    from auto_ontology.connectors.sqlite import SQLiteDatabase
    from auto_ontology.connectors.trino import TrinoDatabase
    from auto_ontology.connectors.tsql import TSQLDatabase

__all__ = [
    "SQLDatabase",
    "BigQueryDatabase",
    "ClickHouseDatabase",
    "DatabricksDatabase",
    "DuckDBDatabase",
    "HeavyDBDatabase",
    "KyuubiDatabase",
    "MySQLDatabase",
    "PostgresDatabase",
    "SnowflakeDatabase",
    "SQLiteDatabase",
    "TrinoDatabase",
    "TSQLDatabase",
    "get_connectors",
    "invalidate_connectors_cache",
]

# Each connector class below lives in a module that imports its own
# third-party driver at module level (mysql.connector, snowflake.connector,
# databricks.sql, ...), and some of those drivers mutate process-global state
# on import in ways that break *other* drivers loaded into the same process --
# importing mysql-connector-python has been observed to corrupt OpenSSL's
# default certificate-chain validation for every pyodbc/msodbcsql18 connection
# opened afterwards, even in code that never touches mysql.connector. Prior to
# this, importing this package (which happens just by importing any single
# connector submodule, since Python always initializes the parent package
# first) eagerly imported every connector module and thus every one of these
# drivers, regardless of which connector type was actually in use.
#
# PEP 562 module __getattr__ makes `from auto_ontology.connectors import
# MySQLDatabase` keep working without importing `mysql.py` (and therefore
# mysql.connector) until that name is actually accessed.
_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    "BigQueryDatabase": ("auto_ontology.connectors.bigquery", "BigQueryDatabase"),
    "ClickHouseDatabase": (
        "auto_ontology.connectors.clickhouse",
        "ClickHouseDatabase",
    ),
    "DatabricksDatabase": (
        "auto_ontology.connectors.databricks",
        "DatabricksDatabase",
    ),
    "DuckDBDatabase": ("auto_ontology.connectors.duckdb", "DuckDBDatabase"),
    "HeavyDBDatabase": ("auto_ontology.connectors.heavydb", "HeavyDBDatabase"),
    "KyuubiDatabase": ("auto_ontology.connectors.kyuubi", "KyuubiDatabase"),
    "MySQLDatabase": ("auto_ontology.connectors.mysql", "MySQLDatabase"),
    "PostgresDatabase": ("auto_ontology.connectors.postgres", "PostgresDatabase"),
    "SnowflakeDatabase": ("auto_ontology.connectors.snowflake", "SnowflakeDatabase"),
    "SQLiteDatabase": ("auto_ontology.connectors.sqlite", "SQLiteDatabase"),
    "TrinoDatabase": ("auto_ontology.connectors.trino", "TrinoDatabase"),
    "TSQLDatabase": ("auto_ontology.connectors.tsql", "TSQLDatabase"),
}


def __getattr__(name: str):
    spec = _LAZY_ATTRS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, class_name = spec
    import importlib

    module = importlib.import_module(module_name)
    value = getattr(module, class_name)
    globals()[name] = value
    return value
