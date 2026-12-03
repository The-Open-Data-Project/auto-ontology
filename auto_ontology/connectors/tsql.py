# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES.
# All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""T-SQL connector implementing Auto Ontology's SQLDatabase ABC.

One connector covers Azure SQL Database, Azure Synapse Analytics serverless
SQL pools, and Microsoft Fabric Warehouse/Lakehouse SQL endpoints: all three
speak the same T-SQL dialect over the same TDS wire protocol, and differ only
in hostname and which authentication modes they accept.

Driver note
-----------
Unlike every other connector here, ``pyodbc`` is a thin wrapper around a
*system* ODBC driver — "ODBC Driver 18 for SQL Server" must be installed on
the host (see the Dockerfile), not merely pip-installed. ``pip install
pyodbc`` alone gives a client with nothing to drive.
"""

from __future__ import annotations

import time
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

import pandas as pd
import pyodbc

from auto_ontology.catalog.constants import TableTypes
from auto_ontology.connectors.base import SQLDatabase, StatementTimeout

_ODBC_DRIVER = "ODBC Driver 18 for SQL Server"
_DEFAULT_PORT = 1433
_CONNECT_TIMEOUT_S = 10

# pyodbc surfaces a statement cancelled by Connection.timeout and a dropped
# socket through the same exception class, so the cap we set is told apart
# from every other driver error by what the message says, not its type.
_TIMEOUT_MARKERS = ("timeout expired", "query timeout")

_AUTH_MODES = ("sql", "aad_sp")


def _parse_connection_string(connection_string: str) -> dict[str, Any]:
    """Convert an ``mssql://`` URI into keyword args for :func:`_build_odbc_string`.

    Expected shape::

        mssql://USER:PASSWORD@HOST:1433/DATABASE
        mssql://CLIENT_ID:CLIENT_SECRET@HOST/DATABASE?authentication=aad_sp&tenant_id=...

    *authentication* is ``sql`` (default — a SQL login) or ``aad_sp`` (Entra
    ID service principal). Service principal is the mode to reach for
    against Synapse serverless or a Fabric SQL endpoint: both can be
    configured without a SQL login at all, and a service principal is the
    only Entra ID credential type that doesn't need an interactive browser.
    For it, *user*/*password* in the URI carry the app's client ID and
    client secret rather than a database login.
    """
    parsed = urlparse(connection_string)
    if parsed.scheme.split("+", 1)[0].lower() != "mssql":
        raise ValueError(f"Invalid T-SQL connection string: {connection_string!r}")
    if not parsed.hostname:
        raise ValueError("T-SQL connection string is missing a host")
    database = unquote(parsed.path.lstrip("/"))
    if not database:
        raise ValueError("T-SQL connection string is missing a database")

    params = parse_qs(parsed.query)
    authentication = (params.get("authentication") or ["sql"])[0].strip().lower()
    if authentication not in _AUTH_MODES:
        raise ValueError(
            f"Unsupported authentication mode: {authentication!r}; "
            f"expected one of {_AUTH_MODES}"
        )

    user = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if authentication == "aad_sp":
        tenant_id = (params.get("tenant_id") or [""])[0].strip()
        if not tenant_id:
            raise ValueError("authentication=aad_sp requires tenant_id")
        if not user or not password:
            raise ValueError(
                "authentication=aad_sp requires a client ID and client secret "
                "as the URI's username and password"
            )
        # ODBC Driver 18's native ActiveDirectoryServicePrincipal auth reads
        # the application (client) ID out of UID in this form — it is not a
        # database login, so there is no separate field for it.
        user = f"{user}@{tenant_id}"

    return {
        "host": parsed.hostname,
        "port": parsed.port or _DEFAULT_PORT,
        "user": user,
        "password": password,
        "database": database,
        "authentication": authentication,
    }


def _build_odbc_string(connect_kwargs: dict[str, Any]) -> str:
    """Build the connection string :func:`pyodbc.connect` takes.

    ``Encrypt=yes;TrustServerCertificate=no`` is not configurable: every
    target this connector talks to — Azure SQL, Synapse serverless, Fabric —
    is a TLS endpoint with a publicly trusted certificate, so there is no
    legitimate case for accepting an untrusted one.
    """
    parts = [
        f"Driver={{{_ODBC_DRIVER}}}",
        f"Server=tcp:{connect_kwargs['host']},{connect_kwargs['port']}",
        f"Database={connect_kwargs['database']}",
        f"UID={connect_kwargs['user']}",
        f"PWD={connect_kwargs['password']}",
        "Encrypt=yes",
        "TrustServerCertificate=no",
    ]
    if connect_kwargs["authentication"] == "aad_sp":
        parts.append("Authentication=ActiveDirectoryServicePrincipal")
    return ";".join(parts)


def _fetch_frame(cursor: "pyodbc.Cursor") -> pd.DataFrame:
    if cursor.description is None:
        return pd.DataFrame()
    rows = cursor.fetchall()
    columns = [column[0] for column in cursor.description]
    return pd.DataFrame((tuple(row) for row in rows), columns=columns)


class TSQLDatabase(SQLDatabase):
    """Concrete :class:`SQLDatabase` backed by ``pyodbc``, for the T-SQL family.

    Covers Azure SQL Database, Azure Synapse Analytics serverless SQL pools,
    and Microsoft Fabric Warehouse/Lakehouse SQL endpoints with one class:
    all three are driven over the same TDS wire protocol and differ only in
    hostname and accepted authentication modes.
    """

    supports_statement_timeout = True

    def __init__(self, connection_string: str) -> None:
        self._connection_string = connection_string
        self._connect_kwargs = _parse_connection_string(connection_string)
        self._odbc_string = _build_odbc_string(self._connect_kwargs)
        self._database_name = str(self._connect_kwargs["database"])
        self.ping()

    @property
    def dialect(self) -> str:
        """Return this engine's sqlglot dialect name.

        Must be a member of ``sqlglot.dialects.DIALECTS`` — callers pass it
        straight to sqlglot without translation. See ``CONNECTOR_REGISTRY``.
        """
        return "tsql"

    @property
    def database_name(self) -> str:
        return self._database_name

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def execute(
        self,
        sql: str,
        parameters: Optional[list] = None,
        *,
        timeout_s: float | None = None,
    ) -> pd.DataFrame:
        """Run *sql*; with *timeout_s*, pyodbc cancels it after that long.

        ``Connection.timeout`` is a client-side cap pyodbc enforces itself by
        aborting the ODBC call, not a server-side setting — unlike Postgres's
        ``statement_timeout`` it has no session to leak onto, since each call
        opens and closes its own connection.

        Raises:
            StatementTimeout: the cap fired before the statement returned.
        """
        connection = pyodbc.connect(self._odbc_string, timeout=_CONNECT_TIMEOUT_S)
        try:
            if timeout_s is not None:
                connection.timeout = max(1, int(timeout_s))
            cursor = connection.cursor()
            started = time.monotonic()
            try:
                cursor.execute(sql, parameters or [])
                return _fetch_frame(cursor)
            except pyodbc.Error as exc:
                message = str(exc).lower()
                if timeout_s is not None and any(
                    marker in message for marker in _TIMEOUT_MARKERS
                ):
                    raise StatementTimeout.since(timeout_s, started) from exc
                raise
            finally:
                cursor.close()
        finally:
            connection.close()

    # ------------------------------------------------------------------
    # Schema introspection
    # ------------------------------------------------------------------

    def get_tables(self) -> pd.DataFrame:
        """Every table and view in the connected database's user schemas.

        Driven from ``INFORMATION_SCHEMA.TABLES`` rather than ``sys.tables``:
        Synapse serverless and Fabric SQL endpoints support the former over
        both native and ``OPENROWSET``-backed objects, while ``sys.tables``
        only ever lists native tables and would leave serverless objects out.
        """
        view_type = TableTypes.VIEW
        base_table_type = TableTypes.BASE_TABLE
        return self.execute(f"""
            SELECT
                TABLE_SCHEMA AS table_schema,
                TABLE_NAME   AS table_name,
                CASE TABLE_TYPE
                    WHEN 'VIEW' THEN '{view_type}'
                    ELSE '{base_table_type}'
                END AS table_type
            FROM INFORMATION_SCHEMA.TABLES
            WHERE TABLE_TYPE IN ('BASE TABLE', 'VIEW')
            ORDER BY TABLE_SCHEMA, TABLE_NAME
        """)

    def get_columns(self) -> pd.DataFrame:
        """Columns for every relation :meth:`get_tables` returns.

        T-SQL has no boolean expression usable as a scalar value (unlike
        Postgres, MySQL, or Snowflake, where ``col = 'YES'`` can sit directly
        in a SELECT list) — ``CASE`` is the only way to turn the comparison
        into a value, and casting to ``BIT`` is what makes pyodbc hand the
        result back as a Python ``bool`` rather than an ``int``.
        """
        return self.execute("""
            SELECT
                TABLE_SCHEMA AS table_schema,
                TABLE_NAME   AS table_name,
                COLUMN_NAME  AS column_name,
                DATA_TYPE    AS data_type,
                CAST(
                    CASE WHEN IS_NULLABLE = 'YES' THEN 1 ELSE 0 END AS BIT
                )            AS is_nullable,
                ORDINAL_POSITION AS ordinal_position
            FROM INFORMATION_SCHEMA.COLUMNS
            ORDER BY TABLE_SCHEMA, TABLE_NAME, ORDINAL_POSITION
        """)

    def get_queries(self, hours: int = 24) -> pd.DataFrame:
        """Recent queries from the DMVs, where the engine exposes them.

        Synapse serverless pools and Fabric SQL endpoints don't expose
        ``sys.dm_exec_query_stats`` the way Azure SQL Database does, so a
        failure here is expected on those engines rather than a bug — same
        shape as Postgres's own ``get_queries``.
        """
        try:
            return self.execute(
                """
                SELECT
                    qs.last_execution_time AS end_time,
                    st.text                AS query_text
                FROM sys.dm_exec_query_stats qs
                CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
                WHERE qs.last_execution_time >= DATEADD(HOUR, -?, SYSUTCDATETIME())
                ORDER BY qs.last_execution_time DESC
                """,
                [hours],
            )
        except pyodbc.Error:
            return pd.DataFrame(columns=["end_time", "query_text"])

    def get_views(self) -> pd.DataFrame:
        """Return all views, where the engine exposes view definitions.

        Wrapped the same way as :meth:`get_queries`: a Synapse serverless or
        Fabric catalog can restrict ``VIEW_DEFINITION`` for a view it did not
        create natively, and that is not a reason to fail ingestion.
        """
        try:
            return self.execute("""
                SELECT
                    TABLE_SCHEMA    AS table_schema,
                    TABLE_NAME      AS table_name,
                    VIEW_DEFINITION AS view_definition
                FROM INFORMATION_SCHEMA.VIEWS
                ORDER BY TABLE_SCHEMA, TABLE_NAME
            """)
        except pyodbc.Error:
            return pd.DataFrame(
                columns=["table_schema", "table_name", "view_definition"]
            )

    def get_pks(self) -> pd.DataFrame:
        return self.execute("""
            SELECT
                kcu.TABLE_SCHEMA     AS table_schema,
                kcu.TABLE_NAME       AS table_name,
                kcu.COLUMN_NAME      AS column_name,
                kcu.ORDINAL_POSITION AS ordinal_position
            FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
            JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
              ON tc.CONSTRAINT_SCHEMA = kcu.CONSTRAINT_SCHEMA
             AND tc.CONSTRAINT_NAME   = kcu.CONSTRAINT_NAME
            WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
            ORDER BY kcu.TABLE_SCHEMA, kcu.TABLE_NAME, kcu.ORDINAL_POSITION
        """)

    def get_fks(self) -> pd.DataFrame:
        """One row per (column, referenced column) pair of every declared foreign key.

        ``INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS`` names the referencing
        and referenced *constraints*, not columns directly, so each side's
        columns come from a separate join against ``KEY_COLUMN_USAGE``,
        paired by ``ORDINAL_POSITION`` — the position of a column within its
        own constraint, which is what lines up a composite key's columns
        with their referenced counterparts in declared order.
        """
        return self.execute("""
            SELECT
                fk_cols.TABLE_SCHEMA AS table_schema,
                fk_cols.TABLE_NAME   AS table_name,
                fk_cols.COLUMN_NAME  AS column_name,
                pk_cols.TABLE_SCHEMA AS referenced_schema,
                pk_cols.TABLE_NAME   AS referenced_table,
                pk_cols.COLUMN_NAME  AS referenced_column
            FROM INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS rc
            JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE fk_cols
              ON rc.CONSTRAINT_SCHEMA = fk_cols.CONSTRAINT_SCHEMA
             AND rc.CONSTRAINT_NAME   = fk_cols.CONSTRAINT_NAME
            JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE pk_cols
              ON rc.UNIQUE_CONSTRAINT_SCHEMA = pk_cols.CONSTRAINT_SCHEMA
             AND rc.UNIQUE_CONSTRAINT_NAME   = pk_cols.CONSTRAINT_NAME
             AND fk_cols.ORDINAL_POSITION    = pk_cols.ORDINAL_POSITION
            ORDER BY table_schema, table_name, column_name
        """)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def ping(self) -> None:
        """Verify connectivity and that the catalog is readable."""
        connection = pyodbc.connect(self._odbc_string, timeout=_CONNECT_TIMEOUT_S)
        try:
            connection.cursor().execute("SELECT 1")
        finally:
            connection.close()

    def close(self) -> None:
        """No-op because each operation owns and closes its connection."""
