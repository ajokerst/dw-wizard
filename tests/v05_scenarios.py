"""v0.5 Kimball features as engine-neutral scenarios.

Each scenario gives a project builder, two bronze batches and the expected results after
loading batch 1 then batch 2 (bronze is emptied and reloaded between them, like a full
extract). Queries are DuckDB syntax and are transpiled with sqlgen.finalize for the engine
under test. Used by tests/test_v05_scenarios.py (DuckDB, in pytest) and by
tests/live_sqlserver_check.py and tests/live_spark_check.py (real engines).
"""
from __future__ import annotations

import datetime as dt
import decimal
from dataclasses import dataclass, field
from typing import Callable

from dwwizard.project import ScdChoice
from dwwizard.sample import SampleTable


@dataclass
class Scenario:
    name: str
    project: Callable[[str], object]            # target -> Project
    batch1: Callable[[], dict]
    batch2: Callable[[], dict]
    expect: list[tuple[str, str, list]] = field(default_factory=list)   # label, query, rows


def norm(rows) -> list[tuple]:
    """Engine-neutral values: numbers rounded to 4 places, dates as ISO text."""
    def v(x):
        if isinstance(x, bool) or x is None:
            return x
        if isinstance(x, (decimal.Decimal, float)):
            return round(float(x), 4)
        if isinstance(x, dt.datetime):
            return x.date().isoformat() if x.time() == dt.time() else x.isoformat()
        if isinstance(x, dt.date):
            return x.isoformat()
        return x
    return [tuple(v(x) for x in r) for r in rows]


def _copy(sm: dict) -> dict:
    return {k: SampleTable(columns=list(t.columns), rows=[list(r) for r in t.rows])
            for k, t in sm.items()}


# ------------------------------------------------------------------ SCD 5 / 7, audit, bridge
def _scd_project(target):
    from test_phase3 import make_project
    p = make_project(target)
    p.scd = {"tms.dbo.customers": ScdChoice(type=5, mini=["City", "StateCd"]),
             "tms.dbo.carriers": ScdChoice(type=7, tracked=["CarrierName"])}
    p.keys.audit_dim = True
    return p


def _scd_b1():
    from test_phase3 import demo_samples
    return demo_samples()


def _scd_b2():
    from test_phase3 import demo_samples
    sm = demo_samples()
    sm["tms.dbo.customers"].rows[0][3] = "Akron"
    sm["tms.dbo.carriers"].rows[0][1] = "Fabrikam Freight LLC"
    sm["tms.dbo.ordertags"].rows.append(["5001", "1"])
    return sm


SCD = Scenario("scd", _scd_project, _scd_b1, _scd_b2, [
    ("Type 5 current profile",
     'SELECT p."city" FROM "gold"."dim_customer" AS c JOIN "gold"."dim_customer_profile" AS p '
     'ON p."customer_profile_key" = c."current_customer_profile_key" WHERE c."customer_id" = 1',
     [("Akron",)]),
    ("mini-dimension key as of load",
     'SELECT p."city" FROM "gold"."fact_order" AS f JOIN "gold"."dim_customer_profile" AS p '
     'ON p."customer_profile_key" = f."customer_profile_key" WHERE f."order_id" = 5001',
     [("Columbus",)]),
    ("Type 7 versions share one durable key",
     'SELECT COUNT(*), COUNT(DISTINCT "carrier_durable_key") FROM "gold"."dim_carrier" '
     'WHERE "carrier_id" = 10', [(2, 1)]),
    ("Type 7 current view",
     'SELECT "carrier_name" FROM "gold"."dim_carrier_current" WHERE "carrier_id" = 10',
     [("Fabrikam Freight LLC",)]),
    ("facts find the current row by durable key",
     'SELECT COUNT(*) FROM "gold"."fact_load" AS f LEFT JOIN "gold"."dim_carrier_current" AS c '
     'ON c."carrier_durable_key" = f."carrier_durable_key" WHERE c."carrier_id" IS NULL', [(0,)]),
    ("audit dimension: one row per load",
     'SELECT COUNT(*) FROM "gold"."dim_audit"', [(2,)]),
    ("bridge weights follow the new member",
     'SELECT CAST("weighting_factor" AS DOUBLE) FROM "gold"."bridge_order_tag" '
     'WHERE "order_id" = 5001 ORDER BY 1', [(0.5,), (0.5,)]),
    ("bridge weights add up to 1",
     'SELECT COUNT(*) FROM (SELECT "order_id" FROM "gold"."bridge_order_tag" GROUP BY "order_id" '
     'HAVING ABS(SUM(CAST("weighting_factor" AS DOUBLE)) - 1) > 0.0001) AS x', [(0,)]),
])


# ------------------------------------------------------------------ fact types, junk, readable
def _facts_csv():
    import test_fact_types as T
    import test_junk_dims as J
    return T.CSV + J.FLAGS


def _facts_project(target):
    import test_fact_types as T
    old = T.CSV
    T.CSV = _facts_csv()
    try:
        return T.project(target)
    finally:
        T.CSV = old


def _facts_batch(delivered, qty):
    import test_fact_types as T
    import test_junk_dims as J
    sm = T.samples(delivered=delivered, qty=qty)
    # " A " (padding test) would not fit char(1) on SQL Server: use a clean code here.
    rows = [[("A" if x == " A " else x) for x in r] for r in J.ROWS]
    sm["wms.dbo.receipts"] = SampleTable(columns=list(J.COLS), rows=rows)
    return sm


FACTS = Scenario("facts", _facts_project, lambda: _facts_batch(None, 40),
                 lambda: _facts_batch("2026-03-07", 25), [
    ("accumulating snapshot updated in place, with lag days",
     'SELECT "shipment_id", "delivered_date", "days_ordered_date_to_picked_date", '
     '"days_picked_date_to_delivered_date" FROM "gold"."fact_shipment" ORDER BY 1',
     [(1, "2026-03-07", 2, 4), (2, None, None, None)]),
    ("current state overwritten",
     'SELECT "quantity_on_hand" FROM "gold"."fact_stock_on_hand"', [(25,)]),
    ("junk dimension combinations",
     'SELECT "is_damaged", "returned_flag", "priority_code" FROM "gold"."dim_receipt_flags" '
     'WHERE "is_damaged" <> \'-1\' ORDER BY 1, 2, 3',
     [("No", "No", "A"), ("Unknown", "Unknown", "Unknown"), ("Yes", "Yes", "A")]),
    ("facts link to the junk dimension",
     'SELECT f."receipt_id", j."is_damaged" FROM "gold"."fact_receipt" AS f '
     'JOIN "gold"."dim_receipt_flags" AS j ON j."receipt_flags_key" = f."receipt_flags_key" '
     'ORDER BY 1', [(1, "Yes"), (2, "No"), (3, "Yes"), (4, "Unknown")]),
])


# ------------------------------------------------------------------ allocate + header flags
HDR_FLAGS = ("erp,dbo,invoices,is_credit_note,bit,Y,N,,\n"
             "erp,dbo,invoices,is_rush,bit,Y,N,,\n")


def _grain_project(target):
    import test_grain as G
    old = G.CSV
    G.CSV = G.CSV + HDR_FLAGS
    try:
        return G.project("allocate", target=target)
    finally:
        G.CSV = old


def _grain_b1():
    import test_grain as G
    sm = _copy(G.SAMPLES)
    inv = sm[G.HEADER]
    inv.columns += ["is_credit_note", "is_rush"]
    for r, flags in zip(inv.rows, [(False, True), (True, None), (False, False)]):
        r.extend(flags)
    return sm


def _grain_b2():
    import test_grain as G
    sm = _grain_b1()
    sm[G.LINES].rows.append([104, 10, 1, "10.00", "10.00", "2026-01-09 08:00:00"])
    return sm


GRAIN = Scenario("grain", _grain_project, _grain_b1, _grain_b2, [
    ("header freight shared out by line amount, re-shared after a late line",
     'SELECT "invoice_line_id", CAST("allocated_freight_amount" AS DOUBLE) '
     'FROM "gold"."fact_invoice_line" ORDER BY 1',
     [(100, 1.5), (101, 1.0), (102, 7.5), (103, None), (104, 2.5)]),
    ("header flags in the line fact's junk dimension",
     'SELECT f."invoice_line_id", j."is_credit_note", j."is_rush" '
     'FROM "gold"."fact_invoice_line" AS f JOIN "gold"."dim_invoice_line_flags" AS j '
     'ON j."invoice_line_flags_key" = f."invoice_line_flags_key" ORDER BY 1',
     [(100, "No", "Yes"), (101, "No", "Yes"), (102, "Yes", "Unknown"),
      (103, "Unknown", "Unknown"), (104, "No", "Yes")]),
])

ALL = [SCD, FACTS, GRAIN]
