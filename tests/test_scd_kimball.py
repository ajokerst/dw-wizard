"""Kimball SCD additions: mini-dimension, Type 5, Type 7 (durable key), audit dimension."""
import pytest

from dwwizard import dq
from dwwizard.design import build_design
from dwwizard.options import SCD_TYPES
from dwwizard.output import bundle_files
from dwwizard.project import ScdChoice
from dwwizard.sample import run_test
from test_bridge_weights import run
from test_phase3 import demo_samples, make_project

CUST, CARR = "tms.dbo.customers", "tms.dbo.carriers"


def proj(target="duckdb", audit=True, cust=None, carr=None):
    p = make_project(target)
    p.scd = {CUST: cust or ScdChoice(type=5, mini=["City", "StateCd"]),
             CARR: carr or ScdChoice(type=7, tracked=["CarrierName"])}
    p.keys.audit_dim = audit
    return p


def changed_batch():
    later = demo_samples()
    later[CUST].rows[0][3] = "Akron"                 # customer 1 moves
    later[CARR].rows[0][1] = "Fabrikam Freight LLC"     # carrier 10 renamed
    return later


def test_type4_label_and_new_types_offered():
    by = {t["type"]: t for t in SCD_TYPES}
    assert by[4]["name"] == "History table" and "mini-dimension" in by[4]["what"]
    assert "Mini-dimension" in by[5]["name"] and "durable" in by[7]["name"].lower()


def test_type5_mini_dimension_and_current_profile():
    p = proj()
    d = build_design(p)
    cust = d.gold_by_name("dim_customer")
    assert cust.scd_type == 1 and cust.scd_label == 5 and cust.mini == "dim_customer_profile"
    assert "city" not in [c.name for c in cust.columns]          # moved to the mini-dim
    fact = d.gold_by_name("fact_order")
    assert "customer_profile_key" in [lk.key_col for lk in fact.links]
    con = run(p, d, demo_samples(), changed_batch())
    rows = con.execute(
        "SELECT p.city FROM gold.dim_customer c JOIN gold.dim_customer_profile p "
        "ON p.customer_profile_key = c.current_customer_profile_key "
        "WHERE c.customer_id = 1").fetchall()
    assert rows == [("Akron",)]
    # the order keeps the profile it was loaded with
    assert con.execute("SELECT p.city FROM gold.fact_order f JOIN gold.dim_customer_profile p "
                       "USING (customer_profile_key) WHERE f.order_id = 5001"
                       ).fetchall() == [("Columbus",)]


def test_mini_dimension_on_type2_without_outrigger():
    p = proj(cust=ScdChoice(type=2, tracked=["CustName"], mini=["City"]))
    d = build_design(p)
    cust = d.gold_by_name("dim_customer")
    assert cust.scd_type == 2 and cust.outrigger is None and cust.mini
    assert not run_test(p, d, demo_samples(), samples2=changed_batch()).steps[-1].error


def test_type5_without_mini_columns_falls_back():
    d = build_design(proj(cust=ScdChoice(type=5)))
    assert d.gold_by_name("dim_customer").scd_type == 1
    assert any("Type 5 needs mini-dimension columns" in w for w in d.warnings)


def test_type7_durable_key_and_current_view():
    p = proj()
    d = build_design(p)
    carr = d.gold_by_name("dim_carrier")
    assert carr.scd_type == 2 and carr.durable_key == "carrier_durable_key"
    con = run(p, d, demo_samples(), changed_batch())
    keys = con.execute("SELECT DISTINCT carrier_durable_key FROM gold.dim_carrier "
                       "WHERE carrier_id = 10").fetchall()
    assert len(keys) == 1                                       # same on both versions
    assert con.execute("SELECT carrier_name FROM gold.dim_carrier_current WHERE carrier_id = 10"
                       ).fetchall() == [("Fabrikam Freight LLC",)]
    total, matched = con.execute(
        "SELECT COUNT(*), COUNT(c.carrier_id) FROM gold.fact_load f LEFT JOIN "
        "gold.dim_carrier_current c USING (carrier_durable_key)").fetchone()
    assert total == matched                                     # orphans hit the unknown row


def test_audit_dimension():
    p = proj()
    d = build_design(p)
    assert d.audit_dim
    con = run(p, d, demo_samples(), changed_batch())
    assert [r[0] for r in con.execute("SELECT audit_key FROM gold.dim_audit ORDER BY 1")
            .fetchall()] == [1, 2]
    # rows from the first load keep audit key 1; an upsert that changes nothing keeps it
    assert con.execute("SELECT MIN(audit_key) FROM gold.fact_order").fetchone()[0] == 1
    off = build_design(proj(audit=False))
    assert not off.audit_dim and "audit_key" not in [
        c.name for c in off.gold_by_name("fact_order").columns]


def test_sample_test_and_dq_run_clean():
    p = proj()
    d = build_design(p)
    rep = run_test(p, d, demo_samples(), samples2=changed_batch())
    assert not [s.error for s in rep.steps if not s.ok], [s.error for s in rep.steps if not s.ok]
    checks = dq.suggest_checks(d)
    assert not [c for c in checks if c.table.startswith("silver.") and
                any(x.endswith("_profile") for x in c.columns)]


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "sql"), ("spark", "sql"),
                                           ("duckdb", "sql"), ("tsql", "dbt"),
                                           ("fabric", "pipeline")])
def test_renders_everywhere(target, output):
    p = proj(target)
    p.output.output = output
    files = bundle_files(p)
    text = "\n".join(k + "\n" + v for k, v in files.items()
                     if k.endswith((".sql", ".py", ".ipynb")))
    for word in ("dim_customer_profile", "current_customer_profile_key", "carrier_durable_key",
                 "dim_carrier_current", "dim_audit"):
        assert word in text, word
    if target in ("tsql", "fabric") and output == "sql":
        gold = files["sql/03_gold_tables.sql"]
        assert "GO\n\nCREATE OR ALTER VIEW [gold].[dim_carrier_current]" in gold


@pytest.mark.parametrize("scd", [2, 3, 4, 5, 6, 7])
def test_history_without_any_ticked_column_still_gives_a_working_script(scd):
    """Type 7 kept its "current" view, which reads is_current, on a table without it."""
    p = proj("tsql")
    p.scd = {g.key: ScdChoice(type=scd) for g in build_design(p).gold if g.kind == "dimension"}
    d = build_design(p)
    dims = [g for g in d.gold if g.key in p.scd and g.kind == "dimension"]
    assert dims and all(g.scd_type == 1 and g.scd_label is None and g.durable_key is None
                        for g in dims)
    assert any(f"Type {scd} needs" in w for w in d.warnings)
    assert "is_current" not in bundle_files(p)["sql/03_gold_tables.sql"]
