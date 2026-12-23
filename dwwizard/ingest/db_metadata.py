"""Read table schemas from a live database (bronze layer input).

One ANSI INFORMATION_SCHEMA query is used for every engine:
SQL Server, Azure SQL, Fabric Warehouse / Lakehouse SQL endpoint,
Postgres and DuckDB. It only READS metadata (no row data).

Notes
- Multi-column foreign keys are matched by column position.
- Lakehouse SQL endpoints have no constraints; FK inference fills the gap.
- Credentials are used for the single connection and never stored.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, SecretStr

from ..models import Schema
from .csv_schema import parse_rows

HISTORY_SQL = """
SELECT SCHEMA_NAME(t.schema_id) AS schema_name, t.name AS table_name
FROM sys.tables AS t
WHERE t.temporal_type = 1
"""

METADATA_SQL = """
SELECT
    c.table_schema     AS schema_name,
    c.table_name       AS table_name,
    c.column_name      AS column_name,
    c.data_type        AS data_type,
    c.character_maximum_length AS char_length,
    c.numeric_precision        AS num_precision,
    c.numeric_scale            AS num_scale,
    c.is_nullable      AS is_nullable,
    c.ordinal_position AS ordinal,
    CASE WHEN pk.column_name IS NULL THEN 0 ELSE 1 END AS is_primary_key,
    fk.ref_table       AS references_table,
    fk.ref_column      AS references_column
FROM information_schema.columns AS c
INNER JOIN information_schema.tables AS t
    ON  t.table_schema = c.table_schema
    AND t.table_name   = c.table_name
LEFT JOIN (
    SELECT ku.table_schema, ku.table_name, ku.column_name
    FROM information_schema.table_constraints AS tc
    INNER JOIN information_schema.key_column_usage AS ku
        ON  ku.constraint_schema = tc.constraint_schema
        AND ku.constraint_name   = tc.constraint_name
    WHERE tc.constraint_type = 'PRIMARY KEY'
) AS pk
    ON  pk.table_schema = c.table_schema
    AND pk.table_name   = c.table_name
    AND pk.column_name  = c.column_name
LEFT JOIN (
    SELECT ku.table_schema, ku.table_name, ku.column_name,
           rk.table_name AS ref_table, rk.column_name AS ref_column
    FROM information_schema.referential_constraints AS rc
    INNER JOIN information_schema.key_column_usage AS ku
        ON  ku.constraint_schema = rc.constraint_schema
        AND ku.constraint_name   = rc.constraint_name
    INNER JOIN information_schema.key_column_usage AS rk
        ON  rk.constraint_schema = rc.unique_constraint_schema
        AND rk.constraint_name   = rc.unique_constraint_name
        AND rk.ordinal_position  = ku.ordinal_position
) AS fk
    ON  fk.table_schema = c.table_schema
    AND fk.table_name   = c.table_name
    AND fk.column_name  = c.column_name
WHERE t.table_type IN ('BASE TABLE'{views})
  AND c.table_schema NOT IN ('information_schema', 'pg_catalog', 'sys')
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""


class SourceKind(str, Enum):
    SQLSERVER = "sqlserver"        # on-prem SQL Server and Azure SQL Database
    FABRIC = "fabric"              # Fabric Warehouse or Lakehouse SQL endpoint
    POSTGRES = "postgres"
    DUCKDB = "duckdb"


class AuthMode(str, Enum):
    SQL = "sql"                                  # username + password
    WINDOWS = "windows"                          # current Windows login (SQL Server only)
    ENTRA_INTERACTIVE = "entra_interactive"      # browser sign-in
    ENTRA_SERVICE_PRINCIPAL = "entra_service_principal"
    ENTRA_DEFAULT = "entra_default"              # az login / managed identity


class ConnectionRequest(BaseModel):
    kind: SourceKind
    source_name: str = "default"
    server: Optional[str] = None
    database: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[SecretStr] = None
    auth: AuthMode = AuthMode.SQL
    path: Optional[str] = None                   # DuckDB file
    schemas: Optional[list[str]] = None          # only these schemas, if given
    include_views: bool = False                  # offer views as source tables too
    odbc_driver: str = "ODBC Driver 18 for SQL Server"
    trust_server_certificate: bool = False       # local / self-signed certificates only


def _brace(value: str) -> str:
    """Quote an ODBC connection string value; a closing brace is doubled."""
    return "{" + str(value).replace("}", "}}") + "}"


def odbc_connection_string(req: ConnectionRequest) -> str:
    """Build a pyodbc string for SQL Server, Azure SQL or Fabric.

    Every user-supplied value is brace-quoted, so passwords with ';', '=' or braces
    do not break or extend the connection string.
    """
    if not req.server or not req.database:
        raise ValueError("server and database are required")
    server = f"{req.server},{req.port}" if req.port else req.server
    parts = [f"Driver={_brace(req.odbc_driver)}", f"Server={_brace(server)}",
             f"Database={_brace(req.database)}", "Encrypt=yes"]
    if req.trust_server_certificate:
        parts.append("TrustServerCertificate=yes")
    if req.kind == SourceKind.FABRIC and req.auth in (AuthMode.SQL, AuthMode.WINDOWS):
        raise ValueError("Fabric supports Microsoft Entra authentication only")
    if req.auth == AuthMode.WINDOWS:
        parts.append("Trusted_Connection=yes")
    elif req.auth == AuthMode.SQL:
        parts += [f"UID={_brace(req.username or '')}",
                  f"PWD={_brace(req.password.get_secret_value() if req.password else '')}"]
    elif req.auth == AuthMode.ENTRA_INTERACTIVE:
        parts += ["Authentication=ActiveDirectoryInteractive"]
        if req.username:
            parts += [f"UID={_brace(req.username)}"]
    elif req.auth == AuthMode.ENTRA_SERVICE_PRINCIPAL:
        parts += ["Authentication=ActiveDirectoryServicePrincipal",
                  f"UID={_brace(req.username or '')}",
                  f"PWD={_brace(req.password.get_secret_value() if req.password else '')}"]
    elif req.auth == AuthMode.ENTRA_DEFAULT:
        parts += ["Authentication=ActiveDirectoryDefault"]
    return ";".join(parts) + ";"


def _connect(req: ConnectionRequest) -> Any:
    if req.kind in (SourceKind.SQLSERVER, SourceKind.FABRIC):
        import pyodbc
        return pyodbc.connect(odbc_connection_string(req), timeout=30)
    if req.kind == SourceKind.POSTGRES:
        import psycopg
        return psycopg.connect(host=req.server, port=req.port or 5432, dbname=req.database,
                               user=req.username,
                               password=req.password.get_secret_value()
                               if req.password else None, connect_timeout=30)
    if req.kind == SourceKind.DUCKDB:
        import duckdb
        return duckdb.connect(req.path or ":memory:", read_only=bool(req.path))
    raise ValueError(f"Unsupported source kind {req.kind}")


CHAR_TYPES = {"varchar", "nvarchar", "char", "nchar", "character varying", "character",
              "varbinary", "binary", "bpchar"}
EXACT_NUMERIC = {"decimal", "numeric"}


def full_type(d: dict) -> str:
    """Add length / precision from the metadata: nvarchar -> nvarchar(50), -1 -> max."""
    t = d.get("data_type", "")
    if "(" in t:
        return t
    base = t.lower()
    length, prec, scale = d.get("char_length", ""), d.get("num_precision", ""), \
        d.get("num_scale", "")
    if base in CHAR_TYPES and length:
        return f"{t}(max)" if length == "-1" else f"{t}({length})"
    if base in EXACT_NUMERIC and prec:
        return f"{t}({prec},{scale or 0})"
    return t


def rows_to_schema(columns: list[str], rows: list[tuple], source: str,
                   schemas: Optional[list[str]] = None) -> Schema:
    names = [c.lower() for c in columns]
    keep = {s.lower() for s in schemas} if schemas else None
    seen: set[tuple[str, str, str]] = set()
    dict_rows = []
    for r in rows:
        d = {k: "" if v is None else str(v) for k, v in zip(names, r)}
        key = (d["schema_name"], d["table_name"], d["column_name"])
        if key in seen:                      # column in two FKs: keep the first
            continue
        if keep is not None and d["schema_name"].lower() not in keep:
            continue
        seen.add(key)
        d["source"] = source
        d["data_type"] = full_type(d)
        dict_rows.append(d)
    return parse_rows(dict_rows, default_source=source)


def read_schema(req: ConnectionRequest, connection: Any = None) -> Schema:
    """Run the metadata query. Pass `connection` to reuse an open one (tests)."""
    conn = connection or _connect(req)
    try:
        cur = conn.cursor()
        cur.execute(METADATA_SQL.replace("{views}", ", 'VIEW'" if req.include_views else ""))
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        history: set[tuple[str, str]] = set()
        if req.kind in (SourceKind.SQLSERVER, SourceKind.FABRIC):
            try:            # system-versioned history tables (SQL Server 2016+)
                cur.execute(HISTORY_SQL)
                history = {(r[0].lower(), r[1].lower()) for r in cur.fetchall()}
            except Exception:   # older servers and Fabric have no temporal_type
                history = set()
    finally:
        if connection is None:
            conn.close()
    if history:
        i_s, i_t = [c.lower() for c in cols].index("schema_name"), \
            [c.lower() for c in cols].index("table_name")
        rows = [r for r in rows if (str(r[i_s]).lower(), str(r[i_t]).lower()) not in history]
    schema = rows_to_schema(cols, rows, req.source_name, req.schemas)
    if history:
        schema.notes.append(f"Skipped {len(history)} system-versioned history table(s): "
                            + ", ".join(sorted(f"{s}.{t}" for s, t in history)))
    return schema
