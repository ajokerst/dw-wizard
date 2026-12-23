"""Type suggestions, data files, and that a converted column behaves in silver and gold."""
import io
import os
import re

import duckdb
import openpyxl
import pytest
import sqlglot
from fastapi.testclient import TestClient

from dwwizard import coltypes
from dwwizard.api import app
from dwwizard.coltypes import count_values, decide, scan_sql
from dwwizard.design import build_design
from dwwizard.ingest import data_file
from dwwizard.ingest.csv_schema import parse_csv_text
from dwwizard.ingest.db_metadata import ConnectionRequest, SourceKind, read_schema
from dwwizard.output import bundle_files
from dwwizard.project import Project
from dwwizard.sample import SampleTable, run_test
from dwwizard.sqlgen import finalize
from dwwizard.suggest import suggest


@pytest.mark.parametrize("name,values,want", [
    ("qty", ["1", "20", None, " 3 "], "int"),
    ("qty", ["1", "70000"], "int"),
    ("big", ["9999999999"], "bigint"),
    ("code", ["00123", "45678"], "varchar(50)"),             # the zeros matter
    ("zip", ["93499", "66673"], "varchar(50)"),              # so do these, one day
    ("phone", ["6145551234"], "varchar(50)"),
    ("amt", ["1.5", "20", "-3.255"], "decimal(18,4)"),
    ("sent", ["2026-01-02", ""], "date"),
    ("sent", ["2026-01-02", "2026-01-02 10:30:00"], "datetime2"),
    ("sent", ["2026-02-30"], "varchar(50)"),                 # not a real day
    ("sent", ["01/02/2026"], "varchar(50)"),                 # day or month first?
    ("sent", ["2026-01-02T10:00:00Z"], "varchar(50)"),       # a cast would drop the zone
    ("at", ["08:30", "23:59:59"], "time"),
    ("is_active", ["0", "1"], "bit"), ("lines", ["0", "1"], "int"),
    ("ok", ["true", "False"], "bit"), ("ok", ["Y", "N"], "varchar(50)"),
    ("sci", ["1e5"], "varchar(50)"), ("mix", ["12", "n/a"], "varchar(50)"),
    ("note", ["caf\u00e9"], "nvarchar(50)"), ("none", ["", None], None),
])
def test_decisions(name, values, want):
    got, _ = decide(name, "nvarchar(max)", count_values(values), complete=True)
    assert got == want


def test_a_sample_never_promises_a_length():
    s = count_values(["abc"] * 100)
    assert decide("note", "nvarchar(max)", count_values(["x" * 40]), complete=True)[0] == "varchar(100)"
    assert decide("note", "nvarchar(max)", s, complete=False)[0] is None
    assert decide("note", "varchar(50)", s, complete=True)[0] is None        # already tight
    assert decide("n", "varchar(50)", count_values(["7"]), complete=False)[0] == "int"


SCHEMA = """table_name,column_name,data_type,is_primary_key,references_table,references_column
customers,customer_id,varchar(50),Y,,
customers,name,varchar(200),N,,
orders,order_id,varchar(50),Y,,
orders,customer_id,varchar(50),N,customers,customer_id
orders,order_date,varchar(50),N,,
orders,amount,varchar(50),N,,
orders,shipped_at,datetime2,N,,
"""


def _samples(cust, order_cust):
    return {"src.dbo.customers": SampleTable(columns=["customer_id", "name"],
                                             rows=[[c, "x"] for c in cust]),
            "src.dbo.orders": SampleTable(
                columns=["order_id", "customer_id", "order_date", "amount", "shipped_at"],
                rows=[[str(i), c, "2026-01-05", "10.50", "2026-01-06 00:00:00"]
                      for i, c in enumerate(order_cust, 1)])}


def test_both_sides_of_a_join_get_one_kind_of_type():
    schema = parse_csv_text(SCHEMA, "src")
    got = {(s.table.split(".")[-1], s.column): s.suggested for s in
           coltypes.from_samples(schema, _samples(["1", "2"], ["1", "2"])).suggestions}
    assert got[("customers", "customer_id")] == got[("orders", "customer_id")] == "int"
    assert got[("orders", "order_date")] == "date" and got[("orders", "shipped_at")] == "date"
    assert got[("orders", "amount")] == "decimal(18,2)"
    rep = coltypes.from_samples(schema, _samples(["1", "0002"], ["1", "2"]))
    got = {(s.table.split(".")[-1], s.column) for s in rep.suggestions}
    assert ("orders", "customer_id") not in got and any("join" in n for n in rep.notes)
    # one side not loaded: nothing to compare with, so no change
    only = {k: v for k, v in _samples(["1"], ["1"]).items() if "orders" in k}
    got = {s.column for s in coltypes.from_samples(schema, only).suggestions}
    assert "customer_id" not in got


def _apply(schema, report):
    for s in report.suggestions:
        t = next(t for t in schema.tables if t.full_name == s.table)
        c = next(c for c in t.columns if c.name == s.column)
        c.source_type, c.data_type = c.source_type or c.data_type, s.suggested


CSV = ("order_id,customer,order_date,amount,qty,code\n1,Ann,2026-01-05,10.50,2,007\n"
       "2,Bob,2026-01-06,20,1,010\n3,Cy,2026-01-07,5.25,4,\n")


def test_data_file_to_gold_with_bad_values_reported():
    client = TestClient(app)
    r = client.post("/api/bronze/datafile?source=shop", files={"file": ("orders.csv", CSV)})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["files"] == {"orders": {"name": "orders.csv", "delimiter": ","}}
    types = {s["column"]: s["suggested"] for s in got["types"]["suggestions"]}
    assert types["order_date"] == "date" and types["amount"] == "decimal(18,2)"
    assert types["code"].startswith("varchar")
    schema = data_file.load("orders.csv", CSV.encode(), "shop")[0]
    assert [c.name for c in schema.tables[0].columns if c.is_primary_key] == ["order_id"]
    rep = coltypes.TypeReport(**got["types"])
    _apply(schema, rep)
    sug = suggest(schema)
    assert "amount" in sug.tables[0].measures           # step 2 sees the better types
    p = Project(schema=schema, suggestions=sug, target="duckdb",
                sources={"shop": {"kind": "file", "files": got["files"]}},
                kind_overrides={"shop.files.orders": "fact"})
    d = build_design(p)
    s = d.silver[0]
    assert {t.base for _, t, _ in s.bronze_columns} == {"varchar"}      # bronze lands text
    assert str(s.col("order_date").ctype) == "date"
    rows = [c.split(",") for c in CSV.strip().split("\n")[1:]] + [["4", "Di", "soon", "", "x", ""]]
    rep2 = run_test(p, d, {"shop.files.orders": SampleTable(
        columns=CSV.split("\n")[0].split(","), rows=[[v or None for v in r] for r in rows])})
    failed = {c.id: c.failures for c in rep2.checks if c.kind == "converts" and c.failures}
    assert failed == {"converts_silver_orders_order_date": 1, "converts_silver_orders_quantity": 1}
    assert not [x for x in rep2.steps if not x.ok]


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "pipeline"),
                                           ("spark", "pipeline"), ("tsql", "dbt"),
                                           ("duckdb", "sql")])
def test_converted_columns_render_everywhere(target, output):
    schema, _, _, files = data_file.load("orders.csv", CSV.encode(), "shop")
    _apply(schema, coltypes.TypeReport(suggestions=[
        coltypes.TypeSuggestion(table="shop.files.orders", column=c, current="nvarchar(4000)",
                                suggested=t, why="") for c, t in
        (("order_date", "date"), ("qty", "int"), ("amount", "decimal(18,2)"))]))
    p = Project(schema=schema, suggestions=suggest(schema), target=target,
                sources={"shop": {"kind": "file", "files": files}})
    p.output.output = output
    got = bundle_files(p)
    text = "\n".join(got.values())
    assert "TRY_CAST(" in text and "NULLIF(TRIM(" in re.sub(r"\s", "", text)
    assert "__CONVERT" not in text and "converts" in text.lower()


def test_blank_and_decimal_text_convert_alike():
    con = duckdb.connect()
    for value, want in (("''", None), ("'  '", None), ("'12'", 12), ("'12.7'", None)):
        sql = finalize(f"SELECT __CONVERT({value}, 'int') AS x", "duckdb")
        assert con.execute(sql).fetchone()[0] == want
    tsql = finalize("SELECT __CONVERT(\"b\".\"x\", 'int') AS x", "tsql", pretty=False)
    assert "TRY_CAST(NULLIF(TRIM([b].[x]), '') AS INT" in tsql


def test_full_scan_agrees_with_counting_the_rows(tmp_path):
    path = tmp_path / "s.duckdb"
    con = duckdb.connect(str(path))
    cols = {"a_id": ["1", "2", "3"], "z": ["007", "1", None], "d": ["2026-01-02", "", "2026-02-03"],
            "m": ["1.25", "3", "-4.5"], "t": ["2026-01-02 10:00", "2026-01-02", None],
            "s": ["1/2/2026", "3/4/2026", "5/6/2026"], "f": ["true", "false", " "],
            "u": ["\u00e9", "b", "c"], "h": ["10:30", "11:00", None], "n": [None, "", " "]}
    con.execute("CREATE TABLE things (" + ", ".join(f'"{c}" VARCHAR' for c in cols)
                + ', "at" TIMESTAMP)')
    for r in zip(*cols.values()):
        con.execute(f"INSERT INTO things VALUES ({', '.join('?' * len(cols))}, "
                    "'2026-01-01 00:00:00')", list(r))
    con.close()
    req = ConnectionRequest(kind="duckdb", source_name="x", path=str(path))
    schema = read_schema(req)
    scanned = coltypes.scan(req, schema)
    by_rows = coltypes.from_samples(schema, {"x.main.things": SampleTable(
        columns=[*cols, "at"], rows=[[*r, "2026-01-01 00:00:00"] for r in zip(*cols.values())])},
        complete=True)
    want = {s.column: (s.suggested, s.why) for s in by_rows.suggestions}
    assert {s.column: (s.suggested, s.why) for s in scanned.suggestions} == want
    assert want["a_id"][0] == "int" and want["at"][0] == "date"
    assert scanned.notes == by_rows.notes


@pytest.mark.parametrize("kind,dialect", [(SourceKind.SQLSERVER, "tsql"), (SourceKind.FABRIC, "tsql"),
                                          (SourceKind.POSTGRES, "postgres"),
                                          (SourceKind.DUCKDB, "duckdb")])
def test_scan_only_selects_counts(kind, dialect):
    sql = scan_sql(kind, "dbo", "o]rders", [("a]b", False), ("when", True)])
    tree = sqlglot.parse_one(sql, read=dialect)
    assert isinstance(tree, sqlglot.exp.Select)
    for e in tree.expressions:
        assert isinstance(e.this, (sqlglot.exp.Count, sqlglot.exp.Sum, sqlglot.exp.Max))


def test_excel_sheets_and_messy_files():
    book = openpyxl.Workbook()
    ws = book.active
    ws.title = "Loads"
    for r in (["Load ID", "Miles", "Miles"], [1, 10.0, 2.5], [2, 20.0, 3]):
        ws.append(r)
    book.create_sheet("Empty")
    ws2 = book.create_sheet("Stops")
    ws2.append(["Stop ID"]); ws2.append([5])
    buf = io.BytesIO(); book.save(buf)
    schema, rows, whole, files = data_file.load("tms.xlsx", buf.getvalue(), "x")
    assert [t.name for t in schema.tables] == ["Loads", "Stops"] and whole
    assert [c.name for c in schema.tables[0].columns] == ["Load ID", "Miles", "Miles_2"]
    assert rows["x.files.loads"][1][0] == ["1", "10", "2.5"]
    assert files["Stops"] == {"name": "tms.xlsx", "sheet": "Stops"}
    _, rows, _, files = data_file.load("e.csv", "a;b\n1;caf\u00e9\n2\n".encode("cp1252"), "x")
    assert rows["x.files.e"][1] == [["1", "caf\u00e9"], ["2", None]] and files["e"]["delimiter"] == ";"
    for name, data in (("a.xls", b"x"), ("a.csv", b" "), ("a.xlsx", b"nope")):
        with pytest.raises(data_file.DataFileError):
            data_file.load(name, data, "x")


def test_views_are_offered_only_when_asked(tmp_path):
    path = tmp_path / "v.duckdb"
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE t (id INT); CREATE VIEW v AS SELECT id FROM t")
    con.close()
    for views, want in ((False, ["t"]), (True, ["t", "v"])):
        req = ConnectionRequest(kind="duckdb", path=str(path), include_views=views)
        assert [t.name for t in read_schema(req).tables] == want


@pytest.mark.skipif(not os.environ.get("DWW_PG_DSN"), reason="needs Postgres")
def test_full_scan_on_postgres():
    import psycopg
    con = psycopg.connect(os.environ["DWW_PG_DSN"])
    con.execute("CREATE TEMP TABLE scan_me (id text, z text, d text, m text, s text, f text, "
                "u text, h text, at timestamp)")
    rows = [("1", "007", "2026-01-02", "1.25", "1/2/2026", "true", "\u00e9", "10:30"),
            ("2", "1", "", "-3", "3/4/2026", " ", "b", None)]
    for r in rows:
        con.execute("INSERT INTO scan_me VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'2026-01-01')", r)
    space = con.execute("SELECT nspname FROM pg_namespace WHERE oid = pg_my_temp_schema()"
                        ).fetchone()[0]
    names = ["id", "z", "d", "m", "s", "f", "u", "h"]
    schema = parse_csv_text("schema_name,table_name,column_name,data_type\n" + "".join(
        f"{space},scan_me,{n},text\n" for n in names) + f"{space},scan_me,at,timestamp\n", "pg")
    req = ConnectionRequest(kind="postgres", source_name="pg")
    got = coltypes.scan(req, schema, connection=con)
    want = coltypes.from_samples(schema, {f"pg.{space}.scan_me": SampleTable(
        columns=[*names, "at"], rows=[[*r, "2026-01-01 00:00:00"] for r in rows])}, complete=True)
    assert not [n for n in got.notes if "Could not" in n], got.notes
    assert {(x.column, x.suggested) for x in got.suggestions} == \
        {(x.column, x.suggested) for x in want.suggestions}
