# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import os
from typing import Any

import pandas as pd
import pytest
from pytest import MonkeyPatch

from auto_ontology.connectors.connection_string_factory import build_connection_string
from auto_ontology.connectors.registry import create_connector
from auto_ontology.connectors.tsql import TSQLDatabase, _parse_connection_string


def _connection_string(password: str = "secret") -> str:
    return f"mssql://user:{password}@localhost:1433/beaver"


def test_parse_connection_string() -> None:
    kwargs = _parse_connection_string(
        "mssql://user%40domain:secret%2Fvalue@example.com:1434/beaver%20db"
    )

    assert kwargs == {
        "host": "example.com",
        "port": 1434,
        "user": "user@domain",
        "password": "secret/value",
        "database": "beaver db",
        "authentication": "sql",
    }


def test_parse_connection_string_defaults_port() -> None:
    kwargs = _parse_connection_string("mssql://user:secret@example.com/beaver")

    assert kwargs["port"] == 1433


def test_parse_connection_string_aad_sp_requires_tenant_id() -> None:
    with pytest.raises(ValueError, match="tenant_id"):
        _parse_connection_string(
            "mssql://client_id:client_secret@example.com/beaver?authentication=aad_sp"
        )


def test_parse_connection_string_aad_sp_combines_client_id_and_tenant() -> None:
    kwargs = _parse_connection_string(
        "mssql://client_id:client_secret@example.com/beaver"
        "?authentication=aad_sp&tenant_id=tenant"
    )

    assert kwargs["user"] == "client_id@tenant"
    assert kwargs["authentication"] == "aad_sp"


def test_parse_connection_string_rejects_unknown_authentication() -> None:
    with pytest.raises(ValueError, match="Unsupported authentication mode"):
        _parse_connection_string(
            "mssql://user:secret@example.com/beaver?authentication=bogus"
        )


def test_build_connection_string_sql_auth() -> None:
    connection_string = build_connection_string(
        {
            "type": "mssql",
            "host": "myserver.database.windows.net",
            "user": "user@domain",
            "password": "secret/value",
            "database": "beaver db",
        }
    )

    assert connection_string == (
        "mssql://user%40domain:secret%2Fvalue@"
        "myserver.database.windows.net:1433/beaver%20db"
    )


def test_build_connection_string_aad_sp_auth() -> None:
    connection_string = build_connection_string(
        {
            "type": "mssql",
            "host": "myworkspace-ondemand.sql.azuresynapse.net",
            "user": "client-id",
            "password": "client-secret",
            "tenant_id": "tenant-id",
            "database": "mydb",
            "authentication": "aad_sp",
        }
    )

    assert connection_string == (
        "mssql://client-id:client-secret@"
        "myworkspace-ondemand.sql.azuresynapse.net:1433/mydb"
        "?authentication=aad_sp&tenant_id=tenant-id"
    )


def test_registry_creates_tsql_connector(monkeypatch: MonkeyPatch) -> None:
    connections: list[Connection] = []

    def connect(odbc_string: str, timeout: int) -> "Connection":
        connection = Connection(odbc_string=odbc_string)
        connections.append(connection)
        return connection

    monkeypatch.setattr("auto_ontology.connectors.tsql.pyodbc.connect", connect)

    database = create_connector(_connection_string())

    assert isinstance(database, TSQLDatabase)
    assert database.dialect == "tsql"
    assert database.database_name == "beaver"
    assert connections[0].closed
    assert "beaver" in connections[0].odbc_string


def test_execute_returns_dataframe_and_closes_connection(
    monkeypatch: MonkeyPatch,
) -> None:
    connections: list[Connection] = []

    def connect(odbc_string: str, timeout: int) -> "Connection":
        connection = Connection(odbc_string=odbc_string)
        connections.append(connection)
        return connection

    monkeypatch.setattr("auto_ontology.connectors.tsql.pyodbc.connect", connect)
    database = TSQLDatabase(_connection_string())

    result = database.execute("SELECT ? AS value", [1])

    assert result.to_dict(orient="records") == [{"value": 1}]
    assert connections[1].cursor_instance.executed == ("SELECT ? AS value", [1])
    assert connections[1].closed


def test_execute_preserves_duplicate_column_values(
    monkeypatch: MonkeyPatch,
) -> None:
    def connect(odbc_string: str, timeout: int) -> "Connection":
        connection = Connection(odbc_string=odbc_string)
        connection.cursor_instance.description = [
            ("id",),
            ("id",),
            ("name",),
            ("name",),
        ]
        connection.cursor_instance.rows = [(1, 100, "Ada", "first order")]
        return connection

    monkeypatch.setattr("auto_ontology.connectors.tsql.pyodbc.connect", connect)
    database = TSQLDatabase(_connection_string())

    result = database.execute(
        "SELECT c.id, o.id, c.name, o.name "
        "FROM customers c JOIN orders o ON o.customer_id = c.id"
    )

    assert list(result.columns) == ["id", "id", "name", "name"]
    assert result.values.tolist() == [[1, 100, "Ada", "first order"]]


def _live_connection() -> dict[str, Any]:
    # Opt in explicitly so pytest never dials a real server just because
    # MSSQL_* happens to be exported in the shell.
    if os.environ.get("AUTO_ONTOLOGY_LIVE_MSSQL") != "1":
        pytest.skip("Set AUTO_ONTOLOGY_LIVE_MSSQL=1 to run the live T-SQL test")

    environment_fields = {
        "host": "MSSQL_HOST",
        "user": "MSSQL_USER",
        "password": "MSSQL_PASSWORD",
        "database": "MSSQL_DATABASE",
    }
    missing = [
        environment_name
        for environment_name in environment_fields.values()
        if not os.environ.get(environment_name)
    ]
    if missing:
        pytest.skip("Live T-SQL credentials are not configured: " + ", ".join(missing))

    connection: dict[str, Any] = {
        "type": "mssql",
        **{
            field: os.environ[environment_name]
            for field, environment_name in environment_fields.items()
        },
    }
    port = os.environ.get("MSSQL_PORT")
    if port:
        connection["port"] = port
    if os.environ.get("MSSQL_AUTH") == "aad_sp":
        connection["authentication"] = "aad_sp"
        connection["tenant_id"] = os.environ["MSSQL_TENANT_ID"]
    return connection


def test_live_tsql_connector_end_to_end() -> None:
    connection = _live_connection()
    database = create_connector(build_connection_string(connection))

    try:
        assert isinstance(database, TSQLDatabase)
        assert database.dialect == "tsql"
        assert database.database_name == connection["database"]

        database.ping()
        assert database.execute("SELECT 1 AS value").iloc[0]["value"] == 1
        assert database.execute("SELECT ? AS value", ["x"]).iloc[0]["value"] == "x"

        metadata_frames = [
            database.get_tables(),
            database.get_columns(),
            database.get_views(),
            database.get_pks(),
            database.get_fks(),
            database.get_queries(),
        ]
        assert all(isinstance(frame, pd.DataFrame) for frame in metadata_frames)

        tables = database.get_tables()
        assert not tables.empty
        assert set(tables.columns) == {"table_schema", "table_name", "table_type"}
        assert set(tables["table_type"]) <= {"base table", "view"}

        columns = database.get_columns()
        assert not columns.empty
        assert set(columns["table_name"]) <= set(tables["table_name"])
        assert {type(v) for v in columns["is_nullable"]} <= {bool}
    finally:
        database.close()


class Cursor:
    description = [("value",)]
    rows: list[tuple[Any, ...]] = [(1,)]
    executed: tuple[str, list[Any] | None] | None = None
    closed = False

    def execute(self, statement: str, parameters: list[Any] | None = None) -> None:
        self.executed = (statement, parameters)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return self.rows

    def close(self) -> None:
        self.closed = True


class Connection:
    def __init__(self, odbc_string: str = "") -> None:
        self.odbc_string = odbc_string
        self.cursor_instance = Cursor()
        self.timeout = 0
        self.closed = False

    def cursor(self) -> Cursor:
        return self.cursor_instance

    def close(self) -> None:
        self.closed = True
