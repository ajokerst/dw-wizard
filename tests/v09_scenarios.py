"""Daily loads end to end (v0.9), one script for two engines: tests/test_v09_daily.py runs it
on DuckDB, tests/live_sqlserver_check.py runs the same steps on a real SQL Server.

It plays the generated pipeline by hand: the Lookup and Copy queries are the ones in the
pipeline file, then gold loads, the checks gate runs, and bronze is cleaned up.
"""
from __future__ import annotations

import datetime as dt
import json

from dwwizard.design import build_design
from dwwizard.ingest.csv_schema import parse_csv_text
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import (Check, FactSettings, Metric, Naming, Project, Question, Rule,
                              SourceInfo)
from dwwizard.suggest import suggest

CSV = """source,schema_name,table_name,column_name,data_type,is_nullable,is_primary_key,references_table,references_column
crm,dbo,Customers,CustomerID,int,N,Y,,
crm,dbo,Customers,FullName,varchar(40),Y,N,,
shop,dbo,Orders,OrderID,int,N,Y,,
shop,dbo,Orders,CustomerID,int,Y,N,Customers,CustomerID
shop,dbo,Orders,OrderDate,date,Y,N,,
shop,dbo,Orders,Amount,"decimal(10,2)",Y,N,,
shop,dbo,Orders,Status,varchar(10),Y,N,,
shop,dbo,Orders,UpdatedAt,datetime2,Y,N,,
"""
NO_CANCELLED = Rule(id="f", table="shop.dbo.orders", kind="filter", column="Status", op="<>",
                    value="X")


METRICS = [Metric(id="a", name="Sales", kind="sum", table="fact_order", column="amount"),
           Metric(id="b", name="Orders", kind="count", table="fact_order"),
           Metric(id="c", name="Average order", kind="ratio", top="a", bottom="b"),
           Metric(id="d", name="Customers", kind="count_distinct", table="fact_order",
                  column="customer_key")]
QUESTIONS = [Question(id="q", text="Sales per customer?", metrics=["a", "c"],
                      by=["dim_customer.full_name"])]


def project(target: str, rules=()) -> Project:
    schema = parse_csv_text(CSV)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    p = Project(schema=schema, suggestions=suggest(parse_csv_text(CSV)),
                naming=Naming(**naming), target=target, rules=list(rules),
                kind_overrides={"crm.dbo.customers": "dimension", "shop.dbo.orders": "fact"})
    # The gate's pipeline text is SQL Server either way; the source is a SQL Server table.
    p.sources = {"shop": SourceInfo(kind="db", connection={"kind": "sqlserver"}),
                 "crm": SourceInfo(kind="db", connection={"kind": "sqlserver"})}
    p.extracts = {"crm": "full", "shop": "changes"}
    p.facts = {"shop.dbo.orders": FactSettings(compare_days=30)}
    p.checks = [Check(id="amount_ok", table="gold.fact_order", kind="range",
                      columns=["amount"], min="0")]
    p.output.output = "pipeline"
    p.output.bronze_keep_days = 30
    return p


def copy_queries() -> tuple[str, str, str, str]:
    """(lookup query, pre-copy script, source query, placeholder) from the ADF pipeline."""
    files = bundle_files(project("tsql"))
    acts = json.loads(files["pipeline/adf/pipeline/pl_load_warehouse.json"])[
        "properties"]["activities"]
    look = next(a for a in acts if a["name"].startswith("Newest"))
    copy = next(a for a in acts if a["type"] == "Copy" and
                any(x["activity"] == look["name"] for x in a["dependsOn"]))
    props = copy["typeProperties"]
    return (look["typeProperties"]["source"]["sqlReaderQuery"], props["sink"]["preCopyScript"],
            props["source"]["sqlReaderQuery"]["value"],
            "@{if(empty(pipeline().parameters.reload_from), activity('%s').output.firstRow."
            "since_value, pipeline().parameters.reload_from)}" % look["name"])


def run(engine) -> list[str]:
    """Play four days. `engine` offers target, files(path list), native(T-SQL), ask(SQL that
    both engines know), insert(table, rows), gate(files) and clean_up(files)."""
    bad: list[str] = []

    def check(label: str, got, want) -> None:
        if got != want:
            bad.append(f"{label}: got {got}, expected {want}")

    lookup, before_copy, query, hole = copy_queries()
    p = project(engine.target)
    d, files = build_design(p), bundle_files(p)
    bronze = next(s for s in d.silver if s.source == "shop").bronze_name
    people = next(s for s in d.silver if s.source == "crm").bronze_name
    engine.setup(files)
    engine.native("CREATE TABLE [dbo].[Orders] ([OrderID] INT, [CustomerID] INT, [OrderDate] "
                  "DATE, [Amount] DECIMAL(10, 2), [Status] VARCHAR(10), [UpdatedAt] DATETIME2(6))")
    base = dt.datetime(2026, 3, 1, 8, 0, 0, 123000)

    def put(i, customer, day, amount, status, at) -> None:
        engine.native(f"DELETE FROM [dbo].[Orders] WHERE [OrderID] = {i}")
        engine.insert("dbo", "Orders", [[i, customer, day, amount, status, at]])

    def daily(customers: list, files: dict) -> int:
        engine.native(f"DELETE FROM [bronze].[{people}]")
        engine.insert("bronze", people, customers)
        since = engine.native(lookup)[0][0]
        engine.native(before_copy)
        rows = [list(r) for r in engine.native(query.replace(hole, str(since)))]
        if rows:
            engine.insert("bronze", bronze, rows)
        engine.load(files)
        return len(rows)

    def facts():
        return [(r[0], float(r[1])) for r in engine.ask(
            'SELECT "order_id", "amount" FROM "gold"."fact_order" ORDER BY "order_id"')]

    def flags():
        return [(r[0], bool(r[1])) for r in engine.ask(
            'SELECT "customer_id", "is_deleted" FROM "gold"."dim_customer" '
            'WHERE "customer_id" > 0 ORDER BY "customer_id"')]

    ann, bob = [1, "Ann"], [2, "Bob"]
    put(1, 1, dt.date(2025, 6, 1), "10.00", "ok", base - dt.timedelta(days=200))
    put(2, 2, dt.date(2026, 2, 28), "20.00", "ok", base - dt.timedelta(days=1))
    put(3, 1, dt.date(2026, 3, 1), "30.00", "ok", base)
    check("day 1 rows copied", daily([ann, bob], files), 3)
    check("day 1 facts", facts(), [(1, 10.0), (2, 20.0), (3, 30.0)])
    check("day 1 flags", flags(), [(1, False), (2, False)])
    check("day 1 checks pass", engine.gate(files), "")

    # A correction, an old order corrected late, a new order; Bob is gone from the source.
    put(1, 1, dt.date(2025, 6, 1), "11.00", "ok", base + dt.timedelta(days=1))
    put(3, 1, dt.date(2026, 3, 1), "33.00", "ok", base + dt.timedelta(days=1))
    put(4, 2, dt.date(2026, 3, 2), "40.00", "X", base + dt.timedelta(days=1, minutes=5))
    check("day 2 rows copied (order 2 did not change)", daily([ann], files), 3)
    check("day 2 facts", facts(), [(1, 11.0), (2, 20.0), (3, 33.0), (4, 40.0)])
    check("day 2 flags", flags(), [(1, False), (2, True)])

    # An empty extract says nothing about who left.
    daily([], files)
    check("empty extract changes no flag", flags(), [(1, False), (2, True)])

    # Clean-up drops the replaced copies and only those.
    had = engine.ask(f'SELECT COUNT(*) FROM "bronze"."{bronze}"')[0][0]
    engine.clean_up(files)
    left = engine.ask(f'SELECT "OrderID", COUNT(*) FROM "bronze"."{bronze}" GROUP BY "OrderID" '
                      'ORDER BY "OrderID"')
    check("bronze after clean-up", [tuple(r) for r in left], [(1, 1), (2, 1), (3, 1), (4, 1)])
    check("bronze had old copies", had > 4, True)
    engine.load(files)
    check("facts after clean-up", facts(), [(1, 11.0), (2, 20.0), (3, 33.0), (4, 40.0)])

    # A filter rule added later; Bob is back.
    ruled = bundle_files(project(engine.target, [NO_CANCELLED]))
    engine.setup(ruled)
    daily([ann, bob], ruled)
    check("the filter rule removed the loaded order", facts(), [(1, 11.0), (2, 20.0), (3, 33.0)])
    check("returned customer", flags(), [(1, False), (2, False)])

    # A bad amount fails the run, after gold has it.
    put(5, 1, dt.date(2026, 3, 4), "-5.00", "ok", base + dt.timedelta(days=3))
    daily([ann, bob], ruled)
    check("bad row reached gold", facts()[-1], (5, -5.0))
    said = engine.gate(ruled)
    check("the gate failed and named the check", "amount_ok (1)" in said, True)
    return bad
