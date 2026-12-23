"""Bridge weighting factor and group key (Kimball multivalued dimensions)."""
import duckdb
import pytest

from dwwizard import dq
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.sample import load_bronze, run_test
from dwwizard.sqlgen import finalize, gold_ddl, gold_loads, qt, schema_ddl, silver_views
from test_phase3 import demo_samples, make_project

TAGS = "tms.dbo.ordertags"


def bridge(d):
    return next(g for g in d.gold if g.kind == "bridge")


def run(p, d, *batches):
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, batches[0], [], [])
    views, _ = silver_views(d, p)
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    for b in batches:
        for x in d.silver:
            con.execute(f"DELETE FROM {qt('bronze', x.bronze_name)}")
        load_bronze(con, d, b, [], [])
        for _, stmts in gold_loads(d):
            for st in stmts:
                con.execute(finalize(st.sql, "duckdb"))
    return con


def test_bridge_gets_group_and_weighting_factor():
    d = build_design(make_project("duckdb"))
    g = bridge(d)
    assert g.bridge_group == ["order_id"] and g.load_mode == "upsert"
    assert "weighting_factor" in [c.name for c in g.columns]
    assert any("weighting_factor = 1 / members per order_id" in n for n in d.notes)


def test_weights_add_up_to_one_and_follow_new_members():
    p = make_project("duckdb")
    d = build_design(p)
    first = demo_samples()
    con = run(p, d, first)
    sums = con.execute("SELECT order_id, SUM(CAST(weighting_factor AS DOUBLE)), COUNT(*) "
                       f"FROM gold.{bridge(d).name} GROUP BY order_id").fetchall()
    assert sums and all(abs(s - 1) < 1e-4 for _, s, _ in sums)
    # a new tag on order 5001, which had one: both rows now weigh 0.5
    later = demo_samples()
    later[TAGS].rows.append(["5001", "1"])
    single = 5001
    con = run(p, d, first, later)
    w = con.execute(f"SELECT CAST(weighting_factor AS DOUBLE) FROM gold.{bridge(d).name} "
                    f"WHERE order_id = {single}").fetchall()
    assert sorted(w) == [(0.5,), (0.5,)]


def test_dq_check_and_sample_check():
    p = make_project("duckdb")
    d = build_design(p)
    checks = [c for c in dq.suggest_checks(d) if c.kind == "sums_to_one"]
    assert [c.columns for c in checks] == [["weighting_factor", "order_id"]]
    sql = finalize(dq.failing_rows_sql(checks[0], d), "tsql", pretty=False)
    assert "HAVING ABS(SUM(" in sql and "SUM(SUM" not in sql      # no aggregate in aggregate
    rep = run_test(p, d, demo_samples())
    notes = next(t for t in rep.tables if t.name == f"gold.{bridge(d).name}").notes
    assert any("adds up to 1 in every order_id group" in n for n in notes), notes


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "sql"), ("spark", "sql"),
                                           ("duckdb", "sql"), ("tsql", "dbt"),
                                           ("fabric", "pipeline")])
def test_bridge_weights_render_everywhere(target, output):
    p = make_project(target)
    p.output.output = output
    text = "\n".join(v for k, v in bundle_files(p).items()
                     if k.endswith((".sql", ".py", ".ipynb", ".yml")))
    assert "weighting_factor" in text and "group_size" in text
