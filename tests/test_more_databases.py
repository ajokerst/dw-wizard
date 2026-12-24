"""Oracle, MySQL / MariaDB and Snowflake sources.

Oracle and Snowflake have no server here: their queries are parsed in their own dialect and the
flow runs against stand-in connections. They have NOT been run on a real server.
MySQL / MariaDB also runs for real when DWW_MYSQL says where (JSON with server, port,
username, password of a user that may create the database dww_test).
"""
import io
import json
import os
import sys
import zipfile

import pytest
import sqlglot

from dwwizard.design import build_design, canonical
from dwwizard.ingest import db_metadata as M
from dwwizard.ingest.db_metadata import ConnectionRequest, SourceKind, read_schema
from dwwizard.output import build_bundle
from dwwizard.pipelines import QUERY_KEY, newer_rows_query
from dwwizard.project import Project
from dwwizard.sample import _select_top, pull_live
from dwwizard.suggest import suggest


@pytest.mark.parametrize("sql, dialect", [
    (M.ORACLE_SQL, "oracle"), (M.ORACLE_KEYS_SQL, "oracle"), (M.MYSQL_SQL, "mysql"),
    (M.MYSQL_KEYS_SQL, "mysql"), (M.SNOWFLAKE_SQL, "snowflake")])
def test_metadata_queries_parse_and_only_read(sql, dialect):
    for views in ("", ", 'VIEW'"):
        tree = sqlglot.parse_one(sql.replace("{views}", views).replace("%s", "'x'"),
                                 read=dialect)
        assert isinstance(tree, sqlglot.exp.Select)
    assert M.SNOWFLAKE_PK_SQL.startswith("SHOW ") and M.SNOWFLAKE_FK_SQL.startswith("SHOW ")


@pytest.mark.parametrize("source_type, want", [
    ("number(10,2)", "decimal(10,2)"), ("number(38,0)", "decimal(38,0)"),
    ("tinyint(1)", "boolean"), ("tinyint", "smallint"), ("tinyint unsigned", "smallint"),
    ("smallint unsigned", "int"), ("int unsigned", "bigint"), ("int(10) unsigned", "bigint"),
    ("bigint unsigned", "decimal(20,0)"), ("decimal(12,2) unsigned", "decimal(12,2)"),
    ("timestamp_ntz", "datetime"), ("timestamp_tz", "datetime"),
    ("timestamp(6) with time zone", "datetime"), ("variant", "varchar(max)"),
    ("clob", "varchar(max)"), ("mediumtext", "varchar(max)"), ("longblob", "binary(max)"),
    ("binary_double", "float"), ("raw(16)", "binary(16)"), ("varchar2(20)", "varchar(20)"),
    ("year", "int")])
def test_types(source_type, want):
    assert str(canonical(source_type)) == want


def test_oracle_and_snowflake_type_quirks():
    ora = lambda **d: M.oracle_type(d)      # noqa: E731
    assert ora(data_type="DATE") == "timestamp(0)"      # it has a time of day
    assert ora(data_type="NUMBER", num_precision=None, num_scale=None) == "number(38,10)"
    assert ora(data_type="NUMBER", num_precision=None, num_scale=0) == "number(38,0)"
    assert ora(data_type="NUMBER", num_precision=5, num_scale=-2) == "number(7,0)"
    assert ora(data_type="VARCHAR2", char_length=32000) == "clob"
    assert ora(data_type="LONG") == "clob" and canonical("clob").base == "varchar"
    assert M.snowflake_type({"data_type": "TEXT", "char_length": 16777216}) == "text"
    assert M.snowflake_type({"data_type": "TEXT", "char_length": 40}) == "varchar(40)"
    assert M.mysql_type("enum('a','it''s long')").startswith("varchar(")
    assert M.mysql_type("int(11)") == "int" and M.mysql_type("tinyint(1)") == "tinyint(1)"


class Cursor:
    def __init__(self, answers, log):
        self.answers, self.log, self.rows, self.description = answers, log, [], []

    def execute(self, sql, params=None):
        self.log.append(sql)
        names, rows = next((v for k, v in self.answers if k in sql), ([], []))
        self.description, self.rows = [(n,) for n in names], rows

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, answers):
        self.answers, self.log = answers, []

    def cursor(self):
        return Cursor(self.answers, self.log)

    def close(self):
        pass


COLS = ["SCHEMA_NAME", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "CHAR_LENGTH", "DATA_LENGTH",
        "NUM_PRECISION", "NUM_SCALE", "IS_NULLABLE", "ORDINAL"]


def column(table, name, typ, n, length=None, prec=None, scale=None, null="Y"):
    return ("SALES", table, name, typ, length, length, prec, scale, null, n)


ROWS = [column("CUSTOMERS", "CUSTOMER_ID", "NUMBER", 1, prec=10, scale=0, null="N"),
        column("CUSTOMERS", "NAME", "VARCHAR2", 2, length=50),
        column("ORDERS", "ORDER_ID", "NUMBER", 1, prec=10, scale=0, null="N"),
        column("ORDERS", "CUSTOMER_ID", "NUMBER", 2, prec=10, scale=0),
        column("ORDERS", "UPDATED_AT", "DATE", 3),
        column("ORDERS", "TOTAL", "NUMBER", 4, prec=12, scale=2)]
KEYS = ["SCHEMA_NAME", "TABLE_NAME", "COLUMN_NAME", "CONSTRAINT_TYPE", "REF_TABLE",
        "REF_COLUMN"]


def oracle():
    return Connection([("all_tab_columns", (COLS, ROWS)), ("all_constraints", (KEYS, [
        ("SALES", "CUSTOMERS", "CUSTOMER_ID", "P", None, None),
        ("SALES", "ORDERS", "ORDER_ID", "P", None, None),
        ("SALES", "ORDERS", "CUSTOMER_ID", "R", "CUSTOMERS", "CUSTOMER_ID")]))])


def snowflake():
    rows = [(r[0], r[1], r[2], {"VARCHAR2": "TEXT", "DATE": "TIMESTAMP_NTZ"}.get(r[3], r[3]),
             r[4], r[6], r[7], {"Y": "YES", "N": "NO"}[r[8]], r[9]) for r in ROWS]
    names = ["SCHEMA_NAME", "TABLE_NAME", "COLUMN_NAME", "DATA_TYPE", "CHAR_LENGTH",
             "NUM_PRECISION", "NUM_SCALE", "IS_NULLABLE", "ORDINAL"]
    return Connection([
        ("information_schema.columns", (names, rows)),
        ("PRIMARY KEYS", (["schema_name", "table_name", "column_name"],
                          [("SALES", "CUSTOMERS", "CUSTOMER_ID"), ("SALES", "ORDERS", "ORDER_ID")])),
        ("IMPORTED KEYS", (["pk_table_name", "pk_column_name", "fk_schema_name", "fk_table_name",
                            "fk_column_name"],
                           [("CUSTOMERS", "CUSTOMER_ID", "SALES", "ORDERS", "CUSTOMER_ID")]))])


def request(kind, **more):
    return ConnectionRequest(kind=kind, source_name="erp", server="h", database="d",
                             username="u", password="p@ss", **more)


@pytest.mark.parametrize("kind, make", [("oracle", oracle), ("snowflake", snowflake)])
def test_schema_with_keys_keeps_the_exact_case(kind, make):
    con = make()
    s = read_schema(request(kind), connection=con)
    orders = s.get("ORDERS")
    assert [c.name for c in orders.primary_key] == ["ORDER_ID"]
    fk = next(c for c in orders.columns if c.name == "CUSTOMER_ID").foreign_key
    assert (fk.ref_table, fk.ref_column) == ("CUSTOMERS", "CUSTOMER_ID")
    updated = next(c for c in orders.columns if c.name == "UPDATED_AT")
    assert canonical(updated.data_type).base == "datetime" and updated.nullable
    assert not orders.columns[0].nullable
    assert all(q.lstrip().upper().startswith(("SELECT", "SHOW")) for q in con.log)
    assert any("'VIEW'" in q for q in read_and_log(kind, make, include_views=True))


def read_and_log(kind, make, **more):
    con = make()
    read_schema(request(kind, **more), connection=con)
    return con.log


@pytest.mark.parametrize("kind, want", [
    ("oracle", 'SELECT * FROM "SALES"."Orders" FETCH FIRST 5 ROWS ONLY'),
    ("snowflake", 'SELECT * FROM "SALES"."Orders" LIMIT 5'),
    ("mysql", "SELECT * FROM `SALES`.`Orders` LIMIT 5"),
    ("mariadb", "SELECT * FROM `SALES`.`Orders` LIMIT 5")])
def test_sample_query(kind, want):
    assert _select_top(SourceKind(kind), "SALES", "Orders", 5) == want


def test_sample_rows_read_lobs():
    class Lob:
        def read(self):
            return "long text"
    con = Connection([("FROM", (["NOTE"], [(Lob(),)]))])
    got = pull_live(request("oracle"), [("SALES", "ORDERS")], 5, connection=con)
    assert got["erp.sales.orders"].rows == [["long text"]]


@pytest.mark.parametrize("engine, dialect", [("oracle", "oracle"), ("mysql", "mysql"),
                                             ("mariadb", "mysql"), ("snowflake", "snowflake")])
def test_incremental_query_parses_with_a_value_filled_in(engine, dialect):
    d = build_design(warehouse_project(engine, "snowflake" if engine == "snowflake" else "oracle"))
    s = next(s for s in d.silver if s.table == "ORDERS")
    text = newer_rows_query(engine, s, "UPDATED_AT", "Newest")["value"]
    filled = text.split("@{")[0] + "2026-03-01T10:00:00.000000" + text.split("}", 1)[1]
    assert isinstance(sqlglot.parse_one(filled, read=dialect), sqlglot.exp.Select)
    quote = "`" if dialect == "mysql" else '"'
    assert f"{quote}SALES{quote}.{quote}ORDERS{quote}" in filled
    assert {"oracle": "TO_TIMESTAMP(REPLACE(SUBSTR(", "mysql": "AS DATETIME(6))",
            "snowflake": "AS TIMESTAMP_NTZ)"}[dialect] in filled


def warehouse_project(engine, shape="oracle", target="tsql", output="pipeline",
                      extracts=None) -> Project:
    make = oracle if shape == "oracle" else snowflake
    schema = read_schema(request("oracle" if shape == "oracle" else "snowflake"),
                         connection=make())
    conn = {"kind": engine, "server": "host1", "database": "db1", "username": "reader",
            "source_name": "erp", "auth": "sql", "warehouse": "wh"}
    return Project(schema=schema, suggestions=suggest(schema), target=target,
                   sources={"erp": {"kind": "db", "connection": conn}},
                   extracts=extracts or {"erp": "changes"}, output={"output": output})


def bundle(p) -> dict[str, str]:
    data, _ = build_bundle(p)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n.split("/", 1)[1]: z.read(n).decode() for n in z.namelist()}


@pytest.mark.parametrize("engine, linked, dataset, source", [
    ("oracle", "Oracle", "OracleTable", "OracleSource"),
    ("mysql", "MySql", "MySqlTable", "MySqlSource"),
    ("mariadb", "MariaDB", "MariaDBTable", "MariaDBSource"),
    ("snowflake", "SnowflakeV2", "SnowflakeV2Table", "SnowflakeV2Source")])
def test_adf_connector(engine, linked, dataset, source):
    files = bundle(warehouse_project(engine, "snowflake" if engine == "snowflake" else "oracle"))
    ls = json.loads(files["pipeline/adf/linkedService/ls_src_erp.json"])["properties"]
    assert ls["type"] == linked and ls.get("version") == ("2.0" if engine == "oracle" else None)
    assert "p@ss" not in json.dumps(files)
    ds = [json.loads(v)["properties"] for k, v in files.items() if "dataset/ds_src_" in k]
    assert {x["type"] for x in ds} == {dataset}
    acts = json.loads(files["pipeline/adf/pipeline/pl_load_warehouse.json"])["properties"]
    copies = [a["typeProperties"] for a in acts["activities"]
              if a["type"] == "Copy" and a["name"].lower().endswith("orders")]
    assert copies[0]["source"]["type"] == source
    assert QUERY_KEY[engine] in copies[0]["source"]
    staged = engine == "snowflake"
    assert copies[0].get("enableStaging", False) is staged
    assert ("pipeline/adf/linkedService/ls_staging.json" in files) is staged
    if staged:
        assert copies[0]["source"]["exportSettings"] == {"type": "SnowflakeExportCopyCommand"}


def test_fabric_has_the_query_and_staging():
    files = bundle(warehouse_project("snowflake", "snowflake", target="fabric"))
    text = files["pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json"]
    assert "SnowflakeV2Source" in text and '"enableStaging": true' in text
    assert "stagingSettings" not in text and "libraryVariables.src_erp_connection_id" in text


@pytest.mark.parametrize("engine", ["oracle", "mysql", "snowflake"])
def test_missing_rows_script_is_valid_python(engine):
    files = bundle(warehouse_project(engine, "snowflake" if engine == "snowflake" else "oracle",
                                     output="sql"))
    script = files["checks/find_missing_rows.py"]
    compile(script, "find_missing_rows.py", "exec")
    assert f"'{engine}'" in script or f'"{engine}"' in script
    assert "take the connection as JSON" in script


@pytest.mark.parametrize("module, kind, package", [
    ("oracledb", "oracle", "oracledb"), ("pymysql", "mysql", "pymysql"),
    ("snowflake.connector", "snowflake", "snowflake-connector-python")])
def test_missing_driver_says_what_to_install(monkeypatch, module, kind, package):
    monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(ImportError, match=f'pip install "{package}"'):
        read_schema(request(kind))


def test_snowflake_sign_in_options():
    assert M.snowflake_options(request("snowflake", warehouse="wh"))["password"] == "p@ss"
    browser = M.snowflake_options(request("snowflake", auth="browser"))
    assert browser["authenticator"] == "externalbrowser" and "password" not in browser
    key = M.snowflake_options(request("snowflake", auth="key_pair", key_file="k.p8"))
    assert key["private_key_file"] == "k.p8" and key["private_key_file_pwd"] == "p@ss"


# ---------------------------------------------------------------- MySQL / MariaDB for real
LIVE = json.loads(os.environ.get("DWW_MYSQL", "null"))


@pytest.mark.skipif(not LIVE, reason="DWW_MYSQL not set")
def test_mariadb_for_real(tmp_path, monkeypatch):
    import subprocess

    import duckdb
    import pymysql
    admin = pymysql.connect(host=LIVE["server"], port=LIVE["port"], user=LIVE["username"],
                            password=LIVE["password"], charset="utf8mb4", autocommit=True)
    with admin.cursor() as cur:
        for sql in (
                "DROP DATABASE IF EXISTS dww_test", "CREATE DATABASE dww_test CHARSET utf8mb4",
                "CREATE TABLE dww_test.Customers (customer_id int unsigned PRIMARY KEY, "
                "name varchar(100), is_active tinyint(1), updated_at datetime(6))",
                "CREATE TABLE dww_test.orders (order_id int PRIMARY KEY, customer_id int "
                "unsigned, total decimal(12,2), note mediumtext, ordered timestamp NULL, "
                "FOREIGN KEY (customer_id) REFERENCES dww_test.Customers (customer_id))",
                "CREATE VIEW dww_test.v_orders AS SELECT * FROM dww_test.orders",
                "INSERT INTO dww_test.Customers VALUES (1, 'Zoë', 1, '2026-03-01 10:00:00'), "
                "(2, 'Bob', 0, NULL)",
                "INSERT INTO dww_test.orders VALUES (10, 1, 12.5, 'x', '2026-03-01 10:00:00'), "
                "(11, 2, 99, NULL, '2026-03-03 09:00:00')"):
            cur.execute(sql)
    req = ConnectionRequest(kind="mariadb", source_name="shop", database="dww_test", **LIVE)
    schema = read_schema(req)
    assert sorted(t.name for t in schema.tables) == ["Customers", "orders"]
    assert len(read_schema(req.model_copy(update={"include_views": True})).tables) == 3
    fk = next(c for c in schema.get("orders").columns if c.name == "customer_id").foreign_key
    assert (fk.ref_table, fk.ref_column) == ("Customers", "customer_id")
    rows = pull_live(req, [("dww_test", "Customers")], 5)["shop.dww_test.customers"]
    assert rows.rows[0][1] == "Zoë"

    # the sessions cannot write
    con = M._connect(req)
    with pytest.raises(pymysql.err.Error, match="READ ONLY"):
        con.cursor().execute("DELETE FROM dww_test.orders")
    con.close()

    # the pipeline's own incremental query, with the value ADF would put in
    p = Project(schema=schema, suggestions=suggest(schema), target="duckdb",
                sources={"shop": {"kind": "db", "connection": {
                    "kind": "mariadb", "database": "dww_test", "source_name": "shop"}}})
    d = build_design(p)
    s = next(s for s in d.silver if s.table == "orders")
    text = newer_rows_query("mariadb", s, "ordered", "Newest")["value"]
    for since, want in (("2026-03-02T00:00:00.000000", [11]), ("0001-01-01T00:00:00", [10, 11]),
                        ("2026-03-03", [11])):
        with admin.cursor() as cur:
            cur.execute(text.split("@{")[0] + since + text.split("}", 1)[1])
            assert [r[0] for r in cur.fetchall()] == want

    # the missing rows script, run against both sides
    script = bundle(p)["checks/find_missing_rows.py"]
    (tmp_path / "find.py").write_text(script, encoding="utf-8")
    wh = duckdb.connect(str(tmp_path / "wh.duckdb"))
    wh.execute("CREATE SCHEMA bronze")
    for t in d.silver:
        key = "order_id" if t.table == "orders" else "customer_id"
        wh.execute(f'CREATE TABLE bronze."{t.bronze_name}" ("{key}" BIGINT)')
        wh.execute(f'INSERT INTO bronze."{t.bronze_name}" VALUES '
                   f'({10 if key == "order_id" else 1})')
    wh.close()
    done = subprocess.run([sys.executable, "find.py"], cwd=tmp_path, capture_output=True,
                          text=True, env={**os.environ, "DW_WAREHOUSE": "wh.duckdb",
                                          "DW_SOURCE_SHOP": json.dumps({
                                              "host": LIVE["server"], "port": LIVE["port"],
                                              "user": LIVE["username"],
                                              "password": LIVE["password"]})})
    assert done.returncode == 1, done.stdout + done.stderr
    assert "MISSING  shop.dww_test.orders: 1 of 2" in done.stdout, done.stdout
    with admin.cursor() as cur:
        cur.execute("DROP DATABASE dww_test")
    admin.close()
