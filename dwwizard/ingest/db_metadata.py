"""Read table schemas from a live database (bronze layer input).

One ANSI INFORMATION_SCHEMA query serves SQL Server, Azure SQL, Fabric Warehouse / Lakehouse
SQL endpoint, Postgres and DuckDB. Oracle, MySQL / MariaDB and Snowflake have their own
(below). Everything only READS metadata (no row data).

Notes
- Multi-column foreign keys are matched by column position.
- Lakehouse SQL endpoints have no constraints; FK inference fills the gap.
- Credentials are used for the single connection and never stored.
"""
from __future__ import annotations

import importlib
import re
import ssl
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
    ORACLE = "oracle"
    MYSQL = "mysql"
    MARIADB = "mariadb"
    SNOWFLAKE = "snowflake"


class AuthMode(str, Enum):
    SQL = "sql"                                  # username + password
    WINDOWS = "windows"                          # current Windows login (SQL Server only)
    ENTRA_INTERACTIVE = "entra_interactive"      # browser sign-in
    ENTRA_SERVICE_PRINCIPAL = "entra_service_principal"
    ENTRA_DEFAULT = "entra_default"              # az login / managed identity
    KEY_PAIR = "key_pair"                        # Snowflake: private key file
    BROWSER = "browser"                          # Snowflake: single sign-on in the browser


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
    require_tls: bool = False                    # MySQL / MariaDB: refuse an unencrypted link
    warehouse: Optional[str] = None              # Snowflake compute warehouse
    role: Optional[str] = None                   # Snowflake role
    key_file: Optional[str] = None               # Snowflake private key (its passphrase: password)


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


PACKAGES = {"pyodbc": "pyodbc", "psycopg": "psycopg[binary]", "oracledb": "oracledb",
            "pymysql": "pymysql", "snowflake.connector": "snowflake-connector-python"}


def _driver(module: str) -> Any:
    """Import a database driver, or say exactly how to get it."""
    try:
        return importlib.import_module(module)
    except ImportError as e:
        raise ImportError(f'run this, then try again: pip install "{PACKAGES[module]}" ({e})') \
            from None


def _secret(req: "ConnectionRequest") -> Optional[str]:
    return req.password.get_secret_value() if req.password else None


def snowflake_options(req: "ConnectionRequest") -> dict:
    if not req.server or not req.database:
        raise ValueError("account and database are required")
    out: dict = {"account": req.server, "user": req.username, "database": req.database,
                 "application": "dw_wizard", "login_timeout": 60}
    out |= {k: v for k, v in (("warehouse", req.warehouse), ("role", req.role)) if v}
    if req.auth == AuthMode.BROWSER:
        out["authenticator"] = "externalbrowser"
    elif req.auth == AuthMode.KEY_PAIR:
        if not req.key_file:
            raise ValueError("choose the private key file")
        out |= {"authenticator": "SNOWFLAKE_JWT", "private_key_file": req.key_file}
        if _secret(req):
            out["private_key_file_pwd"] = _secret(req)
    else:
        out["password"] = _secret(req)
    return out


def _connect(req: ConnectionRequest) -> Any:
    if req.kind in (SourceKind.SQLSERVER, SourceKind.FABRIC):
        pyodbc = _driver("pyodbc")
        return pyodbc.connect(odbc_connection_string(req), timeout=30)
    if req.kind == SourceKind.POSTGRES:
        psycopg = _driver("psycopg")
        return psycopg.connect(host=req.server, port=req.port or 5432, dbname=req.database,
                               user=req.username, password=_secret(req), connect_timeout=30)
    if req.kind == SourceKind.DUCKDB:
        import duckdb
        return duckdb.connect(req.path or ":memory:", read_only=bool(req.path))
    if req.kind == SourceKind.ORACLE:
        oracledb = _driver("oracledb")          # thin mode: no Oracle client needed
        if not req.server:
            raise ValueError("server is required")
        dsn = f"{req.server}:{req.port or 1521}/{req.database}" if req.database else req.server
        con = oracledb.connect(user=req.username, password=_secret(req), dsn=dsn,
                               tcp_connect_timeout=30)
        con.cursor().execute("SET TRANSACTION READ ONLY")
        return con
    if req.kind in (SourceKind.MYSQL, SourceKind.MARIADB):
        pymysql = _driver("pymysql")
        if not req.server:
            raise ValueError("server is required")
        con = pymysql.connect(host=req.server, port=req.port or 3306, user=req.username,
                              password=_secret(req) or "", database=req.database or None,
                              charset="utf8mb4", connect_timeout=30,
                              ssl=ssl.create_default_context() if req.require_tls else None)
        con.cursor().execute("SET SESSION TRANSACTION READ ONLY")
        return con
    if req.kind == SourceKind.SNOWFLAKE:        # Snowflake has no read-only session: SELECT/SHOW
        connector = _driver("snowflake.connector")
        return connector.connect(**snowflake_options(req))
    raise ValueError(f"Unsupported source kind {req.kind}")


# ---------------------------------------------------------------- Oracle, MySQL, Snowflake
ORACLE_SQL = """
SELECT c.owner AS schema_name, c.table_name AS table_name, c.column_name AS column_name,
    c.data_type AS data_type, c.char_length AS char_length, c.data_length AS data_length,
    c.data_precision AS num_precision, c.data_scale AS num_scale, c.nullable AS is_nullable,
    c.column_id AS ordinal
FROM all_tab_columns c
INNER JOIN all_objects o
    ON o.owner = c.owner AND o.object_name = c.table_name AND o.object_type IN ('TABLE'{views})
INNER JOIN all_users u ON u.username = c.owner
WHERE u.oracle_maintained = 'N' AND c.table_name NOT LIKE 'BIN$%'
ORDER BY c.owner, c.table_name, c.column_id
"""

ORACLE_KEYS_SQL = """
SELECT a.owner AS schema_name, a.table_name AS table_name, cc.column_name AS column_name,
    a.constraint_type AS constraint_type, r.table_name AS ref_table, rc.column_name AS ref_column
FROM all_constraints a
INNER JOIN all_cons_columns cc
    ON cc.owner = a.owner AND cc.constraint_name = a.constraint_name
LEFT JOIN all_constraints r
    ON r.owner = a.r_owner AND r.constraint_name = a.r_constraint_name
LEFT JOIN all_cons_columns rc
    ON rc.owner = r.owner AND rc.constraint_name = r.constraint_name AND rc.position = cc.position
WHERE a.constraint_type IN ('P', 'R')
"""

# %s: the one database to read, or '' for all of them (chosen schemas are filtered afterwards).
MYSQL_SQL = """
SELECT c.table_schema AS schema_name, c.table_name AS table_name, c.column_name AS column_name,
    c.column_type AS data_type, c.is_nullable AS is_nullable, c.ordinal_position AS ordinal
FROM information_schema.columns AS c
INNER JOIN information_schema.tables AS t
    ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type IN ('BASE TABLE', 'SYSTEM VERSIONED'{views})
  AND c.table_schema NOT IN ('information_schema', 'mysql', 'performance_schema', 'sys')
  AND c.table_schema = COALESCE(NULLIF(%s, ''), c.table_schema)
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""

MYSQL_KEYS_SQL = """
SELECT table_schema AS schema_name, table_name AS table_name, column_name AS column_name,
    CASE WHEN constraint_name = 'PRIMARY' THEN 'P' ELSE 'R' END AS constraint_type,
    referenced_table_name AS ref_table, referenced_column_name AS ref_column
FROM information_schema.key_column_usage
WHERE (constraint_name = 'PRIMARY' OR referenced_table_name IS NOT NULL)
  AND table_schema = COALESCE(NULLIF(%s, ''), table_schema)
"""

SNOWFLAKE_SQL = """
SELECT c.table_schema AS schema_name, c.table_name AS table_name, c.column_name AS column_name,
    c.data_type AS data_type, c.character_maximum_length AS char_length,
    c.numeric_precision AS num_precision, c.numeric_scale AS num_scale,
    c.is_nullable AS is_nullable, c.ordinal_position AS ordinal
FROM information_schema.columns AS c
INNER JOIN information_schema.tables AS t
    ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE t.table_type IN ('BASE TABLE'{views})
  AND c.table_schema <> 'INFORMATION_SCHEMA'
ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""
SNOWFLAKE_PK_SQL = "SHOW PRIMARY KEYS IN DATABASE"
SNOWFLAKE_FK_SQL = "SHOW IMPORTED KEYS IN DATABASE"
SNOWFLAKE_SHOW_LIMIT = 10_000
LONG_TEXT = 4000            # longer text is read as "no limit": VARCHAR(n) stops at 8000


def oracle_type(d: dict) -> str:
    """Oracle's dictionary says things the type name alone does not."""
    t = d["data_type"].lower()
    length, prec, scale = d.get("char_length"), d.get("num_precision"), d.get("num_scale")
    if t == "date":
        return "timestamp(0)"               # an Oracle DATE has a time of day
    if t == "number":
        if prec is None:                    # NUMBER: any size. NUMBER(*,0) / INTEGER: whole
            return f"number(38,{10 if scale is None else max(int(scale), 0)})"
        p, s = int(prec), int(scale or 0)
        if s < 0:                           # NUMBER(5,-2) rounds to hundreds
            p, s = p - s, 0
        return f"number({min(max(p, s), 38)},{s})"
    if t == "float":
        return "float"
    if t in ("varchar2", "nvarchar2", "char", "nchar"):
        n = int(length or d.get("data_length") or 1)
        return "clob" if n > LONG_TEXT else f"{t}({n})"
    if t == "raw":
        return f"raw({int(d.get('data_length') or 2000)})"
    if t in ("long", "clob", "nclob", "xmltype"):
        return "clob"
    if t == "long raw":
        return "blob"
    return t


def mysql_type(column_type: str) -> str:
    """column_type says it all: int(10) unsigned, tinyint(1), varchar(50), enum('a','b')."""
    t = column_type.strip().lower()
    base = re.split(r"[ (]", t)[0]
    if base in ("enum", "set"):
        longest = max((len(x) for x in re.findall(r"'((?:[^']|'')*)'", t)), default=1)
        total = sum(len(x) + 1 for x in re.findall(r"'((?:[^']|'')*)'", t))
        return f"varchar({min(total if base == 'set' else longest, LONG_TEXT) or 1})"
    if base == "bit":
        return "bit" if t in ("bit", "bit(1)") else "bigint"
    if base in ("varchar", "char"):
        n = re.search(r"\((\d+)\)", t)
        return "text" if n and int(n.group(1)) > LONG_TEXT else t
    if base in ("tinyint", "smallint", "mediumint", "int", "bigint"):
        if not t.startswith("tinyint(1)"):
            t = re.sub(r"\(\d+\)", "", t)    # the number is only a display width
        return t.replace(" zerofill", "")
    return t


def snowflake_type(d: dict) -> str:
    t = d["data_type"].lower()
    length, prec, scale = d.get("char_length"), d.get("num_precision"), d.get("num_scale")
    if t in ("number", "decimal", "numeric") and prec is not None:
        return f"number({int(prec)},{int(scale or 0)})"
    if t in ("text", "varchar"):
        return f"varchar({int(length)})" if length and int(length) <= LONG_TEXT else "text"
    if t == "binary":
        return f"varbinary({int(length)})" if length else "varbinary"
    return t


def _dicts(cur: Any) -> list[dict]:
    names = [c[0].lower() for c in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def _other_engine_rows(cur: Any, req: ConnectionRequest) -> tuple[list[dict], list[str]]:
    """Columns with their keys for Oracle, MySQL / MariaDB and Snowflake, plus notes."""
    views = ""
    pks: set[tuple] = set()
    fks: dict[tuple, tuple] = {}
    notes: list[str] = []
    if req.kind == SourceKind.ORACLE:
        views = ", 'VIEW'" if req.include_views else ""
        cur.execute(ORACLE_SQL.replace("{views}", views))
        cols = _dicts(cur)
        cur.execute(ORACLE_KEYS_SQL)
        keys = _dicts(cur)
    elif req.kind == SourceKind.SNOWFLAKE:
        views = ", 'VIEW', 'MATERIALIZED VIEW'" if req.include_views else ""
        cur.execute(SNOWFLAKE_SQL.replace("{views}", views))
        cols = _dicts(cur)
        keys = []
        for sql in (SNOWFLAKE_PK_SQL, SNOWFLAKE_FK_SQL):
            cur.execute(sql)
            found = _dicts(cur)
            if len(found) >= SNOWFLAKE_SHOW_LIMIT:
                notes.append("Snowflake lists at most 10,000 keys: some may be missing.")
            for k in found:
                if sql == SNOWFLAKE_PK_SQL:
                    keys.append({**k, "constraint_type": "P"})
                else:
                    keys.append({"schema_name": k["fk_schema_name"],
                                 "table_name": k["fk_table_name"],
                                 "column_name": k["fk_column_name"], "constraint_type": "R",
                                 "ref_table": k["pk_table_name"],
                                 "ref_column": k["pk_column_name"]})
    else:
        views = ", 'VIEW'" if req.include_views else ""
        only = "" if req.schemas else req.database or ""
        cur.execute(MYSQL_SQL.replace("{views}", views), (only,))
        cols = _dicts(cur)
        cur.execute(MYSQL_KEYS_SQL, (only,))
        keys = _dicts(cur)
    for k in keys:
        at = (k["schema_name"], k["table_name"], k["column_name"])
        if k["constraint_type"] == "P":
            pks.add(at)
        elif k.get("ref_table"):
            fks.setdefault(at, (k["ref_table"], k["ref_column"]))
    out = []
    for d in cols:
        at = (d["schema_name"], d["table_name"], d["column_name"])
        kind = oracle_type(d) if req.kind == SourceKind.ORACLE else \
            snowflake_type(d) if req.kind == SourceKind.SNOWFLAKE else mysql_type(d["data_type"])
        ref = fks.get(at, ("", ""))
        out.append({"schema_name": at[0], "table_name": at[1], "column_name": at[2],
                    "data_type": kind, "is_nullable": {"Y": "YES", "N": "NO"}.get(
                        str(d["is_nullable"]), d["is_nullable"]), "ordinal": d["ordinal"],
                    "is_primary_key": 1 if at in pks else 0,
                    "references_table": ref[0], "references_column": ref[1]})
    return out, notes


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
    if req.kind in (SourceKind.ORACLE, SourceKind.MYSQL, SourceKind.MARIADB,
                    SourceKind.SNOWFLAKE):
        try:
            found, notes = _other_engine_rows(conn.cursor(), req)
        finally:
            if connection is None:
                conn.close()
        names = list(found[0]) if found else []
        schema = rows_to_schema(names, [tuple(d.values()) for d in found], req.source_name,
                                req.schemas)
        schema.notes += notes
        return schema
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
