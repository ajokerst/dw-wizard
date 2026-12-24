"""Did everything arrive? Row counts from the source to gold after every load."""
import json

import pytest
import shared_scenarios as S
import sqlglot
import test_table_loader as T
import test_warehouse_tool as W
import v09_scenarios as V
from test_table_loader import change, load, shop, start  # noqa: F401 (shop is a fixture)

from dwwizard import dq, rowcounts
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.project import SourceInfo


def counts(folder):
    run = ("(SELECT run_id FROM ops.run_log WHERE step = 'row counts' ORDER BY started_at DESC "
           "LIMIT 1)")
    return {r[0]: r[1:] for r in W.ask(folder, "SELECT source_table, source_rows, bronze_rows, "
            "not_arrived, older_copies, filtered_out, silver_rows, gold_table, not_in_gold FROM "
            f"ops.row_counts WHERE run_id = {run}")}


def test_every_difference_has_a_reason(shop):
    said = load(shop)
    assert counts(shop) == {
        "crm.dbo.Customers": (2, 2, 0, 0, 0, 2, "gold.dim_customer", 0),
        "shop.dbo.Orders": (3, 3, 0, 0, 0, 3, "gold.fact_order", 0)}
    assert "Row counts" in said and "all in gold.fact_order" in said
    change(shop, "UPDATE dbo.\"Orders\" SET \"Amount\" = 31, \"UpdatedAt\" = '2026-03-02' WHERE "
                 "\"OrderID\" = 3")
    said = load(shop)
    # the old copy of order 3 is left out by silver, not lost
    assert counts(shop)["shop.dbo.Orders"] == (3, 4, 0, 1, 0, 3, "gold.fact_order", 0)
    assert "older or double" in said and "WARNING row counts" not in said
    code, said = W.tool(shop, "counts", "--env", "dev")
    assert code == 0 and "shop.dbo.Orders" in said


def test_a_row_saved_with_an_old_date_is_found_and_copied(shop):
    """The classic hole in copying by date: the row is new, its date is not."""
    load(shop)
    change(shop, "INSERT INTO dbo.\"Orders\" VALUES (9, 1, '2025-01-01', 90, 'ok', '2025-01-01')")
    said = load(shop)
    assert "1 rows of the source were never copied" in said and "copied again" in said, said
    assert W.ask(shop, "SELECT amount FROM gold.fact_order WHERE order_id = 9") == [(90,)]
    assert counts(shop)["shop.dbo.Orders"][2] == 0
    assert "never copied" not in load(shop)


def test_rows_that_left_the_source_are_not_missing(shop):
    load(shop)
    change(shop, "DELETE FROM dbo.\"Orders\" WHERE \"OrderID\" = 1")
    said = load(shop)
    assert "did not arrive" not in said and counts(shop)["shop.dbo.Orders"][2] == 0


def test_rows_that_miss_gold_are_told_and_sent(shop):
    load(shop)
    with W.opened(shop) as con:             # a dimension that loses a row behind our back
        con.execute("INSERT INTO ops.source_rows VALUES ('crm__dbo__customers', 7, now())")
    run = "x"
    with W.opened(shop) as con:
        con.execute("DELETE FROM gold.fact_order WHERE order_id = 2")
        plan = json.loads((shop / "deploy" / "plan.json").read_text())
        con.execute(plan["row_counts"], [run])
        got = {r[0]: r[1:] for r in con.execute(
            "SELECT source_table, not_arrived, not_in_gold FROM ops.row_counts WHERE run_id = 'x'")
            .fetchall()}
    assert got == {"crm.dbo.Customers": (5, 0), "shop.dbo.Orders": (0, 1)}
    with W.opened(shop) as con:             # and the check for it fails
        p = V.project("duckdb")
        d = build_design(p)
        c = next(c for c in dq.suggest_checks(d) if c.id == "complete_gold_fact_order_order_id")
        assert len(con.execute(dq.failing_rows_sql(c, d)).fetchall()) == 1


def test_a_warehouse_from_before_still_loads(shop):
    """Deployed with v0.12: no count tables yet. The load works and says what is wrong."""
    with W.opened(shop) as con:
        con.execute("DROP TABLE ops.source_rows; DROP TABLE ops.row_counts")
    said = load(shop)
    assert "Load finished" in said and "could not be counted" in said


def test_a_filter_rule_is_a_reason(tmp_path):
    p = V.project("duckdb", rules=[V.NO_CANCELLED])
    p.checks, p.output.bronze_keep_days = [], None
    W.write(tmp_path, p)
    (tmp_path / "settings" / "dev.toml").write_text(W.SETTINGS)
    assert W.tool(tmp_path, "deploy", "--env", "dev", "--yes")[0] == 0
    W.fill(tmp_path, [*W.ORDERS, (4, 1, "2026-03-01", 1, "X", "2026-03-01")])
    code, said = W.tool(tmp_path, "load", "--env", "dev")
    assert code == 0 and "1 left out by a rule" in said, said


def test_the_five_cs_get_a_score(shop):
    said = load(shop)
    line = next(x for x in said.splitlines() if "Checks passed:" in x)
    assert "Clean" in line and "Consistent" in line and "Comprehensive" in line


def test_shared_customers_from_two_folders(tmp_path):
    """CSV files of two systems, four commands, one customer dimension."""
    import csv
    p = S.project()
    p.sources = {"crm": SourceInfo(kind="csv"), "erp": SourceInfo(kind="csv")}
    p.extracts = {"crm": "full", "erp": "full"}
    p.contracts.on = True
    p.contracts.sources = {}
    start(tmp_path, p, '\n[source.crm]\nfolder = "crm"\n[source.erp]\nfolder = "erp"\n')
    for key, t in S.samples().items():
        src, _, name = key.split(".")
        (tmp_path / src).mkdir(exist_ok=True)
        with (tmp_path / src / f"{name}.csv").open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(t.columns)
            w.writerows([["" if v is None else v for v in r] for r in t.rows])
    said = load(tmp_path)
    assert W.ask(tmp_path, "SELECT COUNT(*) FROM gold.dim_customer") == [(6,)]
    assert W.ask(tmp_path, "SELECT c.customer_name, SUM(i.invoice_amount) FROM gold.fact_invoices i "
                 "JOIN gold.dim_customer c USING (customer_key) GROUP BY 1 ORDER BY 1") == [
        ("Contoso Foods", 50), ("Only in ERP", 70), ("Unknown", 90)]
    assert "Conformed" in said
    got = counts(tmp_path)
    assert got["erp.dbo.Clients"] == (4, 4, 0, 0, 0, 4, "gold.dim_customer", 0)
    # the contract file and the deploy plan know the shared table too
    assert W.tool(tmp_path, "deploy", "--env", "dev", "--yes")[0] == 0


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_load_all_counts_and_a_pipeline_asks_the_source(target):
    p = V.project(target)
    files = bundle_files(p)
    proc = files["sql/05_load_procedures.sql"]
    assert "INSERT INTO [ops].[row_counts]" in proc and "Rows are missing." in proc
    assert "CREATE TABLE [ops].[source_rows]" in files["sql/01a_run_log.sql"].replace("\n", " ") \
        or "[ops].[source_rows]" in files["sql/01a_run_log.sql"]
    body = next(v for k, v in files.items() if k.endswith(("pl_load_warehouse.json",
                                                           "pipeline-content.json")))
    acts = {a["name"]: a for a in json.loads(body)["properties"]["activities"]}
    look, save = acts["Count rows in shop"], acts["Save row counts of shop"]
    ask = look["typeProperties"]["source"]["sqlReaderQuery"]
    sqlglot.parse_one(ask, read="tsql")
    assert "(SELECT COUNT(*) FROM [dbo].[Orders]) AS [n1]" in ask
    text = save["typeProperties"]["scripts"][0]["text"]["value"]
    assert "@{activity('Count rows in shop').output.firstRow.n1}" in text
    assert "Save row counts of shop" in [x["activity"] for x in acts["Load gold"]["dependsOn"]]
    copy = next(a for a in acts.values() if a["type"] == "Copy" and "orders" in a["name"])
    assert "Count rows in shop" in [x["activity"] for x in copy["dependsOn"]]


def test_ages_turn_the_freshness_checks_on():
    p = V.project("duckdb")
    d = build_design(p)
    assert not [c for c in dq.suggest_checks(d, ages=dq.ages(p)) if c.kind == "freshness"]
    from dwwizard.project import SourcePromise
    p.contracts.sources["shop"] = SourcePromise(max_age_days=2)
    c, = [c for c in dq.suggest_checks(d, ages=dq.ages(p)) if c.kind == "freshness"]
    assert (c.table, c.columns, c.max_age_days, c.enabled) == ("gold.fact_order", ["order_date"], 2, True)
    p.contracts.sources["shop"].any_age = True
    assert not dq.ages(p)
    got = dq.overview(d, p)
    assert [a["name"] for a in got["areas"]] == ["Clean", "Consistent", "Conformed", "Current",
                                                 "Comprehensive"]
    assert {s["name"]: s["dates"] for s in got["sources"]} == {
        "crm": [], "shop": ["gold.fact_order.order_date"]}


def test_every_kind_of_check_belongs_to_one_of_the_five():
    from typing import get_args

    from dwwizard.project import Check
    kinds = set(get_args(Check.model_fields["kind"].annotation))
    assert set(dq.AREA_OF) == kinds and set(dq.AREA_OF.values()) <= set(dq.AREAS)
    assert rowcounts.STEP < 9000 and T
