"""Steps 4b to 7: design, rules, SCD loads, sample test, data quality, output."""
import io
import json
import re
import zipfile
from pathlib import Path

import duckdb
import pytest
import sqlglot
from fastapi.testclient import TestClient

from dwwizard import dq
from dwwizard.api import app
from dwwizard.config import sample_rows
from dwwizard.design import CType, build_design, canonical, render_type
from dwwizard.ingest.csv_schema import parse_csv_file
from dwwizard.ingest.db_metadata import ConnectionRequest, SourceKind
from dwwizard.ingest.json_source import infer_from_json
from dwwizard.naming import standardize_schema_names
from dwwizard.output import build_bundle, bundle_files
from dwwizard.project import Naming, Project, Rule, ScdChoice
from dwwizard.sample import (SampleTable, json_rows, load_bronze, parse_sample_csv, pull_live,
                             run_test)
from dwwizard.sqlgen import (fact_select, finalize, gold_ddl, gold_loads, qt, schema_ddl,
                             silver_views)
from dwwizard.suggest import suggest

ROOT = Path(__file__).parent.parent
SAMPLE = ROOT / "dwwizard" / "samples" / "logistics_schema.csv"
DATA = ROOT / "dwwizard" / "samples" / "logistics_data"
DIALECT = {"tsql": "tsql", "fabric": "tsql", "spark": "spark", "duckdb": "duckdb"}


def make_project(target="duckdb", **kw) -> Project:
    schema = parse_csv_file(str(SAMPLE), "tms")
    sugg = suggest(schema)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    return Project(schema=schema, suggestions=sugg, naming=Naming(**naming), target=target, **kw)


def demo_samples() -> dict[str, SampleTable]:
    return {f"tms.dbo.{f.stem.lower()}": parse_sample_csv(f.read_text()) for f in DATA.glob("*.csv")}


# ---------------------------------------------------------------- types and config
@pytest.mark.parametrize("src,canon", [
    ("int", "int"), ("money", "decimal(19,4)"), ("numeric(10,1)", "decimal(10,1)"),
    ("nvarchar(50)", "nvarchar(50)"), ("character varying", "varchar(255)"),
    ("timestamp without time zone", "datetime"), ("text", "varchar(max)"), ("bit", "boolean"),
    ("uniqueidentifier", "varchar(36)"), ("tinyint", "smallint"),
])
def test_canonical_types(src, canon):
    assert str(canonical(src)) == canon


def test_fabric_types_follow_docs():
    # money/datetime/nvarchar/tinyint are not allowed in Fabric Warehouse tables
    assert render_type(canonical("money"), "fabric") == "DECIMAL(19,4)"
    assert render_type(canonical("datetime"), "fabric") == "DATETIME2(6)"
    assert render_type(canonical("nvarchar(40)"), "fabric") == "VARCHAR(40)"
    assert render_type(canonical("nvarchar(40)"), "tsql") == "NVARCHAR(40)"
    assert render_type(canonical("tinyint"), "fabric") == "SMALLINT"
    assert render_type(CType("varchar"), "spark") == "STRING"


def test_sample_rows_config(monkeypatch):
    assert sample_rows() == 100
    assert sample_rows(50) == 50
    assert sample_rows(10 ** 9) == 10000       # rows_max ceiling


# ---------------------------------------------------------------- design
def test_design_shapes():
    d = build_design(make_project())
    names = {g.name: g for g in d.gold}
    assert set(names) >= {"dim_customer", "dim_carrier", "dim_location", "dim_status_code",
                          "dim_tag", "fact_order", "fact_load", "fact_invoice", "bridge_order_tag"}
    load = names["fact_load"]
    assert [lk.key_col for lk in load.links] == ["carrier_key", "origin_location_key",
                                                 "destination_location_key"]
    assert load.asof == "ship_date"              # first date column, for Type 2 lookups
    assert ("ship_date", "ship_date_key") in load.date_keys
    bridge = names["bridge_order_tag"]
    assert bridge.grain == ["order_id", "tag_id"]
    assert {c.name for c in bridge.columns} >= {"tag_key", "order_id", "tag_id"}
    assert d.date_dim


def test_naming_edits_reach_gold():
    p = make_project()
    p.naming.tables["tms.dbo.Customers"].standard_name = "client"
    p.naming.tables["tms.dbo.Customers"].columns["CustName"] = "client_name"
    d = build_design(p)
    dim = d.gold_by_name("dim_client")
    assert dim is not None and dim.sk == "client_key"
    assert "client_name" in [c.name for c in dim.columns]
    assert d.gold_by_name("fact_order").links[0].key_col == "client_key"


def test_hash_strategy_only_for_spark():
    p = make_project("spark")
    p.keys.strategy = "identity"
    d = build_design(p)
    assert d.key_strategy == "hash"
    assert any("not offered" in w for w in d.warnings)


def test_unknown_kind_stays_silver():
    p = make_project()
    p.kind_overrides["tms.dbo.invoices"] = "unknown"
    d = build_design(p)
    assert d.gold_by_name("fact_invoice") is None
    assert any("silver only" in w for w in d.warnings)


# ---------------------------------------------------------------- rules
def _silver_rows(p: Project, key: str, samples=None):
    d = build_design(p)
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, samples or demo_samples(), [], [])
    views, problems = silver_views(d, p)
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    s = d.silver_by_key(key)
    res = con.execute(f"SELECT * FROM silver.{s.name} ORDER BY 1")
    return [c[0] for c in res.description], res.fetchall(), problems


def test_rule_kinds_execute():
    rules = [
        Rule(id="f", table="tms.dbo.orders", kind="filter", column="StatusCd", op="in",
             values=["O", "S"]),
        Rule(id="d", table="tms.dbo.orders", kind="derive", output="amount_per_kg", op="/",
             left={"column": "TotalAmt"}, right={"column": "Weight"}),
        Rule(id="m", table="tms.dbo.orders", kind="map_values", column="StatusCd",
             output="status_group", mappings=[{"from": "O", "to": "Active"}], else_value="Other"),
        Rule(id="c", table="tms.dbo.customers", kind="clean_text", column="CustName",
             actions=["upper"]),
        Rule(id="n", table="tms.dbo.customers", kind="default", column="City", value="N/A"),
        Rule(id="j", table="tms.dbo.customers", kind="combine", output="city_state",
             columns=["City", "StateCd"], separator=", "),
    ]
    p = make_project(rules=rules)
    cols, rows, problems = _silver_rows(p, "tms.dbo.orders")
    assert problems == []
    assert {r[cols.index("status_code")] for r in rows} == {"O", "S"}
    groups = {r[cols.index("status_code")]: r[cols.index("status_group")] for r in rows}
    assert groups == {"O": "Active", "S": "Other"}
    zero_weight = [r for r in rows if r[cols.index("weight")] == 0]
    assert all(r[cols.index("amount_per_kg")] is None for r in zero_weight)   # NULLIF guard
    cols, rows, _ = _silver_rows(p, "tms.dbo.customers")
    assert all(r[cols.index("customer_name")].isupper() for r in rows)
    assert "Wingtip Paper".upper() in [r[cols.index("customer_name")] for r in rows]
    assert [r[cols.index("city")] for r in rows if r[0] == 5] == ["N/A"]
    assert [r[cols.index("city_state")] for r in rows if r[0] == 5] == ["N/A, OH"]


def test_bad_rule_reported_not_fatal():
    p = make_project(rules=[Rule(id="x", table="tms.dbo.orders", kind="filter",
                                 column="NoSuchColumn", op="=", value="1")])
    _, rows, problems = _silver_rows(p, "tms.dbo.orders")
    assert rows and problems and "NoSuchColumn" in problems[0]


def test_rule_values_are_escaped():
    p = make_project(rules=[Rule(id="x", table="tms.dbo.customers", kind="filter",
                                 column="CustName", op="=", value="x'); DROP TABLE t; --")])
    _, rows, problems = _silver_rows(p, "tms.dbo.customers")
    assert rows == [] and problems == []


# ---------------------------------------------------------------- SCD loads (SQL path)
def _warehouse(p: Project):
    d = build_design(p)
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, demo_samples(), [], [])
    views, _ = silver_views(d, p)
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    return d, con


def _load(d, con):
    for _, stmts in gold_loads(d):
        for s in stmts:
            con.execute(finalize(s.sql, "duckdb"))


@pytest.mark.parametrize("strategy", ["identity", "hash"])
def test_scd_types_incremental(strategy):
    p = make_project()
    p.keys.strategy = strategy
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName", "City"]),
             "tms.dbo.carriers": ScdChoice(type=3, tracked=["Phone"]),
             "tms.dbo.locations": ScdChoice(type=6, tracked=["LocName"]),
             "tms.dbo.tags": ScdChoice(type=4, tracked=["TagName"]),
             "tms.dbo.statuscodes": ScdChoice(type=0)}
    d, con = _warehouse(p)
    _load(d, con)
    con.execute("UPDATE bronze.tms__dbo__customers SET \"CustName\" = 'Contoso Foods Inc', "
                "\"Addr1\" = '1 New St' WHERE \"CustomerID\" = 1")
    con.execute("UPDATE bronze.tms__dbo__carriers SET \"Phone\" = '614-555-0999' "
                "WHERE \"CarrierID\" = 10")
    con.execute("UPDATE bronze.tms__dbo__locations SET \"LocName\" = 'Columbus Main' "
                "WHERE \"LocationID\" = 100")
    con.execute("UPDATE bronze.tms__dbo__tags SET \"TagName\" = 'Hazardous' WHERE \"TagID\" = 1")
    con.execute("UPDATE bronze.tms__dbo__status_codes SET \"StatusDesc\" = 'Gone' "
                "WHERE \"StatusCd\" = 'C'")
    _load(d, con)
    _load(d, con)            # a third run changes nothing
    cust = con.execute("SELECT customer_name, address_1, is_current, effective_from, "
                       "effective_to FROM gold.dim_customer WHERE customer_id = 1 "
                       "ORDER BY effective_from").fetchall()
    assert [(r[0], r[1], r[2]) for r in cust] == [("Contoso Foods", "1 New St", False),
                                                  ("Contoso Foods Inc", "1 New St", True)]
    assert cust[0][4] == cust[1][3]                 # no gap between versions
    assert str(cust[0][3]).startswith("1900-01-01")
    assert con.execute("SELECT phone, previous_phone FROM gold.dim_carrier "
                       "WHERE carrier_id = 10").fetchall() == [("614-555-0999", "614-555-0101")]
    assert con.execute("SELECT location_name, current_location_name FROM gold.dim_location "
                       "WHERE location_id = 100 ORDER BY effective_from").fetchall() == [
        ("Columbus DC", "Columbus Main"), ("Columbus Main", "Columbus Main")]
    assert con.execute("SELECT tag_name FROM gold.dim_tag WHERE tag_id = 1").fetchall() == \
        [("Hazardous",)]
    assert con.execute("SELECT tag_name, is_current FROM gold.dim_tag_history WHERE tag_id = 1 "
                       "ORDER BY effective_from").fetchall() == [("Hazmat", False),
                                                                ("Hazardous", True)]
    assert con.execute("SELECT status_description FROM gold.dim_status_code "
                       "WHERE status_code = 'C'").fetchall() == [("Cancelled",)]   # Type 0
    keys = con.execute("SELECT COUNT(*), COUNT(DISTINCT customer_key) "
                       "FROM gold.dim_customer").fetchone()
    assert keys[0] == keys[1]


def test_fact_as_of_join_picks_old_version():
    p = make_project()
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"])}
    d, con = _warehouse(p)
    _load(d, con)
    con.execute("UPDATE bronze.tms__dbo__customers SET \"CustName\" = 'Renamed' "
                "WHERE \"CustomerID\" = 1")
    con.execute("INSERT INTO bronze.tms__dbo__orders VALUES (6001, 1, 'SO-6001', 'O', "
                "TIMESTAMP '2099-01-01 00:00:00', 10, 1)")
    _load(d, con)
    rows = con.execute("SELECT f.order_id, c.customer_name FROM gold.fact_order f "
                       "JOIN gold.dim_customer c ON c.customer_key = f.customer_key "
                       "WHERE f.order_id IN (5001, 6001) ORDER BY 1").fetchall()
    assert rows == [(5001, "Contoso Foods"), (6001, "Renamed")]


# ---------------------------------------------------------------- sample sources
def test_json_rows_match_inferred_schema():
    payload = {"data": [{"invoiceNo": "A1", "amount": 10.5, "customer": {"name": "X"},
                         "lines": [{"sku": "S1", "qty": 2}, {"sku": "S2", "qty": 1}]},
                        {"invoiceNo": "A2", "amount": 3, "lines": []}]}
    schema = infer_from_json("invoices", payload, "billing")
    rows = json_rows("invoices", payload, "billing")
    for t in schema.tables:
        key = f"billing.api.{t.name}"
        assert key in rows
        assert {c.name for c in t.columns} >= set(rows[key].columns) - {"id"}
    lines = rows["billing.api.invoices_line"]
    parent = lines.columns.index("invoice_id")
    assert [r[parent] for r in lines.rows] == [1, 1]


def test_live_pull_duckdb_read_only(tmp_path):
    db = tmp_path / "src.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE SCHEMA sales; CREATE TABLE sales.orders AS "
                "SELECT range AS id, range * 1.5 AS amt FROM range(500)")
    con.close()
    req = ConnectionRequest(kind=SourceKind.DUCKDB, path=str(db), source_name="shop")
    got = pull_live(req, [("sales", "orders")])
    assert len(got["shop.sales.orders"].rows) == 100       # config default
    assert len(pull_live(req, [("sales", "orders")], n=7)["shop.sales.orders"].rows) == 7
    assert got["shop.sales.orders"].origin == "live"


def test_sample_csv_upload_limits_rows():
    text = "a,b\n" + "\n".join(f"{i},x" for i in range(50))
    t = parse_sample_csv(text, max_rows=10)
    assert t.columns == ["a", "b"] and len(t.rows) == 10


# ---------------------------------------------------------------- the test report
def test_run_test_finds_planted_problems():
    p = make_project()
    r = run_test(p, build_design(p), demo_samples())
    assert all(s.ok for s in r.steps), [s for s in r.steps if not s.ok]
    assert r.rerun_changes == {}
    text = "\n".join(r.issues)
    assert "silver.customer: 1 duplicate" in text
    assert "orphan carrier_id" in text and "orphan tag_id" in text
    assert "OrderDt: 1 value(s) are not valid datetime" in text
    failed = {c.id for c in r.checks if not c.passed}
    assert any("relationship_silver_order_customer_id" in f for f in failed)
    assert any(f.startswith("range_gold_fact_order_total_amount") for f in failed)


def test_run_test_without_samples():
    p = make_project()
    r = run_test(p, build_design(p), {})
    assert all(s.ok for s in r.steps)
    assert any("no sample rows" in i for i in r.issues)


# ---------------------------------------------------------------- data quality
def test_checks_cover_keys_and_grain():
    d = build_design(make_project())
    ids = {c.id for c in dq.suggest_checks(d)}
    assert "unique_gold_dim_customer_customer_key" in ids
    assert "relationship_gold_fact_load_carrier_key_gold_dim_carrier" in ids
    assert "unique_gold_fact_order_order_id" in ids


def test_stale_checks_are_dropped():
    p = make_project()
    d = build_design(p)
    checks = dq.suggest_checks(d)
    p.naming.tables["tms.dbo.Customers"].standard_name = "client"
    ok, problems = dq.validate_checks(checks, build_design(p))
    assert problems and len(ok) < len(checks)


def test_check_sql_runs_on_every_target_parser():
    d = build_design(make_project())
    for c in dq.suggest_checks(d):
        sql = dq.failing_rows_sql(c, d)
        for t in DIALECT:
            sqlglot.parse_one(finalize(sql, t), read=DIALECT[t])


def test_freshness_uses_target_date_math():
    d = build_design(make_project("tsql"))
    c = next(c for c in dq.suggest_checks(d, ages={s.source: 2 for s in d.silver})
             if c.kind == "freshness")
    assert "DATEADD(DAY, -2" in finalize(dq.failing_rows_sql(c, d), "tsql")


# ---------------------------------------------------------------- output
@pytest.mark.parametrize("output", ["sql", "dbt", "pipeline"])
@pytest.mark.parametrize("target", ["tsql", "fabric", "spark", "duckdb"])
def test_output_bundles(output, target):
    p = make_project(target)
    p.output.output = output
    files = bundle_files(p)
    assert "docs/design.md" in files and "README.md" in files
    assert "project.dwwizard.json" in files
    for path, text in files.items():
        assert "\u2014" not in text, f"em dash in {path}"
        if path.endswith(".json"):
            json.loads(text)
        if path.startswith(("sql/", "dq/")) and path.endswith(".sql"):
            assert "Run in:" in text
            batches = text.split("\nGO\n") if target in ("tsql", "fabric") else [text]
            for b in batches:
                body = "\n".join(x for x in b.splitlines() if not x.strip().startswith("--"))
                # sqlglot does not know THROW with arguments.
                body = re.sub(r"THROW \d+, @\w+, 1", "PRINT 1", body)
                if body.strip():
                    sqlglot.parse(body, read=DIALECT[target])
        assert "__SK" not in text and "__LOWDATE" not in text and "__ref__" not in text
    if output == "dbt":
        assert any(k.endswith("snapshots/snapshots.yml") for k in files)
    if output == "pipeline" and target in ("fabric", "spark"):
        assert "pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json" in files


def test_generated_duckdb_scripts_run_in_order(tmp_path):
    p = make_project("duckdb")
    files = bundle_files(p)
    con = duckdb.connect(str(tmp_path / "w.duckdb"))
    for path in sorted(k for k in files if k.startswith("sql/")):
        con.execute(files[path])
        if path.endswith("01_bronze_tables.sql"):
            d = build_design(p)
            load_bronze(con, d, demo_samples(), [], [])
    assert con.execute("SELECT COUNT(*) FROM gold.fact_load").fetchone()[0] == 6
    con.execute(files["sql/05_load_gold.sql"])          # idempotent
    assert con.execute("SELECT COUNT(*) FROM gold.fact_load").fetchone()[0] == 6
    results = [con.execute(s).fetchone() for s in files["dq/dq_checks.sql"].split(";")
               if "SELECT" in s]
    assert results and all(len(r) == 3 for r in results)


def test_tsql_procedures_shape():
    p = make_project("tsql")
    sql = bundle_files(p)["sql/05_load_procedures.sql"]
    assert "CREATE OR ALTER PROCEDURE [gold].[load_all]" in sql
    assert "SET XACT_ABORT ON" in sql
    assert re.search(r"MERGE INTO \[gold\]\.\[dim_customer\]", sql)


def test_fabric_identity_and_constraints():
    sql = bundle_files(make_project("fabric"))["sql/03_gold_tables.sql"]
    assert "BIGINT IDENTITY NOT NULL" in sql and "IDENTITY(1,1)" not in sql
    assert "NONCLUSTERED" in sql and "NOT ENFORCED" in sql
    assert "DATETIME2(6)" in sql and "MONEY" not in sql.upper().replace("CARRIER_COST", "")


def test_design_doc_sections():
    doc = bundle_files(make_project())["docs/design.md"]
    for h in ("## Bus matrix", "## Diagram", "erDiagram", "## Data dictionary",
              "## Slowly changing dimensions", "## Data quality checks",
              "## Defaults and assumptions"):
        assert h in doc


# ---------------------------------------------------------------- API
def test_api_phase3_flow():
    c = TestClient(app)
    schema = c.get("/api/samples/logistics").json()
    s = c.post("/api/suggest", json=schema).json()
    n = c.post("/api/standardize", json=schema).json()
    proj = {"schema": schema, "suggestions": s["suggestions"], "naming": n, "target": "fabric"}
    assert c.get("/api/config").json()["sample_rows"] == 100
    d = c.post("/api/design", json=proj).json()
    assert d["key_strategy"] == "identity" and any(g["name"] == "fact_load" for g in d["gold"])
    data = c.get("/api/samples/logistics/data").json()
    assert len(data) == 9 and data["tms.dbo.orders"]["origin"] == "demo"
    rep = c.post("/api/test", json={"project": proj, "samples": data}).json()
    assert rep["rerun_changes"] == {}
    checks = c.post("/api/dq/suggest", json={"project": proj,
                                             "sample_values": rep["sample_values"]}).json()
    assert any(ch["kind"] == "accepted_values" for ch in checks)
    proj["checks"] = checks
    proj["output"] = {"output": "dbt", "dq_framework": "great_expectations"}
    z = c.post("/api/output/zip", json={"project": proj, "report": rep})
    assert z.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert any(n.endswith("dq/gx/build_suites.py") for n in names)
    bad = c.post("/api/output/zip", json={"project": {**proj, "output": {
        "output": "sql", "dq_framework": "dbt_tests"}}})
    assert bad.status_code == 400


def test_project_round_trip():
    p = make_project("spark", rules=[Rule(id="r", table="tms.dbo.orders", kind="filter",
                                          column="StatusCd", op="not_null")])
    again = Project.model_validate_json(p.model_dump_json(by_alias=True))
    assert again.target == "spark" and again.rules[0].op == "not_null"
    assert build_bundle(again)[1] == build_bundle(p)[1]


# ---------------------------------------------------------------- regressions found by the e2e run
def test_empty_asof_date_uses_current_version():
    p = make_project()
    d, con = _warehouse(p)
    _load(d, con)
    # order 5009 has an unparseable date in the demo data, so its as-of date is empty
    row = con.execute("SELECT c.customer_name, c.is_current FROM gold.fact_order f JOIN "
                      "gold.dim_customer c ON c.customer_key = f.customer_key "
                      "WHERE f.order_id = 5009").fetchone()
    assert row[0].startswith("Proseware Hardware") and row[1] is True


def test_fact_without_grain_reloads_idempotently():
    payload = {"data": [{"id": 1, "lines": [{"sku": "A", "qty": 2}, {"sku": "B", "qty": None}]}]}
    schema = infer_from_json("invoices", payload, "api")
    p = Project(schema=schema, suggestions=suggest(schema), target="duckdb")
    p.kind_overrides["api.api.invoices_line"] = "fact"
    d = build_design(p)
    assert not d.gold_by_name("fact_invoices_line").grain
    r = run_test(p, d, json_rows("invoices", payload, "api"))
    assert r.rerun_changes == {}, r.rerun_changes
    assert not any("ignored" in i for i in r.issues), r.issues


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_no_boolean_values_in_tsql(target):
    """T-SQL has no boolean values: '(1 = 1)' as a CASE result does not run."""
    p = make_project(target)
    p.output.output = "dbt"
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"]),
             "tms.dbo.locations": ScdChoice(type=6, tracked=["LocName"]),
             "tms.dbo.tags": ScdChoice(type=4, tracked=["TagName"])}
    for out in ("dbt", "sql"):
        p.output.output = out
        for path, text in bundle_files(p).items():
            assert not re.search(r"THEN \(1 = [01]\)|\bTRUE\b|\bFALSE\b", text), path


@pytest.mark.skipif(not __import__("os").getenv("DWW_PG_DSN"), reason="set DWW_PG_DSN to run")
def test_live_pull_postgres_read_only():
    import os
    import psycopg
    dsn = os.environ["DWW_PG_DSN"]
    with psycopg.connect(dsn, autocommit=True) as con:
        con.execute("DROP SCHEMA IF EXISTS dww_sample CASCADE")
        con.execute("CREATE SCHEMA dww_sample")
        con.execute("CREATE TABLE dww_sample.t AS SELECT g AS id, g * 2.5 AS amt "
                    "FROM generate_series(1, 300) AS g")
    con = psycopg.connect(dsn)
    req = ConnectionRequest(kind=SourceKind.POSTGRES, source_name="pg")
    got = pull_live(req, [("dww_sample", "t")], n=25, connection=con)
    assert len(got["pg.dww_sample.t"].rows) == 25
    assert con.read_only is True
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        con.execute("INSERT INTO dww_sample.t VALUES (999, 1)")
    con.close()


# ---------------------------------------------------------------- TPC-H style sources
def test_keys_inferred_for_prefixed_columns_without_constraints(tmp_path):
    """TPC-H declares no keys and prefixes every column with a table letter."""
    db = tmp_path / "tpch_like.duckdb"
    con = duckdb.connect(str(db))
    con.execute("""
        CREATE SCHEMA tpch;
        CREATE TABLE tpch.customer (c_custkey BIGINT, c_name VARCHAR, c_nationkey INT);
        CREATE TABLE tpch.nation (n_nationkey INT, n_name VARCHAR);
        CREATE TABLE tpch.orders (o_orderkey BIGINT, o_custkey BIGINT, o_totalprice DECIMAL(15,2),
                                  o_orderdate DATE);
        CREATE TABLE tpch.partsupp (ps_partkey BIGINT, ps_suppkey BIGINT, ps_supplycost DECIMAL(15,2));
        CREATE TABLE tpch.part (p_partkey BIGINT, p_name VARCHAR);
        CREATE TABLE tpch.supplier (s_suppkey BIGINT, s_name VARCHAR);
        CREATE TABLE tpch.lineitem (l_orderkey BIGINT, l_partkey BIGINT, l_suppkey BIGINT,
                                    l_quantity DECIMAL(15,2));
        INSERT INTO tpch.customer VALUES (1, 'A', 1);
        INSERT INTO tpch.nation VALUES (1, 'US');
        INSERT INTO tpch.orders VALUES (10, 1, 5.00, DATE '2026-01-01');
    """)
    con.close()
    from dwwizard.ingest.db_metadata import read_schema
    req = ConnectionRequest(kind=SourceKind.DUCKDB, path=str(db), source_name="tpch")
    schema = read_schema(req)
    sugg = suggest(schema)
    by = {t.table: t for t in sugg.tables}
    assert by["customer"].natural_key == ["c_custkey"]
    assert by["partsupp"].grain == ["ps_partkey", "ps_suppkey"]
    assert by["lineitem"].grain == []                       # 'order' does not name lineitem
    assert {(l.column, l.dimension) for l in by["orders"].dimension_links} == {("o_custkey", "customer")}
    assert any("Inferred primary key customer" in n for n in sugg.notes)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    p = Project(schema=read_schema(req), suggestions=sugg, naming=Naming(**naming),
                target="duckdb")                    # schema as the UI keeps it: no inferred keys
    d = build_design(p)
    assert d.gold_by_name("dim_customer").natural_key == ["c_custkey"]
    assert d.gold_by_name("fact_order").grain == ["o_orderkey"]
    r = run_test(p, d, pull_live(req, [(t.schema_name, t.name) for t in schema.tables]))
    assert all(s.ok for s in r.steps) and r.rerun_changes == {}


def test_declared_keys_are_left_alone():
    p = make_project()
    sugg = suggest(p.schema_)
    assert not any("Inferred primary key" in n for n in sugg.notes)


# ---------------------------------------------------------------- WideWorldImporters (real metadata)
WWI = ROOT / "tests" / "fixtures" / "wwi_schema.json"

# What Microsoft's WideWorldImportersDW made of each source table
WWI_DW = {"Cities": "dim", "Customers": "dim", "People": "dim", "PaymentMethods": "dim",
          "StockItems": "dim", "Suppliers": "dim", "TransactionTypes": "dim",
          "InvoiceLines": "fact", "OrderLines": "fact", "PurchaseOrderLines": "fact",
          "StockItemTransactions": "fact", "StockItemHoldings": "fact",
          "CustomerTransactions": "fact", "SupplierTransactions": "fact"}


def wwi_schema():
    from dwwizard.models import Schema
    return Schema(**json.loads(WWI.read_text())["schema"])


def test_wwi_matches_microsoft_dw():
    sugg = {t.table: t for t in suggest(wwi_schema()).tables}
    for table, want in WWI_DW.items():
        got = sugg[table].kind.value
        assert got in (("dimension", "lookup") if want == "dim" else ("fact",)), (table, got)


def test_wwi_archive_tables_left_out():
    sugg = suggest(wwi_schema())
    copies = [t for t in sugg.tables if t.history_of]
    assert len(copies) == 17 and all(t.table.endswith("_Archive") for t in copies)
    for t in sugg.tables:
        for lk in t.dimension_links:
            assert not lk.dimension.endswith("_Archive"), (t.table, lk.dimension)
    schema = wwi_schema()
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    d = build_design(Project(schema=schema, suggestions=sugg, naming=Naming(**naming)))
    assert not any("archive" in s.name for s in d.silver)
    assert any("17 history/archive copies" in w for w in d.warnings)


def test_audit_columns_do_not_count():
    sugg = {t.table: t for t in suggest(wwi_schema()).tables}
    assert sugg["Colors"].kind.value == "lookup"            # ColorID, ColorName + audit
    assert not any(lk.column == "LastEditedBy" for t in sugg.values()
                   for lk in t.dimension_links)
    assert "ValidFrom" not in sugg["Customers"].scd_tracked


def test_wwi_role_key_names():
    schema = wwi_schema()
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    header_keys = ["customer_key", "bill_to_customer_key", "delivery_method_key",
                   "contact_person_key", "accounts_person_key", "salesperson_person_key",
                   "packed_by_person_key"]
    sugg = suggest(wwi_schema())
    # Default grain: one row per invoice line, with the invoice's keys copied on (as in
    # WideWorldImportersDW Fact.Sale); no separate invoice fact.
    d = build_design(Project(schema=schema, suggestions=sugg, naming=Naming(**naming)))
    line = d.gold_by_name("fact_invoice_line")
    assert [lk.key_col for lk in line.links] == ["stock_item_key", "package_type_key"] + header_keys
    assert d.gold_by_name("fact_invoice") is None and d.gold_by_name("dim_person") is not None
    # Kept apart, the invoice fact has the same role keys.
    sep = {hl.line: "separate" for hl in sugg.header_lines}
    d = build_design(Project(schema=schema, suggestions=sugg, naming=Naming(**naming),
                             grain_choices=sep))
    assert [lk.key_col for lk in d.gold_by_name("fact_invoice").links] == header_keys


def test_alternate_key_not_part_of_inferred_key():
    from dwwizard.models import Column, Schema, Table
    t = Table(source="s", schema_name="dbo", name="StateProvinces", columns=[
        Column(name="StateProvinceID", data_type="int", ordinal=1),
        Column(name="StateProvinceCode", data_type="nvarchar", ordinal=2),
        Column(name="StateProvinceName", data_type="nvarchar", ordinal=3)])
    sugg = suggest(Schema(tables=[t]))
    assert sugg.tables[0].natural_key == ["StateProvinceID"]


@pytest.mark.parametrize("row,expected", [
    ({"data_type": "nvarchar", "char_length": "50"}, "nvarchar(50)"),
    ({"data_type": "nvarchar", "char_length": "-1"}, "nvarchar(max)"),
    ({"data_type": "decimal", "num_precision": "18", "num_scale": "2"}, "decimal(18,2)"),
    ({"data_type": "int", "num_precision": "10", "num_scale": "0"}, "int"),
    ({"data_type": "varbinary", "char_length": "-1"}, "varbinary(max)"),
])
def test_metadata_lengths_kept(row, expected):
    from dwwizard.ingest.db_metadata import full_type
    assert full_type(row) == expected


def test_binary_and_spatial_types():
    assert render_type(canonical("varbinary(max)"), "tsql") == "VARBINARY(MAX)"
    assert render_type(canonical("varbinary(max)"), "fabric") == "VARBINARY(MAX)"
    assert render_type(canonical("varbinary(16)"), "spark") == "BINARY"
    assert render_type(canonical("geography"), "fabric") == "VARCHAR(MAX)"
    assert render_type(canonical("geography"), "tsql") == "VARCHAR(MAX)"


def test_lengths_survive_a_live_read(tmp_path):
    db = tmp_path / "t.duckdb"
    con = duckdb.connect(str(db))
    con.execute("CREATE TABLE main.t (id INTEGER PRIMARY KEY, name VARCHAR(40), amt DECIMAL(9,2))")
    con.close()
    from dwwizard.ingest.db_metadata import read_schema
    t = read_schema(ConnectionRequest(kind=SourceKind.DUCKDB, path=str(db))).tables[0]
    types = {c.name: c.data_type.lower() for c in t.columns}
    assert types["amt"] == "decimal(9,2)"


# ---------------------------------------------------------------- audit fixes: null keys / orphan rows
def test_null_keys_do_not_fail_gold_loads():
    p = make_project()
    d, con = _warehouse(p)
    con.execute("UPDATE bronze.tms__dbo__customers SET \"CustomerID\" = NULL WHERE \"CustomerID\" = 1")
    con.execute("UPDATE bronze.tms__dbo__orders SET \"OrderID\" = NULL WHERE \"OrderID\" = 5001")
    _load(d, con)                                             # must not raise
    assert con.execute("SELECT COUNT(*) FROM gold.dim_customer WHERE customer_id IS NULL").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM gold.dim_customer WHERE customer_id = 1").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM gold.fact_order WHERE order_id = 5001").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM gold.fact_order").fetchone()[0] >= 4


def test_run_test_reports_skipped_null_keys_without_failing():
    p = make_project()
    d = build_design(p)
    samples = demo_samples()
    orders = samples["tms.dbo.orders"]
    idx = [c.lower() for c in orders.columns].index("orderid")
    orders.rows[0][idx] = "bad-id"
    cust = samples["tms.dbo.customers"]
    cidx = [c.lower() for c in cust.columns].index("customerid")
    cust.rows[0][cidx] = "bad-id"
    rep = run_test(p, d, samples)
    failed = [s.label for s in rep.steps if not s.ok]
    assert not failed, failed
    assert any("empty natural key" in i or "empty grain" in i for i in rep.issues), rep.issues


def test_unknown_member_off_drops_orphans_instead_of_failing():
    p = make_project()
    p.keys.unknown_member = False
    d = build_design(p)
    rep = run_test(p, d, demo_samples())
    assert not [s.label for s in rep.steps if not s.ok], [s.label for s in rep.steps if not s.ok]
    assert rep.rerun_changes == {}
    fact = next(t for t in rep.tables if t.name == "gold.fact_load")
    assert fact.rows > 0
    assert any("no matching" in n and "dropped" in n for n in fact.notes), fact.notes


# ---------------------------------------------------------------- audit fixes: composite natural keys
COMPOSITE_CSV = (
    "source,schema_name,table_name,column_name,data_type,is_nullable,is_primary_key,references_table,references_column\n"
    "src,dbo,tenant_codes,tenant_id,int,N,Y,,\n"
    "src,dbo,tenant_codes,code,varchar(10),N,Y,,\n"
    "src,dbo,tenant_codes,label,varchar(50),Y,N,,\n"
    "src,dbo,events,event_id,int,N,Y,,\n"
    "src,dbo,events,tenant_id,int,N,N,tenant_codes,tenant_id\n"
    "src,dbo,events,code,varchar(10),N,N,tenant_codes,code\n"
    "src,dbo,events,amount,decimal,N,N,,\n"
)


def _composite_project(csv_text=COMPOSITE_CSV, target="duckdb"):
    from dwwizard.ingest.csv_schema import parse_csv_text
    schema = parse_csv_text(csv_text)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    return Project(schema=schema, suggestions=suggest(schema), naming=Naming(**naming),
                   target=target)


def test_composite_natural_key_links_and_unknown_member():
    p = _composite_project()
    d = build_design(p)
    dim = d.gold_by_name("dim_tenant_code")
    assert dim is not None and dim.natural_key == ["tenant_id", "code"]
    fact = d.gold_by_name("fact_event")
    assert fact is not None and len(fact.links) == 1
    lk = fact.links[0]
    assert lk.dim == "dim_tenant_code"
    assert lk.pairs == [("tenant_id", "tenant_id"), ("code", "code")]
    assert [c.name for c in fact.columns if c.role == "key"] == ["tenant_code_key"]

    samples = {
        "src.dbo.tenant_codes": SampleTable(
            columns=["tenant_id", "code", "label"],
            rows=[[1, "A", "Alpha"], [1, "B", "Beta"]]),
        "src.dbo.events": SampleTable(
            columns=["event_id", "tenant_id", "code", "amount"],
            rows=[[1, 1, "A", "10.00"], [2, 1, "B", "20.00"], [3, 9, "Z", "30.00"]]),
    }
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, samples, [], [])
    views, _ = silver_views(d, p)
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    rows = con.execute(
        "SELECT f.event_id, d.tenant_id, d.code FROM gold.fact_event f "
        "JOIN gold.dim_tenant_code d ON d.tenant_code_key = f.tenant_code_key "
        "ORDER BY f.event_id").fetchall()
    assert rows == [(1, 1, "A"), (2, 1, "B"), (3, -1, "-1")]
    rep = run_test(p, d, samples)
    assert rep.ok, [s.error for s in rep.steps if not s.ok]


def test_composite_link_skipped_when_only_part_of_key_is_linked():
    csv_text = COMPOSITE_CSV.replace("src,dbo,events,code,varchar(10),N,N,tenant_codes,code\n", "")
    p = _composite_project(csv_text)
    d = build_design(p)
    fact = d.gold_by_name("fact_event")
    assert fact is not None and fact.links == []
    assert any("part of the composite key" in w and "skipped" in w for w in d.warnings), d.warnings


# ---------------------------------------------------------------- audit fixes: dim_date range and date key check
def test_fact_date_keys_checked_against_dim_date():
    d = build_design(make_project())
    checks = dq.suggest_checks(d)
    c = next((c for c in checks if c.table == "gold.fact_order"
              and c.kind == "relationship" and c.columns == ["order_date_key"]), None)
    assert c is not None and c.ref_table == "gold.dim_date" and c.ref_column == "date_key"
    sql = finalize(dq.failing_rows_sql(c, d), "duckdb")
    assert "dim_date" in sql


def test_dim_date_widens_to_sample_dates_and_bundles_use_them():
    p = make_project("duckdb")
    d = build_design(p)
    samples = demo_samples()
    orders = samples["tms.dbo.orders"]
    idx = [c.lower() for c in orders.columns].index("orderdt")
    orders.rows[0][idx] = "2010-05-05 00:00:00"
    rep = run_test(p, d, samples)
    assert rep.date_min == "2010-05-05", rep.date_min
    assert not [s.error for s in rep.steps if not s.ok]
    date_checks = [c for c in rep.checks if "date_key" in c.id and c.kind == "relationship"]
    assert date_checks and all(c.passed for c in date_checks), date_checks
    files = bundle_files(p, rep)
    assert "2010-01-01" in files["sql/04_dim_date.sql"]
    assert "2010 to 2035" in files["docs/design.md"]
    p.output.output = "dbt"
    dt = bundle_files(p, rep)
    assert "DATE '2010-01-01'" in dt["dbt/dw_wizard/models/gold/dim_date.sql"]


def test_dim_date_range_never_shrinks_below_config():
    p = make_project("duckdb")
    d = build_design(p)
    samples = {k: v for k, v in demo_samples().items()}
    for t in samples.values():
        for r in t.rows:
            for i, v in enumerate(r):
                if isinstance(v, str) and v[:4].isdigit() and len(v) >= 10 and v[4] == "-":
                    r[i] = "2040" + v[4:]
    rep = run_test(p, d, samples)
    files = bundle_files(p, rep)
    assert "2015-01-01" in files["sql/04_dim_date.sql"]
    assert "2040-12-31" in files["sql/04_dim_date.sql"]


# ---------------------------------------------------------------- audit fixes: rule builder
def test_contains_and_starts_with_escape_like_wildcards():
    from dwwizard.design import CType
    from dwwizard.sqlgen import rule_condition
    ct = CType("varchar")
    r = Rule(id="r", table="t", kind="filter", column="c", op="contains", value="100%_x")
    expr = rule_condition(r, '"c"', ct)
    assert "ESCAPE" in expr
    con = duckdb.connect()
    got = con.execute(f"SELECT c FROM (SELECT 'a100%_x b' AS c UNION ALL SELECT 'a100ZZx b' AS c) t "
                      f"WHERE {expr}").fetchall()
    assert got == [("a100%_x b",)]
    for t in DIALECT:
        sqlglot.parse_one(finalize(f"SELECT * FROM t WHERE {expr}", t), read=DIALECT[t])
    s = Rule(id="s", table="t", kind="filter", column="c", op="starts_with", value="a_b")
    sexpr = rule_condition(s, '"c"', ct)
    got = con.execute(f"SELECT c FROM (SELECT 'a_b1' AS c UNION ALL SELECT 'aXb1' AS c) t "
                      f"WHERE {sexpr}").fetchall()
    assert got == [("a_b1",)]


def test_derive_missing_column_is_reported_not_silent_null():
    from dwwizard.sqlgen import silver_select
    p = make_project()
    p.rules = [Rule(id="d", table="tms.dbo.loads", kind="derive", output="ratio", op="/",
                    left={"column": "Miles"}, right={"column": "Nope"})]
    d = build_design(p)
    _, probs = silver_select(d.silver_by_key("tms.dbo.loads"), p.rules)
    assert probs and "Nope" in probs[0] and "skipped" in probs[0]


def test_derive_can_use_an_earlier_output_column():
    p = make_project()
    p.rules = [
        Rule(id="a", table="tms.dbo.loads", kind="derive", output="NetAmt", op="-",
             left={"column": "Miles"}, right={"column": "CarrierCost"}),
        Rule(id="b", table="tms.dbo.loads", kind="derive", output="DoubleNet", op="*",
             left={"column": "NetAmt"}, right={"value": "2"}),
    ]
    cols, rows, probs = _silver_rows(p, "tms.dbo.loads")
    assert not probs, probs
    assert "net_amount" in cols and "double_net" in cols
    assert any(r[cols.index("double_net")] is not None for r in rows)


def test_map_values_into_existing_column_uses_standardized_name():
    p = make_project()
    p.rules = [Rule(id="m", table="tms.dbo.orders", kind="map_values", column="StatusCd",
                    output="OrderNum", mappings=[{"from": "C", "to": "CANCELLED"}])]
    cols, rows, probs = _silver_rows(p, "tms.dbo.orders")
    assert not probs, probs
    num_i, status_i = cols.index("order_number"), cols.index("status_code")
    by_id = {r[0]: r for r in rows}
    assert by_id[5005][num_i] == "CANCELLED"
    assert by_id[5005][status_i] == "C"
    assert by_id[5001][num_i] == "SO-5001"


# ---------------------------------------------------------------- audit fixes: dbt snapshots track untracked changes
def _dbt_dim_model_sql(d, g, history=False):
    from dwwizard.output import _jinja, dbt_dim_sql, dbt_history_sql
    body = dbt_history_sql(d, g) if history else dbt_dim_sql(d, g)[0]
    sql = _jinja(finalize(body, "duckdb"))
    return re.sub(r"\{\{\s*ref\('([^']+)'\)\s*\}\}",
                  lambda m: f"snapshots.{m.group(1)}", sql)


def _seed_snapshot(con, name, cols, states):
    """states: [(valid_from, {col: value})]; builds a dbt-like check snapshot."""
    con.execute("CREATE SCHEMA IF NOT EXISTS snapshots")
    coldefs = ", ".join(f'"{c}" VARCHAR' for c in cols)
    con.execute(f'CREATE TABLE snapshots.{name} ({coldefs}, "dbt_valid_from" TIMESTAMP, '
                f'"dbt_valid_to" TIMESTAMP)')
    prev = None
    for t, vals in states:
        if prev is not None:
            con.execute(f'UPDATE snapshots.{name} SET "dbt_valid_to" = ? '
                        f'WHERE "dbt_valid_from" = ? AND "dbt_valid_to" IS NULL', [t, prev])
        con.execute(f'INSERT INTO snapshots.{name} VALUES '
                    f'({", ".join("?" for _ in cols)}, ?, NULL)',
                    [vals[c] for c in cols] + [t])
        prev = t


def test_dbt_models_pick_up_untracked_attribute_changes():
    p = make_project("duckdb")
    p.keys.fold_lookups = False      # the hand-seeded snapshot below has fixed columns
    p.output.output = "dbt"
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"]),
             "tms.dbo.carriers": ScdChoice(type=3, tracked=["Phone"]),
             "tms.dbo.locations": ScdChoice(type=6, tracked=["LocName"]),
             "tms.dbo.tags": ScdChoice(type=4, tracked=["TagName"])}
    d = build_design(p)
    # snapshots must watch every attribute, not only the tracked ones
    files = bundle_files(p)
    snap_yml = files["dbt/dw_wizard/snapshots/snapshots.yml"]
    assert '"city"' in snap_yml and '"address_1"' in snap_yml and '"phone"' in snap_yml
    con = duckdb.connect()
    con.execute("CREATE SCHEMA IF NOT EXISTS gold")
    t0, t1, t2, t3 = "2026-01-01 00:00:00", "2026-02-01 00:00:00", \
        "2026-03-01 00:00:00", "2026-04-01 00:00:00"
    cust_cols = ["customer_id", "customer_name", "address_1", "city", "state_code",
                 "status_code", "created_date"]
    _seed_snapshot(con, "snap_customer", cust_cols, [
        (t0, dict(zip(cust_cols, [1, "A", "1 St", "X", "OH", "A", "2025-01-01"]))),
        (t1, dict(zip(cust_cols, [1, "A", "1 St", "Y", "OH", "A", "2025-01-01"]))),
        (t2, dict(zip(cust_cols, [1, "B", "1 St", "Y", "OH", "A", "2025-01-01"]))),
    ])
    sql = _dbt_dim_model_sql(d, d.gold_by_name("dim_customer"))
    con.execute(f"CREATE TABLE gold.dim_customer AS {sql}")
    rows = con.execute('SELECT customer_name, city, is_current, effective_from, effective_to '
                       'FROM gold.dim_customer WHERE customer_id = 1 ORDER BY effective_from').fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [("A", "Y", False), ("B", "Y", True)]
    assert str(rows[0][3]).startswith("1900-01-01")
    assert rows[0][4] == rows[1][3] and str(rows[1][4]).startswith("9999-12-31")

    car_cols = ["carrier_id", "carrier_name", "mc_number", "phone", "insurance_exp_date"]
    _seed_snapshot(con, "snap_carrier", car_cols, [
        (t0, dict(zip(car_cols, [10, "CarrierA", "MC1", "111", "2027-01-01"]))),
        (t1, dict(zip(car_cols, [10, "CarrierA2", "MC1", "111", "2027-01-01"]))),
        (t2, dict(zip(car_cols, [10, "CarrierA2", "MC1", "222", "2027-01-01"]))),
        (t3, dict(zip(car_cols, [10, "CarrierA3", "MC1", "222", "2027-01-01"]))),
    ])
    sql = _dbt_dim_model_sql(d, d.gold_by_name("dim_carrier"))
    con.execute(f"CREATE TABLE gold.dim_carrier AS {sql}")
    got = con.execute('SELECT carrier_name, phone, previous_phone FROM gold.dim_carrier '
                      'WHERE carrier_id = 10').fetchall()
    assert got == [("CarrierA3", "222", "111")], got

    loc_cols = ["location_id", "location_name", "city", "state", "zip", "latitude", "longitude"]
    _seed_snapshot(con, "snap_location", loc_cols, [
        (t0, dict(zip(loc_cols, [100, "Loc1", "C1", "OH", "43001", "1", "2"]))),
        (t1, dict(zip(loc_cols, [100, "Loc1", "C2", "OH", "43001", "1", "2"]))),
        (t2, dict(zip(loc_cols, [100, "Loc2", "C2", "OH", "43001", "1", "2"]))),
    ])
    sql = _dbt_dim_model_sql(d, d.gold_by_name("dim_location"))
    con.execute(f"CREATE TABLE gold.dim_location AS {sql}")
    rows = con.execute("SELECT location_name, current_location_name, city, is_current "
                       "FROM gold.dim_location WHERE location_id = 100 ORDER BY effective_from").fetchall()
    assert rows == [("Loc1", "Loc2", "C2", False), ("Loc2", "Loc2", "C2", True)], rows

    tag_cols = ["tag_id", "tag_name"]
    _seed_snapshot(con, "snap_tag", tag_cols, [
        (t0, {"tag_id": 1, "tag_name": "Hazmat"}),
        (t1, {"tag_id": 1, "tag_name": "Hazardous"}),
    ])
    sql = _dbt_dim_model_sql(d, d.gold_by_name("dim_history") if False else d.gold_by_name("dim_tag"))
    con.execute(f"CREATE TABLE gold.dim_tag AS {sql}")
    assert con.execute("SELECT tag_name FROM gold.dim_tag WHERE tag_id = 1").fetchall() == [("Hazardous",)]
    sql = _dbt_dim_model_sql(d, d.gold_by_name("dim_tag"), history=True)
    con.execute(f"CREATE TABLE gold.dim_tag_history AS {sql}")
    rows = con.execute("SELECT tag_name, is_current FROM gold.dim_tag_history WHERE tag_id = 1 "
                       "ORDER BY effective_from").fetchall()
    assert rows == [("Hazmat", False), ("Hazardous", True)], rows


# ---------------------------------------------------------------- audit fixes: dbt models parse + project privacy
def test_dbt_models_parse_for_every_target():
    from dwwizard.output import dbt_dim_sql, dbt_history_sql
    for target in ("tsql", "fabric", "spark", "duckdb"):
        p = make_project(target)
        p.output.output = "dbt"
        p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"]),
                 "tms.dbo.carriers": ScdChoice(type=3, tracked=["Phone"]),
                 "tms.dbo.locations": ScdChoice(type=6, tracked=["LocName"]),
                 "tms.dbo.tags": ScdChoice(type=4, tracked=["TagName"])}
        d = build_design(p)
        dialect = "tsql" if target == "fabric" else target
        for g in d.gold:
            if g.is_dim:
                sql, _ = dbt_dim_sql(d, g)
                sqlglot.parse_one(finalize(sql, target), read=dialect)
                if g.history:
                    sqlglot.parse_one(finalize(dbt_history_sql(d, g), target), read=dialect)
            else:
                _, sql = fact_select(d, g, table=lambda s, n: f'"{s}"."{n}"')
                sqlglot.parse_one(finalize(sql, target), read=dialect)


def test_bundle_project_file_has_no_sample_payload():
    from dwwizard.project import SourceInfo
    p = make_project("duckdb")
    p.sources["api"] = SourceInfo(kind="json", entity="orders",
                                  payload={"data": [{"email": "secret@example.com"}]})
    files = bundle_files(p)
    saved = files["project.dwwizard.json"]
    assert "secret@example.com" not in saved
    assert '"entity": "orders"' in saved


# ---------------------------------------------------------------- audit fixes: user edits to suggestions
def test_user_edits_to_grain_measures_and_links_reach_the_design():
    from dwwizard.models import DimLink
    p = make_project()
    sugg = {s.table: s for s in p.suggestions.tables}
    sugg["Orders"].grain = ["OrderID", "OrderNum"]
    sugg["Orders"].measures = ["TotalAmt"]
    sugg["Orders"].degenerate_dims = []
    loads = sugg["Loads"]
    loads.dimension_links = [l for l in loads.dimension_links if l.column != "CarrierID"]
    loads.dimension_links.append(DimLink(column="OrderID", dimension="Customers",
                                         dimension_key="tms.dbo.customers",
                                         dim_column="CustomerID", role="ordered_by"))
    d = build_design(p)
    order = d.gold_by_name("fact_order")
    assert order.grain == ["order_id", "order_number"]
    roles = {c.name: c.role for c in order.columns}
    assert roles["weight"] != "measure" and roles["total_amount"] == "measure"
    assert roles["order_number"] == "grain"
    load = d.gold_by_name("fact_load")
    key_cols = [l.key_col for l in load.links]
    assert "carrier_key" not in key_cols
    added = next(l for l in load.links if l.silver_col == "order_id")
    assert added.pairs == [("order_id", "customer_id")] and added.role == "ordered_by"
    assert added.key_col == "ordered_by_customer_key"


def test_edited_natural_key_for_dimension_with_declared_key():
    p = make_project()
    sugg = {s.table: s for s in p.suggestions.tables}
    sugg["StatusCodes"].natural_key = ["StatusCd", "StatusDesc"]
    d = build_design(p)
    dim = d.gold_by_name("dim_status_code")
    assert dim.natural_key == ["status_code", "status_description"]


# ---------------------------------------------------------------- audit fixes: Fabric transactions, UTC, locale
def test_fabric_procedures_use_transactions_without_xact_abort():
    files = bundle_files(make_project("fabric"))
    sql = files["sql/05_load_procedures.sql"]
    assert "BEGIN TRANSACTION" in sql and "COMMIT TRANSACTION" in sql
    assert "XACT_ABORT" not in sql


def test_scd_timestamps_are_utc_in_tsql_and_fabric():
    for target in ("tsql", "fabric"):
        files = bundle_files(make_project(target))
        sql = files["sql/05_load_procedures.sql"]
        assert "SYSUTCDATETIME()" in sql and "GETDATE()" not in sql, target
        assert "CURRENT_TIMESTAMP" not in sql, target


def test_dim_date_month_and_day_names_are_locale_independent_in_tsql():
    files = bundle_files(make_project("tsql"))
    sql = files["sql/04_dim_date.sql"]
    assert "DATENAME" not in sql
    assert "'January'" in sql and "'Monday'" in sql and "'Sunday'" in sql


# ---------------------------------------------------------------- audit fixes: Spark pipeline completeness
def test_spark_pipeline_loads_dim_date_and_runs_checks_notebook():
    p = make_project("spark")
    p.output.output = "pipeline"
    files = bundle_files(p)
    nb = json.loads(files["pipeline/notebooks/nb_load_gold.ipynb"])
    assert any("gold.dim_date" in "".join(c["source"]) for c in nb["cells"])
    checks_nb = files.get("pipeline/notebooks/nb_run_checks.ipynb")
    assert checks_nb is not None
    cnb = json.loads(checks_nb)
    body = "\n".join("".join(c["source"]) for c in cnb["cells"])
    assert "error-level" in body and "spark.sql" in body and "row_count_gold_fact_order" in body
    pipe = json.loads(files["pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json"])
    acts = {a["name"]: a for a in pipe["properties"]["activities"]}
    assert "Data quality" in acts
    dq_act = acts["Data quality"]
    assert dq_act["type"] == "TridentNotebook"
    assert dq_act["dependsOn"][0]["activity"] == "Load gold"


# ---------------------------------------------------------------- audit fixes: boolean natural key unknown member
def test_boolean_natural_key_unknown_literal_matches_in_every_renderer():
    from dwwizard.design import CType, unknown_literal
    from dwwizard.sqlgen import _unknown_nk
    assert _unknown_nk(CType("boolean")) == unknown_literal(CType("boolean")) == "FALSE"
    for target in ("tsql", "fabric", "spark", "duckdb"):
        sql = finalize(f"SELECT {_unknown_nk(CType('boolean'))} AS x", target)
        assert "FALSE" not in sql.upper() or target in ("spark", "duckdb"), target


# ---------------------------------------------------------------- remaining audit fixes: hash key encoding
def test_hash_keys_escape_delimiter_and_mark_nulls():
    from dwwizard.sqlgen import _sk_sql, lit
    con = duckdb.connect()

    def h(target, a, b):
        expr = _sk_sql([lit(a) if a is not None else "NULL",
                        lit(b) if b is not None else "NULL"], target)
        if target == "duckdb":
            return con.execute("SELECT " + expr).fetchone()[0]
        return expr

    pairs = [("x|y", "z"), ("x", "y|z"), ("a", None), (None, "a"), ("a", "b"),
             ("a|", "b"), ("\\N", None), ("\\N", "a"), ("a\\", "b"), ("a", "\\b")]
    duck = [h("duckdb", a, b) for a, b in pairs]
    assert len(set(duck)) == len(pairs), duck
    for target, dialect in (("tsql", "tsql"), ("fabric", "fabric"), ("spark", "spark")):
        expr = _sk_sql(['"a"', '"b"'], target)
        sqlglot.parse_one(f"SELECT {expr} FROM t", read=dialect)
        assert "COALESCE" in expr and "ESCAPE" not in expr


# ---------------------------------------------------------------- remaining audit fixes: case-sensitive SCD changes
def test_tsql_text_change_detection_is_binary_collation_safe():
    for target in ("tsql", "fabric"):
        p = make_project(target)
        p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"])}
        p.output.output = "dbt" if target == "fabric" else "sql"
        files = bundle_files(p)
        if target == "tsql":
            sql = files["sql/05_load_procedures.sql"]
        else:
            sql = files["dbt/dw_wizard/models/gold/dim_customer.sql"]
        assert "VARBINARY(MAX)" in sql, target


# ---------------------------------------------------------------- remaining audit fixes: lookup accepted values
def test_lookup_accepted_values_covers_up_to_500_codes():
    from dwwizard.ingest.csv_schema import parse_csv_text
    schema = parse_csv_text("table_name,column_name,data_type,is_primary_key\n"
                            "codes,code_id,int,Y\ncodes,label,varchar(20),N\n")
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    p = Project(schema=schema, suggestions=suggest(schema), naming=Naming(**naming),
                target="duckdb")
    d = build_design(p)
    samples = {"default.dbo.codes": SampleTable(
        columns=["code_id", "label"], rows=[[i, f"Code {i}"] for i in range(1, 61)])}
    rep = run_test(p, d, samples)
    key = next(k for k in rep.sample_values if k.startswith("gold.dim_code."))
    assert len(rep.sample_values[key]) == 60
    acc = [c for c in dq.suggest_checks(d, rep.sample_values) if c.kind == "accepted_values"]
    assert acc and len(acc[0].values) >= 61      # 60 codes + the unknown -1


# ---------------------------------------------------------------- remaining adds: second sample batch
def test_second_batch_applies_changed_rows_and_shows_scd_history():
    p = make_project("duckdb")
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"])}
    d = build_design(p)
    first = demo_samples()
    changed = demo_samples()
    cust = changed["tms.dbo.customers"]
    idx = [c.lower() for c in cust.columns].index("custname")
    cust.rows[0][idx] = "Contoso Foods Inc"
    rep = run_test(p, d, first, samples2=changed)
    assert not [s.error for s in rep.steps if not s.ok], [s.error for s in rep.steps if not s.ok]
    assert rep.batch2_changes.get("dim_customer", 0) >= 1, rep.batch2_changes
    assert any("Second load" in s for s in rep.summary), rep.summary
    dim_tbl = next(t for t in rep.tables if t.name == "gold.dim_customer")
    assert any("closed history version" in n for n in dim_tbl.notes), dim_tbl.notes
    hist = [s.label for s in rep.steps if s.label.startswith("second load: ")]
    assert hist, "second load steps are labelled"


def test_second_batch_without_changes_changes_nothing():
    p = make_project("duckdb")
    d = build_design(p)
    rep = run_test(p, d, demo_samples(), samples2=demo_samples())
    assert rep.batch2_changes == {}, rep.batch2_changes


# ---------------------------------------------------------------- remaining audit fixes: LLM review error handling
def test_llm_refine_handles_bad_model_output(monkeypatch):
    import sys
    import types
    from dwwizard import llm_refine
    from dwwizard.models import Schema, Suggestions

    class _Msg:
        content = [types.SimpleNamespace(type="text", text="this is not JSON")]

    class _Messages:
        def create(self, **kwargs):
            return _Msg()

    class _Client:
        messages = _Messages()

    fake = types.ModuleType("anthropic")
    fake.Anthropic = _Client
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    out = llm_refine.refine(Schema(), Suggestions(tables=[], add_date_dimension=False,
                                                  bus_matrix={}))
    assert out["enabled"] is True and out["changes"] == [] and out["questions"] == []
    assert out.get("error")


# ---------------------------------------------------------------- remaining adds: physical design
def test_tsql_bundle_has_idempotent_index_script_and_doc_section():
    p = make_project("tsql")
    files = bundle_files(p)
    sql = files.get("sql/07_indexes.sql", "")
    assert "CREATE NONCLUSTERED INDEX" in sql and "IF NOT EXISTS" in sql
    assert "ix_fact_order_customer_key" in sql and "ix_dim_customer_customer_id" in sql
    assert "Physical design" in files["docs/design.md"]
    for target in ("fabric", "spark", "duckdb"):
        assert "sql/07_indexes.sql" not in bundle_files(make_project(target))


# ---------------------------------------------------------------- remaining adds: ADF placeholder shapes
def test_adf_placeholders_use_valid_types():
    p = make_project("tsql")
    p.output.output = "pipeline"
    files = bundle_files(p)
    ls = json.loads(files["pipeline/adf/linkedService/ls_src_tms.json"])
    assert ls["properties"]["type"] == "AzureBlobFS"       # the dataset under it reads files
    assert ls["properties"]["typeProperties"] == {"url": "{{storage_url}}"}     # no value yet
    ds = json.loads(files["pipeline/adf/dataset/ds_src_tms__dbo__orders.json"])
    assert ds["properties"]["type"] == "DelimitedText"
    assert "location" in ds["properties"]["typeProperties"]


# ---------------------------------------------------------------- remaining adds: source-dated SCD history
def test_scd_effective_column_reaches_design():
    p = make_project("duckdb")
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"],
                                            effective_column="CreatedDt")}
    d = build_design(p)
    assert d.gold_by_name("dim_customer").effective_col == "created_date"
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"],
                                            effective_column="NoSuchColumn")}
    assert any("NoSuchColumn" in w and "effective" in w for w in build_design(p).warnings)


def test_scd_effective_date_from_source_column():
    import datetime as dt
    p = make_project("duckdb")
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"],
                                            effective_column="CreatedDt")}
    d, con = _warehouse(p)
    _load(d, con)
    con.execute("UPDATE bronze.tms__dbo__customers SET \"CustName\" = 'Contoso Foods Inc', "
                "\"CreatedDt\" = TIMESTAMP '2026-06-15 12:00:00' WHERE \"CustomerID\" = 1")
    _load(d, con)
    rows = con.execute("SELECT customer_name, effective_from, effective_to, is_current "
                       "FROM gold.dim_customer WHERE customer_id = 1 "
                       "ORDER BY effective_from").fetchall()
    assert [(r[0], r[3]) for r in rows] == [("Contoso Foods", False),
                                           ("Contoso Foods Inc", True)]
    assert rows[0][1].year == 1900
    assert rows[1][1] == dt.datetime(2026, 6, 15, 12, 0)
    assert rows[0][2] == rows[1][1]                     # closed at the source date, no gap
    # a source date older than the current version falls back to load time (no overlap)
    con.execute("UPDATE bronze.tms__dbo__customers SET \"CustName\" = 'Contoso Foods Old', "
                "\"CreatedDt\" = TIMESTAMP '2020-01-01 00:00:00' WHERE \"CustomerID\" = 1")
    _load(d, con)
    rows = con.execute("SELECT customer_name, effective_from, is_current "
                       "FROM gold.dim_customer WHERE customer_id = 1 "
                       "ORDER BY effective_from").fetchall()
    assert rows[-1][0] == "Contoso Foods Old" and rows[-1][2] is True
    assert rows[-1][1].year > 2020
    assert rows[-2][1] < rows[-1][1]


def test_dbt_effective_date_from_source_column():
    p = make_project("duckdb")
    p.keys.fold_lookups = False      # the hand-seeded snapshot below has fixed columns
    p.output.output = "dbt"
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName"],
                                            effective_column="CreatedDt")}
    d = build_design(p)
    con = duckdb.connect()
    con.execute("CREATE SCHEMA IF NOT EXISTS gold")
    cols = ["customer_id", "customer_name", "address_1", "city", "state_code",
            "status_code", "created_date"]
    states = [
        ("2026-01-01 00:00:00", dict(zip(cols, [1, "A", "1 St", "X", "OH", "A", "2024-01-01"]))),
        ("2026-02-01 00:00:00", dict(zip(cols, [1, "B", "1 St", "X", "OH", "A", "2026-06-15"]))),
        ("2026-03-01 00:00:00", dict(zip(cols, [1, "B", "1 St", "Y", "OH", "A", "2024-01-01"]))),
    ]
    _seed_snapshot(con, "snap_customer", cols, states)
    sql = _dbt_dim_model_sql(d, d.gold_by_name("dim_customer"))
    con.execute(f"CREATE TABLE gold.dim_customer AS {sql}")
    rows = con.execute("SELECT customer_name, city, is_current, effective_from, effective_to "
                       "FROM gold.dim_customer WHERE customer_id = 1 "
                       "ORDER BY effective_from").fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [("A", "Y", False), ("B", "Y", True)]
    assert str(rows[0][3]).startswith("1900-01-01")
    assert str(rows[0][4]).startswith("2026-06-15")
    assert str(rows[1][3]).startswith("2026-06-15")
    assert str(rows[1][4]).startswith("9999-12-31")
