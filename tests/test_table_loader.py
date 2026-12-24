"""sources/load_tables.py: a whole warehouse from tables and files, with nothing but the zip."""
import csv
import importlib.util
import os
import sys
import types

import duckdb
import pytest
import test_warehouse_tool as W
import v09_scenarios as V
from test_phase3 import demo_samples

from dwwizard import table_loader
from dwwizard.design import build_design
from dwwizard.ingest import data_file
from dwwizard.ingest.csv_schema import parse_csv_file
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import Naming, Project, SourceInfo
from dwwizard.sample import run_test
from dwwizard.suggest import suggest


def named(schema, **kw) -> Project:
    names = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                      for t in schema.tables})
    return Project(schema=schema, suggestions=suggest(schema), naming=Naming(**names),
                   target="duckdb", **kw)


def start(folder, p, sections: str):
    W.write(folder, p)
    (folder / "settings" / "dev.toml").write_text(W.SETTINGS + sections)
    code, said = W.tool(folder, "deploy", "--env", "dev", "--yes")
    assert code == 0, said


def load(folder, ok=True):
    code, said = W.tool(folder, "load", "--env", "dev")
    assert (code == 0) is ok, said
    return said


# ---------------------------------------------------------------- the demo, start to finish
def test_the_demo_becomes_a_filled_warehouse_with_four_commands(tmp_path):
    import dwwizard
    from pathlib import Path
    p = named(parse_csv_file(str(Path(dwwizard.__file__).parent / "samples" /
                                 "logistics_schema.csv"), "tms"),
              sources={"tms": SourceInfo(kind="demo")})
    W.write(tmp_path, p)
    code, said = W.tool(tmp_path, "setup", "--env", "dev", typed="n\ndev.duckdb\n\n\ny\n\n")
    assert code == 0 and "Orders.csv" in said, said
    code, said = W.tool(tmp_path, "check", "--env", "dev")
    assert code == 0 and "ok       tms.Orders: Orders.csv" in said, said
    assert W.tool(tmp_path, "deploy", "--env", "dev", "--yes")[0] == 0
    said = load(tmp_path, ok=False)         # the demo has one order without a date, on purpose
    assert "tms.Orders: " in said and "rows from Orders.csv" in said
    assert "! OrderDt: 1 value(s) do not fit" in said and "Gold was loaded" in said
    want = {t.name: t.rows for t in run_test(p, build_design(p), demo_samples()).tables
            if t.layer == "gold" and t.name != "gold.dim_date"}
    assert want and sum(want.values()) > 20
    assert {n: W.ask(tmp_path, f"SELECT COUNT(*) FROM {n}")[0][0] for n in want} == want
    load(tmp_path, ok=False)    # the same files again change nothing
    assert {n: W.ask(tmp_path, f"SELECT COUNT(*) FROM {n}")[0][0] for n in want} == want


# ---------------------------------------------------------------- databases
@pytest.fixture
def shop(tmp_path):
    """A source database, the V.project warehouse, and settings that join them."""
    src = tmp_path / "src.duckdb"
    with duckdb.connect(str(src)) as con:
        con.execute("CREATE SCHEMA dbo; CREATE TABLE dbo.\"Customers\" (\"CustomerID\" INT, "
                    "\"FullName\" VARCHAR); CREATE TABLE dbo.\"Orders\" (\"OrderID\" INT, "
                    "\"CustomerID\" INT, \"OrderDate\" DATE, \"Amount\" DECIMAL(10,2), "
                    "\"Status\" VARCHAR, \"UpdatedAt\" TIMESTAMP);"
                    "INSERT INTO dbo.\"Customers\" VALUES (1, 'Ann'), (2, 'Bob')")
        con.executemany("INSERT INTO dbo.\"Orders\" VALUES (?, ?, ?, ?, ?, ?)", W.ORDERS)
    p = V.project("duckdb")
    p.checks, p.output.bronze_keep_days = [], None
    for name in ("shop", "crm"):
        p.sources[name] = SourceInfo(kind="db", connection={"kind": "duckdb", "path": str(src)})
    start(tmp_path, p, "".join(f'\n[source.{n}]\npath = "src.duckdb"\n' for n in ("shop", "crm")))
    return tmp_path


def change(folder, sql):
    with duckdb.connect(str(folder / "src.duckdb")) as con:
        con.execute(sql)


def test_changes_are_added_and_full_copies_replaced(shop):
    said = load(shop)
    assert "shop.Orders: 3 rows" in said and "crm.Customers: 2 rows" in said
    assert W.ask(shop, "SELECT COUNT(*), SUM(amount) FROM gold.fact_order") == [(3, 60)]
    change(shop, "INSERT INTO dbo.\"Orders\" VALUES (4, 2, '2026-03-02', 5, 'ok', '2026-03-02'); "
                 "UPDATE dbo.\"Orders\" SET \"Amount\" = 31, \"UpdatedAt\" = '2026-03-02' WHERE "
                 "\"OrderID\" = 3; DELETE FROM dbo.\"Customers\" WHERE \"CustomerID\" = 2")
    said = load(shop)
    assert "shop.Orders: 2 rows changed since 2026-02-28 23:50" in said, said
    assert W.ask(shop, "SELECT COUNT(*) FROM bronze.shop__dbo__orders") == [(5,)]
    assert W.ask(shop, "SELECT order_id, amount FROM gold.fact_order ORDER BY 1") == [
        (1, 10), (2, 20), (3, 31), (4, 5)]
    assert W.ask(shop, "SELECT customer_id FROM gold.dim_customer WHERE is_deleted") == [(2,)]


def test_an_empty_source_never_empties_bronze(shop):
    load(shop)
    change(shop, 'DELETE FROM dbo."Customers"')
    said = load(shop, ok=False)
    assert "FAILED crm.Customers: the source sent no rows. Bronze was left as it was" in said
    assert "shop.Orders: " in said and "gold was not loaded" in said
    assert W.ask(shop, "SELECT COUNT(*) FROM bronze.crm__dbo__customers") == [(2,)]
    assert W.ask(shop, "SELECT COUNT(*) FROM gold.dim_customer WHERE is_deleted") == [(0,)]


def test_a_column_that_went_away_is_named_and_nothing_is_lost(shop):
    load(shop)
    change(shop, 'ALTER TABLE dbo."Customers" DROP COLUMN "FullName"')
    code, said = W.tool(shop, "check", "--env", "dev")
    assert code == 1 and "PROBLEM  crm.Customers" in said and "FullName" in said
    load(shop, ok=False)
    assert W.ask(shop, "SELECT COUNT(*) FROM bronze.crm__dbo__customers") == [(2,)]


def test_a_source_without_settings_is_left_to_you(shop):
    text = (shop / "settings" / "dev.toml").read_text().split("[source.crm]")[0]
    (shop / "settings" / "dev.toml").write_text(text)
    with W.opened(shop) as con:
        con.execute("INSERT INTO bronze.crm__dbo__customers VALUES (9, 'Mine')")
    said = load(shop)
    assert "crm: no [source.crm]" in said
    assert W.ask(shop, "SELECT full_name FROM gold.dim_customer WHERE customer_id = 9") == [("Mine",)]


# ---------------------------------------------------------------- files
def file_project(text: str, mode=None, name="sales.csv") -> Project:
    schema, _, _, files = data_file.load(name, text.encode() if isinstance(text, str) else text,
                                         "till")
    p = named(schema, sources={"till": SourceInfo(kind="file", files=files)})
    if mode:
        p.extracts = {"till": mode}
    return p


ODD = ["plain", 'say "hi", ok', "two\nlines", "\\N", "~x", "Zoë 東京", "  spaced  "]


def test_text_arrives_exactly_as_written(tmp_path):
    p = file_project("Sale ID,Note\n1,x\n2,y\n")
    start(tmp_path, p, '\n[source.till]\nfolder = "in"\n')
    (tmp_path / "in").mkdir()
    with (tmp_path / "in" / "Sales.CSV").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["note", "Extra", "Sale ID"])        # other order, other case, one more
        w.writerows([t, "e", i] for i, t in enumerate(ODD + [""]))
    said = load(tmp_path)
    assert "columns the design does not use: Extra" in said
    table = W.ask(tmp_path, "SELECT table_name FROM information_schema.tables WHERE "
                            "table_schema = 'bronze'")[0][0]
    got = W.ask(tmp_path, f'SELECT "Note" FROM bronze.{table} ORDER BY CAST("Sale ID" AS INT)')
    assert [r[0] for r in got] == ODD + [None]


def test_daily_files_are_added_once_and_a_full_file_is_replaced(tmp_path):
    text = "Sale ID,Amount\n1,5\n2,6\n"
    for mode, want in (("changes", 3), ("full", 1)):
        folder = tmp_path / mode
        folder.mkdir()
        start(folder, file_project(text, mode), "\n[source.till]\n")
        box = folder / "data" / "till"
        box.mkdir(parents=True)
        (box / "sales_2026-03-01.csv").write_text(text)
        (box / "sales_target.csv").write_text("nothing,to,do\n")      # another table's file
        load(folder)
        later = box / "sales_2026-03-02.csv"
        later.write_text("Sale ID,Amount\n3,7\n")
        os.utime(later, (2e9, 2e9))
        said = load(folder)
        assert "1 rows from sales_2026-03-02.csv" in said
        table = W.ask(folder, "SELECT table_name FROM information_schema.tables WHERE "
                              "table_schema = 'bronze'")[0][0]
        assert W.ask(folder, f"SELECT COUNT(*) FROM bronze.{table}") == [(want,)]
        if mode == "changes":
            assert "nothing new" in load(folder)


def test_excel_missing_files_and_missing_columns(tmp_path):
    import io

    import openpyxl
    book = openpyxl.Workbook()
    book.active.title = "Q1"
    for row in (["Sale ID", "Sold On"], [1, "2026-03-01"], [2, None]):
        book.active.append(row)
    raw = io.BytesIO()
    book.save(raw)
    start(tmp_path, file_project(raw.getvalue(), name="book.xlsx"), "\n[source.till]\n")
    said = load(tmp_path, ok=False)
    assert "no file book.xlsx in" in said
    box = tmp_path / "data" / "till"
    box.mkdir(parents=True)
    (box / "book.xlsx").write_bytes(raw.getvalue())
    assert "2 rows from book.xlsx" in load(tmp_path)
    book.active["B1"] = "Sold"
    book.save(box / "book.xlsx")
    assert "book.xlsx has no column Sold On" in load(tmp_path, ok=False)


def test_values_that_do_not_fit_are_counted_not_hidden(tmp_path):
    p = V.project("duckdb")
    p.checks, p.sources = [], {n: SourceInfo(kind="csv") for n in ("shop", "crm")}
    p.extracts = {}
    start(tmp_path, p, "\n[source.shop]\n[source.crm]\n")
    for n, t in (("crm/Customers", "CustomerID,FullName\n1,Ann\n"),
                 ("shop/Orders", "OrderID,CustomerID,OrderDate,Amount,Status,UpdatedAt\n"
                                 "1,1,2026-03-01,12.50,ok,2026-03-01T08:00:00Z\n"
                                 "2,1,soon,a lot,ok,\n")):
        (tmp_path / "data" / n.split("/")[0]).mkdir(parents=True)
        (tmp_path / "data" / f"{n}.csv").write_text(t)
    said = load(tmp_path)
    assert "! OrderDate: 1 value(s) do not fit its type and were left empty" in said
    assert "! Amount: 1 value(s)" in said and "a lot" not in said
    assert W.ask(tmp_path, "SELECT COUNT(*), SUM(amount) FROM gold.fact_order")[0] == (2, 12.5)


# ---------------------------------------------------------------- without the engines
@pytest.fixture
def module(tmp_path, monkeypatch):
    W.write(tmp_path, V.project("duckdb"))
    monkeypatch.delitem(sys.modules, "warehouse", raising=False)
    spec = importlib.util.spec_from_file_location("lt", tmp_path / table_loader.PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    yield m
    sys.modules.pop("warehouse", None)
    sys.path.remove(str(tmp_path))


@pytest.mark.parametrize("engine,want", [
    ("sqlserver", "SELECT [a%], [d] FROM [s].[t] WHERE [d] >= ? OR [d] IS NULL"),
    ("postgres", 'SELECT "a%%", "d" FROM "s"."t" WHERE "d" >= %s OR "d" IS NULL'),
    ("mysql", "SELECT `a%%`, `d` FROM `s`.`t` WHERE `d` >= %s OR `d` IS NULL"),
    ("oracle", 'SELECT "a%", "d" FROM "s"."t" WHERE "d" >= :1 OR "d" IS NULL')])
def test_the_query_per_engine(module, engine, want):
    t = {"engine": engine, "schema": "s", "table": "t", "newest": "d",
         "columns": [("a%", "varchar"), ("d", "datetime")]}
    assert module.query(t, "x") == (want, ["x"])
    assert "%%" not in module.query(t, None)[0]


def test_sql_server_source_is_opened_read_only(module, monkeypatch):
    seen = {}
    fake = types.ModuleType("pyodbc")
    fake.connect = lambda text, **kw: seen.update(text=text, **kw)
    monkeypatch.setitem(sys.modules, "pyodbc", fake)
    monkeypatch.setenv("PW", "p;w}")
    module.connect("sqlserver", {"server": "s", "database": "d", "login": "sql", "user": "u",
                                 "password_from": "env:PW"}, "shop")
    assert seen["readonly"] is True and "ApplicationIntent=ReadOnly" in seen["text"]
    assert "PWD={p;w}}}" in seen["text"]
    with pytest.raises(Exception, match="env:NAME"):
        module.connect("sqlserver", {"server": "s", "database": "d", "login": "sql",
                                     "password_from": "hunter2"}, "shop")


def test_only_where_it_is_needed():
    assert table_loader.PATH in bundle_files(V.project("tsql")) or \
        V.project("tsql").output.output == "pipeline"
    for target, output, there in (("tsql", "sql", True), ("tsql", "dbt", True),
                                  ("tsql", "pipeline", False), ("fabric", "pipeline", False),
                                  ("duckdb", "pipeline", True), ("spark", "sql", False)):
        p = V.project(target)
        p.output.output = output
        assert (table_loader.PATH in bundle_files(p)) is there, (target, output)


@pytest.mark.skipif(not os.environ.get("DWW_PG_DSN"), reason="needs a live Postgres")
def test_postgres_for_real(tmp_path, monkeypatch):
    import psycopg
    info = psycopg.conninfo.conninfo_to_dict(os.environ["DWW_PG_DSN"])
    with psycopg.connect(os.environ["DWW_PG_DSN"], autocommit=True) as con:
        con.execute("DROP SCHEMA IF EXISTS dbo CASCADE; CREATE SCHEMA dbo; "
                    'CREATE TABLE dbo."Customers" ("CustomerID" int, "FullName" text); '
                    'CREATE TABLE dbo."Orders" ("OrderID" int, "CustomerID" int, "OrderDate" date,'
                    ' "Amount" numeric(10,2), "Status" text, "UpdatedAt" timestamptz); '
                    "INSERT INTO dbo.\"Customers\" VALUES (1, 'Ann'), (2, 'Bob')")
        for r in W.ORDERS:
            con.execute('INSERT INTO dbo."Orders" VALUES (%s, %s, %s, %s, %s, %s)', r)
        try:
            p = V.project("duckdb")
            p.checks = []
            where = {"kind": "postgres", "server": info["host"]}
            p.sources = {n: SourceInfo(kind="db", connection=where) for n in ("shop", "crm")}
            section = (f'server = "{info["host"]}"\nport = {info.get("port", 5432)}\n'
                       f'database = "{info["dbname"]}"\nuser = "{info["user"]}"\n')
            start(tmp_path, p, "".join(f"\n[source.{n}]\n{section}" for n in ("shop", "crm")))
            assert "crm.Customers: 2 rows" in load(tmp_path)
            con.execute('INSERT INTO dbo."Orders" VALUES (4, 2, \'2026-03-02\', 5, \'ok\', '
                        "'2026-03-02 01:00+00')")
            said = load(tmp_path)
            assert "changed since" in said
            assert W.ask(tmp_path, "SELECT COUNT(*) FROM gold.fact_order") == [(4,)]
        finally:
            con.execute("DROP SCHEMA dbo CASCADE")
