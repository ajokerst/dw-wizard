"""Fact types: transaction, accumulating snapshot, current state, periodic snapshot, factless."""
import datetime as dt

import duckdb
import pytest

from dwwizard.design import build_design
from dwwizard.ingest.csv_schema import parse_csv_text
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import FactSettings, Naming, Project
from dwwizard.sample import SampleTable, load_bronze, run_test
from dwwizard.sqlgen import finalize, gold_ddl, gold_loads, qt, schema_ddl, silver_views
from dwwizard.suggest import suggest

CSV = (
    "source,schema_name,table_name,column_name,data_type,is_nullable,is_primary_key,"
    "references_table,references_column\n"
    "wms,dbo,customers,customer_id,int,N,Y,,\n"
    "wms,dbo,customers,customer_name,varchar(50),Y,N,,\n"
    "wms,dbo,warehouses,warehouse_id,int,N,Y,,\n"
    "wms,dbo,warehouses,warehouse_name,varchar(50),Y,N,,\n"
    "wms,dbo,products,product_id,int,N,Y,,\n"
    "wms,dbo,products,product_name,varchar(50),Y,N,,\n"
    # accumulating: one row per shipment, milestone dates fill in over time
    "wms,dbo,shipments,shipment_id,int,N,Y,,\n"
    "wms,dbo,shipments,customer_id,int,N,N,customers,customer_id\n"
    "wms,dbo,shipments,ordered_date,date,N,N,,\n"
    "wms,dbo,shipments,picked_date,date,Y,N,,\n"
    "wms,dbo,shipments,delivered_date,date,Y,N,,\n"
    "wms,dbo,shipments,weight_kg,\"decimal(10,2)\",Y,N,,\n"
    # current state: one row per product and warehouse, overwritten in place
    "wms,dbo,stock_on_hand,product_id,int,N,Y,products,product_id\n"
    "wms,dbo,stock_on_hand,warehouse_id,int,N,Y,warehouses,warehouse_id\n"
    "wms,dbo,stock_on_hand,quantity_on_hand,int,N,N,,\n"
    # transaction
    "wms,dbo,receipts,receipt_id,int,N,Y,,\n"
    "wms,dbo,receipts,product_id,int,N,N,products,product_id\n"
    "wms,dbo,receipts,received_date,date,N,N,,\n"
    "wms,dbo,receipts,quantity,int,N,N,,\n"
    # periodic: month in the key, a balance measure
    "wms,dbo,monthly_balances,product_id,int,N,Y,products,product_id\n"
    "wms,dbo,monthly_balances,month_start,date,N,Y,,\n"
    "wms,dbo,monthly_balances,closing_balance,int,N,N,,\n"
    # factless: who attended what, no measures
    "wms,dbo,inspections,inspection_id,int,N,Y,,\n"
    "wms,dbo,inspections,warehouse_id,int,N,N,warehouses,warehouse_id\n"
    "wms,dbo,inspections,product_id,int,N,N,products,product_id\n"
    "wms,dbo,inspections,inspected_date,date,N,N,,\n"
)

SH, SOH = "wms.dbo.shipments", "wms.dbo.stock_on_hand"


def samples(delivered=None, qty=40):
    return {
        "wms.dbo.customers": SampleTable(columns=["customer_id", "customer_name"], rows=[[1, "Acme"]]),
        "wms.dbo.warehouses": SampleTable(columns=["warehouse_id", "warehouse_name"], rows=[[1, "East"]]),
        "wms.dbo.products": SampleTable(columns=["product_id", "product_name"], rows=[[1, "Pallet"]]),
        SH: SampleTable(columns=["shipment_id", "customer_id", "ordered_date", "picked_date", "delivered_date",
             "weight_kg"], rows=[[1, 1, "2026-03-01", "2026-03-03", delivered, "10.00"],
             [2, 1, "2026-03-02", None, None, "4.00"]]),
        SOH: SampleTable(columns=["product_id", "warehouse_id", "quantity_on_hand"], rows=[[1, 1, qty]]),
        "wms.dbo.receipts": SampleTable(columns=["receipt_id", "product_id", "received_date",
                                         "quantity"], rows=[[1, 1, "2026-03-01", 5]]),
        "wms.dbo.monthly_balances": SampleTable(columns=["product_id", "month_start",
                                                 "closing_balance"], rows=[[1, "2026-03-01", 40]]),
        "wms.dbo.inspections": SampleTable(columns=["inspection_id", "warehouse_id", "product_id",
                                            "inspected_date"], rows=[[1, 1, 1, "2026-03-04"]]),
    }


def project(target="duckdb", **facts):
    schema = parse_csv_text(CSV)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    p = Project(schema=schema, suggestions=suggest(parse_csv_text(CSV)),
                naming=Naming(**naming), target=target)
    p.facts = {k: FactSettings(**v) for k, v in facts.items()}
    return p


def build(p, d, con, batch):
    """Replace bronze with this batch (as a full reload would) and run the gold loads."""
    for x in d.silver:
        con.execute(f"DELETE FROM {qt('bronze', x.bronze_name)}")
    load_bronze(con, d, batch, [], [])
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))


def fresh(p):
    d = build_design(p)
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, samples(), [], [])
    views, _ = silver_views(d, p)
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    return d, con


def gold(d, name):
    return next(g for g in d.gold if g.name == name)


# ---------------------------------------------------------------- detection
def test_rules_detect_each_fact_type():
    by = {t.table: t for t in suggest(parse_csv_text(CSV)).tables}
    assert by["shipments"].fact_type == "accumulating_snapshot"
    assert by["stock_on_hand"].fact_type == "current_state"
    assert by["receipts"].fact_type == "transaction"
    assert by["monthly_balances"].fact_type == "periodic_snapshot"
    assert by["inspections"].fact_type == "factless"
    assert any("milestone" in r.lower() for r in by["shipments"].reasons)


def test_override_wins_over_rules():
    d = build_design(project(**{SH: {"fact_type": "transaction"}}))
    g = gold(d, "fact_shipment")
    assert g.fact_type == "transaction"
    assert not [c for c in g.columns if c.name.startswith("days_")]


# ---------------------------------------------------------------- accumulating snapshot
def test_accumulating_snapshot_updates_rows_and_counts_lag_days():
    p = project()
    d, con = fresh(p)
    g = gold(d, "fact_shipment")
    assert g.load_mode == "upsert"
    assert [c.name for c in g.columns if c.name.startswith("days_")] == \
        ["days_ordered_date_to_picked_date", "days_picked_date_to_delivered_date",
         "days_ordered_date_to_delivered_date"]
    build(p, d, con, samples())
    rows = con.execute('SELECT shipment_id, delivered_date, days_ordered_date_to_picked_date, '
                       'days_picked_date_to_delivered_date FROM gold.fact_shipment '
                       'ORDER BY shipment_id').fetchall()
    assert rows == [(1, None, 2, None), (2, None, None, None)]
    # the delivery lands: the same row is updated, no second row
    build(p, d, con, samples(delivered="2026-03-07"))
    rows = con.execute('SELECT shipment_id, delivered_date, days_picked_date_to_delivered_date, '
                       'delivered_date_key FROM gold.fact_shipment ORDER BY shipment_id').fetchall()
    assert rows == [(1, dt.date(2026, 3, 7), 4, 20260307), (2, None, None, -1)]


# ---------------------------------------------------------------- current state
def test_current_state_overwrites_in_place():
    p = project()
    d, con = fresh(p)
    assert gold(d, "fact_stock_on_hand").load_mode == "upsert"
    build(p, d, con, samples(qty=40))
    build(p, d, con, samples(qty=25))
    assert con.execute("SELECT quantity_on_hand FROM gold.fact_stock_on_hand").fetchall() == [(25,)]


def test_current_state_snapshot_each_load_keeps_one_row_per_day():
    p = project(**{SOH: {"snapshot_each_load": True}})
    d, con = fresh(p)
    g = gold(d, "fact_stock_on_hand")
    assert "snapshot_date" in g.grain
    build(p, d, con, samples(qty=40))
    build(p, d, con, samples(qty=25))        # same day: the capture is corrected
    rows = con.execute("SELECT snapshot_date, snapshot_date_key, quantity_on_hand "
                       "FROM gold.fact_stock_on_hand").fetchall()
    today = con.execute("SELECT CAST(CURRENT_TIMESTAMP AS DATE)").fetchone()[0]
    assert rows == [(today, int(today.strftime("%Y%m%d")), 25)]


def test_periodic_with_period_in_key_is_one_row_per_period():
    p = project()
    d, con = fresh(p)
    g = gold(d, "fact_monthly_balance")
    assert g.fact_type == "periodic_snapshot"
    assert ("month_start", "month_start_key") in g.date_keys       # reaches dim_date
    assert "snapshot_date" not in [c.name for c in g.columns]
    build(p, d, con, samples())
    build(p, d, con, samples())
    assert con.execute("SELECT COUNT(*) FROM gold.fact_monthly_balance").fetchone()[0] == 1


def test_facts_follow_the_source_unless_append_only():
    d = build_design(project())
    assert gold(d, "fact_receipt").load_mode == "upsert"
    log = build_design(project(**{"wms.dbo.receipts": {"append_only": True}}))
    assert gold(log, "fact_receipt").append_only
    assert gold(d, "fact_inspection").fact_type == "factless"


# ---------------------------------------------------------------- every target
@pytest.mark.parametrize("target", ["tsql", "fabric", "spark", "duckdb"])
def test_all_targets_render(target):
    p = project(target, **{SOH: {"snapshot_each_load": True}})
    files = bundle_files(p)
    gold_sql = "\n".join(v for k, v in files.items() if k.endswith((".sql", ".py", ".ipynb")))
    assert "days_ordered_date_to_picked_date" in gold_sql
    assert "update changed rows" in gold_sql or "WHEN MATCHED" in gold_sql
    if target in ("tsql", "fabric"):
        assert "DATEDIFF(DAY" in gold_sql
    doc = files["docs/design.md"]
    assert "accumulating snapshot" in doc


def test_run_test_runs_clean_with_two_batches():
    p = project(**{SOH: {"snapshot_each_load": True}})
    d = build_design(p)
    rep = run_test(p, d, samples(), samples2=samples(delivered="2026-03-07", qty=25))
    assert not [s.error for s in rep.steps if not s.ok], [s.error for s in rep.steps if not s.ok]
