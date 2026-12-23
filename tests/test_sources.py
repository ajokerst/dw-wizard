import os

import duckdb
import pytest
import sqlglot
from fastapi.testclient import TestClient

from dwwizard.api import app
from dwwizard.ingest.db_metadata import (METADATA_SQL, AuthMode, ConnectionRequest,
                                         SourceKind, odbc_connection_string, read_schema,
                                         rows_to_schema)
from dwwizard.ingest.json_source import infer_from_json
from dwwizard.models import TableKind
from dwwizard.options import SCD_TYPES, dq_options
from dwwizard.suggest import suggest

DDL = """
create schema tms;
create table tms.customers(customer_id int primary key, cust_name varchar, status_cd char(1));
create table tms.orders(order_id int primary key,
    customer_id int references tms.customers(customer_id),
    total_amt decimal(12,2), order_dt timestamp);
create table tms.pk2(a int, b int, primary key(a, b));
create table tms.child2(id int primary key, a int, b int,
    foreign key (a, b) references tms.pk2(a, b));
"""


# ---------- metadata query
@pytest.mark.parametrize("dialect", ["tsql", "fabric", "postgres", "duckdb"])
def test_metadata_sql_parses(dialect):
    sqlglot.parse_one(METADATA_SQL, read=dialect)


def test_metadata_sql_is_read_only():
    stmt = sqlglot.parse_one(METADATA_SQL, read="tsql")
    assert isinstance(stmt, sqlglot.exp.Select)


def _check_live_schema(s):
    names = {t.name for t in s.tables}
    assert {"customers", "orders", "pk2", "child2"} <= names
    orders = s.get("orders")
    assert [c.name for c in orders.primary_key] == ["order_id"]
    fk = next(c for c in orders.columns if c.name == "customer_id").foreign_key
    assert (fk.ref_table, fk.ref_column) == ("customers", "customer_id")
    child = s.get("child2")
    refs = {c.name: c.foreign_key.ref_column for c in child.columns if c.foreign_key}
    assert refs == {"a": "a", "b": "b"}          # composite FK matched by position
    assert len(s.get("pk2").primary_key) == 2


def test_duckdb_live():
    con = duckdb.connect()
    con.execute(DDL)
    s = read_schema(ConnectionRequest(kind="duckdb", source_name="duck"), connection=con)
    _check_live_schema(s)
    assert s.get("orders").columns[0].nullable is False


PG_DSN = os.getenv("DWW_PG_DSN")


@pytest.mark.skipif(not PG_DSN, reason="set DWW_PG_DSN to run the live Postgres test")
def test_postgres_live():
    import psycopg
    con = psycopg.connect(PG_DSN, autocommit=True)
    con.execute("drop schema if exists tms cascade")
    con.execute(DDL)
    s = read_schema(ConnectionRequest(kind="postgres", source_name="pg",
                                      schemas=["tms"]), connection=con)
    _check_live_schema(s)
    con.execute("drop schema tms cascade")


def test_rows_to_schema_dedup_and_filter():
    cols = ["SCHEMA_NAME", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "IS_NULLABLE",
            "ORDINAL", "IS_PRIMARY_KEY", "REFERENCES_TABLE", "REFERENCES_COLUMN"]
    rows = [("dbo", "t", "a", "int", "NO", 1, 1, None, None),
            ("dbo", "t", "b", "int", "YES", 2, 0, "x", "id"),
            ("dbo", "t", "b", "int", "YES", 2, 0, "y", "id"),   # second FK on same col
            ("stage", "z", "q", "int", "YES", 1, 0, None, None)]
    s = rows_to_schema(cols, rows, "src", schemas=["dbo"])
    assert len(s.tables) == 1 and len(s.tables[0].columns) == 2
    assert s.tables[0].columns[1].foreign_key.ref_table == "x"


# ---------- connection strings (no network)
def test_odbc_sql_auth():
    cs = odbc_connection_string(ConnectionRequest(
        kind="sqlserver", server="srv", database="db", username="u", password="p"))
    assert "Server={srv}" in cs and "UID={u}" in cs and "PWD={p}" in cs and "Encrypt=yes" in cs


def test_odbc_values_are_braced_and_escaped():
    cs = odbc_connection_string(ConnectionRequest(
        kind="sqlserver", server="srv,1433", database="db", username="domain\\user",
        password="p;w}d{x"))
    assert "Server={srv,1433}" in cs and "Database={db}" in cs
    assert "UID={domain\\user}" in cs and "PWD={p;w}}d{x}" in cs
    assert cs.count("PWD=") == 1


def test_odbc_fabric_entra():
    cs = odbc_connection_string(ConnectionRequest(
        kind="fabric", server="x.datawarehouse.fabric.microsoft.com", database="wh",
        auth="entra_interactive"))
    assert "Authentication=ActiveDirectoryInteractive" in cs


def test_fabric_rejects_sql_auth():
    with pytest.raises(ValueError, match="Entra"):
        odbc_connection_string(ConnectionRequest(kind=SourceKind.FABRIC, server="s",
                                                 database="d", auth=AuthMode.SQL))


def test_password_not_in_repr():
    req = ConnectionRequest(kind="postgres", password="supersecret")
    assert "supersecret" not in repr(req) and "supersecret" not in req.model_dump_json()


# ---------- JSON / API source
PAYLOAD = {"data": [
    {"id": 1, "orderNumber": "A1", "createdAt": "2026-01-02T10:00:00Z", "total": 10,
     "customer": {"name": "Acme", "city": "Columbus"},
     "lines": [{"sku": "X", "qty": 2, "price": 1.5}], "tags": ["rush"]},
    {"id": 2, "orderNumber": "A2", "createdAt": "2026-01-03T10:00:00Z", "total": 12.5,
     "customer": {"name": "Beta", "city": None}, "lines": [], "tags": []},
]}


def test_json_flatten():
    s = infer_from_json("Orders", PAYLOAD)
    root = s.get("orders")
    types = {c.name: c.data_type for c in root.columns}
    assert types["total"] == "decimal"           # int + float merged
    assert types["created_at"] == "datetime"
    assert "customer_name" in types and "customer_city" in types
    assert root.primary_key[0].name == "id"
    lines = s.get("orders_line")
    fk = next(c for c in lines.columns if c.foreign_key)
    assert (fk.name, fk.foreign_key.ref_table) == ("order_id", "orders")
    assert {c.name for c in s.get("orders_tag").columns} == {"order_id", "value"}


def test_json_surrogate_id():
    s = infer_from_json("shipments", [{"ref": "S1", "stops": [{"city": "A"}]}])
    assert s.get("shipments").columns[0].name == "id"
    assert s.notes and "surrogate" in s.notes[0]


def test_json_feeds_suggest():
    s = suggest(infer_from_json("Orders", PAYLOAD))
    kinds = {t.table: t.kind for t in s.tables}
    assert kinds["orders_line"] == TableKind.FACT


def test_json_bad_payload():
    with pytest.raises(ValueError):
        infer_from_json("x", 42)


# ---------- options
def test_scd_types_all():
    assert [t["type"] for t in SCD_TYPES] == [0, 1, 2, 3, 4, 5, 6, 7]


def test_dq_follows_output():
    assert dq_options("dbt")[0] == "dbt_tests"
    assert "great_expectations" in dq_options("dbt")
    assert dq_options("sql")[0] == "sql_checks"
    with pytest.raises(ValueError):
        dq_options("nope")


# ---------- API
def test_api_sources():
    c = TestClient(app)
    assert len(c.get("/api/options").json()["scd_types"]) == 8
    r = c.post("/api/bronze/json", json={"name": "Orders", "payload": PAYLOAD})
    assert r.status_code == 200 and len(r.json()["tables"]) == 3
    assert c.post("/api/bronze/json", json={"name": "x", "payload": 5}).status_code == 400
    bad = c.post("/api/bronze/connect", json={"kind": "postgres", "server": "127.0.0.1",
                                              "port": 1, "database": "x"})
    assert bad.status_code == 400


def test_windows_auth_and_trusted_certificate():
    cs = odbc_connection_string(ConnectionRequest(
        kind=SourceKind.SQLSERVER, server="localhost", database="WideWorldImporters",
        auth=AuthMode.WINDOWS, trust_server_certificate=True))
    assert "Trusted_Connection=yes" in cs and "TrustServerCertificate=yes" in cs
    assert "UID=" not in cs and "PWD=" not in cs
    with pytest.raises(ValueError):
        odbc_connection_string(ConnectionRequest(kind=SourceKind.FABRIC, server="s",
                                                 database="d", auth=AuthMode.WINDOWS))
