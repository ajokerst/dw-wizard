"""Column naming standards (docs/column-naming.md): names, lint, and that a standard only
changes names, never the model or the numbers."""
import json
import random
import re

import pytest
from fastapi.testclient import TestClient

import industry as I
from dwwizard.api import app
from dwwizard.design import FIXED_COLUMNS, build_design
from dwwizard.models import Schema
from dwwizard.naming import (STANDARDS, column_standard_name, lint_column,
                             parse_abbreviations,                             standardize_schema_names)
from dwwizard.output import bundle_files
from dwwizard.project import Naming, Rule, RuleValue
from dwwizard.suggest import column_prefix
from test_reload_matches_rebuild import GRAINS, fact_rows, type1, warehouse


@pytest.mark.parametrize("column,data_type,house,dbt", [
    ("CustNm", "varchar(50)", "customer_nm", "customer_name"),
    ("StatusCd", "char(1)", "status_cd", "status_code"),
    ("OrderDate", "date", "order_dt", "order_date"),
    ("ModifiedDate", "datetime", "modified_ts", "modified_at"),
    ("LastEditedWhen", "datetime2", "last_edited_ts", "last_edited_at"),
    ("DateCreated", "datetime", "created_ts", "created_at"),
    ("date_of_birth", "date", "birth_dt", "birth_date"),
    ("StartTime", "time", "start_tm", "start_time"),
    ("TaxAmt", "decimal(9,2)", "tax_amt", "tax_amount"),
    ("Freight", "money", "freight_amt", "freight_amount"),
    ("UnitPrice", "money", "unit_price", "unit_price"),
    ("InvoiceNbr", "varchar(20)", "invoice_num", "invoice_number"),
    ("Active", "bit", "is_active", "is_active"),
    ("ActiveFlag", "bit", "is_active", "is_active"),
    ("HasCoupon", "bit", "has_coupon", "has_coupon"),
    ("ship_flag", "char(1)", "ship_flg", "ship_flag"),
    ("ID", "int", "customer_id", "customer_id"),
    ("Name", "varchar(50)", "customer_nm", "customer_name"),
    ("tbl_CustomerID", "int", "customer_id", "customer_id"),
    ("intCustomerId", "int", "customer_id", "customer_id"),
    ("Date_int", "int", "customer_dt", "customer_date"),
    ("Comments", "varchar(max)", "comment", "comment"),
    ("Miles", "int", "miles", "miles"),
])
def test_names(column, data_type, house, dbt):
    for standard, want in (("house", house), ("dbt", dbt)):
        got = column_standard_name(column, data_type, "Customers", standard)
        assert got == want
        assert lint_column(got, data_type, "Customers", standard) == []      # stable


def test_shared_table_prefix_is_dropped_and_own_abbreviations_apply():
    assert column_standard_name("c_name", "varchar(25)", "customer", "house", None, "c_") \
        == "customer_nm"
    assert column_standard_name("WhCd", "char(3)", "stock", "house", {"wh": "warehouse"}) \
        == "warehouse_cd"


@pytest.mark.parametrize("name,why", [("OrderDate", "lowercase"), ("order__dt", "lowercase"),
                                      ("tbl_order_dt", "drop the tbl_"), ("pk_order", "drop the"),
                                      ("order_date", "gives order_dt")])
def test_lint(name, why):
    assert why in lint_column(name, "date", "orders", "house")[0]


def _rows(name, seed):
    tables = I.load(name)["tables"]
    rng = random.Random(seed)
    one = I.random_rows(tables, rng)
    return tables, [I.samples(tables, I.as_rows(x))
                    for x in (one, I.mutate(tables, one, rng, delete=set()))]


def _project(tables, standard, grain="line"):
    p = type1(I.project(tables))
    t = p.schema_.tables
    p.naming = Naming(**standardize_schema_names(
        {x.full_name: [(c.name, c.data_type) for c in x.columns] for x in t}, None, standard,
        {x.full_name: column_prefix(x) for x in t}))
    p.grain_choices = {h.line: grain for h in p.suggestions.header_lines}
    return p


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("standard", ["house", "dbt", "upper"])
def test_a_standard_changes_names_only(name, standard):
    tables, batches = _rows(name, name)
    for grain in GRAINS if I.project(tables).suggestions.header_lines else ["line"]:
        a, con_a = warehouse(_project(tables, "readable", grain), *batches)
        b, con_b = warehouse(_project(tables, standard, grain), *batches)
        assert [(g.name, g.fact_type, [c.role for c in g.columns]) for g in a.gold] == \
            [(g.name, g.fact_type, [c.role for c in g.columns]) for g in b.gold]
        assert a.warnings == b.warnings
        for ga, gb in zip(a.gold, b.gold):
            if not ga.is_dim and ga.grain:
                assert fact_rows(a, con_a, ga) == fact_rows(b, con_b, gb), ga.name


def test_house_names_reach_gold_with_sk_keys():
    d = build_design(_project(I.load("retail")["tables"], "house"))
    dim, fact = d.gold_by_name("dim_store"), d.gold_by_name("fact_pos_transaction_item")
    assert dim.sk == "store_sk" and "store_nm" in [c.name for c in dim.columns]
    names = [c.name for c in fact.columns]
    assert {"store_sk", "product_sk", "discount_amt", "transaction_ts"} <= set(names)
    assert not [n for g in d.gold for n in [c.name for c in g.columns]
                if not re.fullmatch(r"[a-z][a-z0-9_]*", n)]


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "pipeline"),
                                           ("spark", "sql"), ("tsql", "dbt")])
def test_every_output_renders_and_documents_the_standard(target, output):
    p = _project(I.load("healthcare")["tables"], "house")
    p.target, p.output.output = target, output
    files = bundle_files(p)
    assert "House standard" in files["docs/naming.md"] and "status_cd" in files["docs/naming.md"]
    assert "patients,birth_date,date,patient,birth_dt" in files["docs/data_dictionary.csv"]


def test_edited_names_are_used_as_typed_and_reported():
    p = _project(I.load("retail")["tables"], "house")
    p.naming.tables["s.dbo.stores"].columns["city"] = "town_name"
    d = build_design(p)
    assert "town_name" in [c.name for c in d.gold_by_name("dim_store").columns]
    assert any("store.town_name" in n for n in d.notes)


def test_rules_work_on_renamed_columns():
    tables, batches = _rows("retail", 1)
    p = _project(tables, "house")
    key = "s.dbo.pos_transaction_items"
    p.rules = [Rule(id="a", table=key, kind="derive", op="*", output="gross_amt",
                    left=RuleValue(column="quantity"), right=RuleValue(column="unit_price"))]
    d, con = warehouse(p, *batches)
    assert con.execute("SELECT COUNT(*) FROM gold.fact_pos_transaction_item WHERE "
                       "ABS(gross_amt - quantity * unit_price) > 0.01").fetchone() == (0,)


def test_api_and_old_projects():
    c = TestClient(app)
    schema = json.loads(Schema(**I.project(I.load("banking")["tables"]).schema_.model_dump())
                        .model_dump_json())
    n = c.post("/api/naming", json={"schema": schema, "standard": "house"}).json()
    assert n["standard"] == "house" and not n["collisions"]
    assert c.post("/api/naming/check", json={"schema": schema, "naming": n}).json() == {}
    n["tables"]["s.dbo.branches"]["columns"]["branch_name"] = "BranchName"
    bad = c.post("/api/naming/check", json={"schema": schema, "naming": n}).json()
    assert list(bad) == ["s.dbo.branches"]
    assert set(c.get("/api/config").json()["naming_standards"]) == set(STANDARDS)
    old = Naming(tables=n["tables"])            # a project saved before standards existed
    assert old.standard == "readable"


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("target,output", [("tsql", "pipeline"), ("fabric", "sql"), ("spark", "sql"),
                                           ("tsql", "dbt"), ("fabric", "dbt")])
def test_upper_case_spells_every_column_one_way(name, target, output):
    """Fabric Warehouse tells ID and id apart, so a column may have one spelling only."""
    p = _project(I.load(name)["tables"], "upper")
    p.target, p.output.output = target, output
    d = build_design(p)
    names = {c.name for t in d.silver + d.gold for c in t.columns}
    assert all(n == n.upper() or n in FIXED_COLUMNS for n in names)
    upper = {n for n in names if n not in FIXED_COLUMNS and any(ch.isalpha() for ch in n)}
    tables = {x.name for x in d.silver + d.gold} | {x.bronze_name for x in d.silver}
    bronze = {c for s in d.silver for c, _, _ in s.bronze_columns}
    for path, text in bundle_files(p).items():
        if not path.endswith((".sql", ".yml")) or "bronze" in path:
            continue
        for q in re.findall(r"[\[\"`]([a-z][a-z0-9_]*)[\]\"`]", text):
            assert q.upper() not in upper or q in tables | bronze, (path, q)
        for q in re.findall(r"- name: ([a-z]\w*)$", text, re.M):
            assert q.upper() not in upper or q in tables or path.endswith("sources.yml"), (path, q)


def test_abbreviation_list_shortens_and_is_stable():
    csv_text = "\ufeffWord,Abbreviation\nCustomer,CUST\nAccount,ACCT\nTwo Words,TW\n"
    abbr, skipped = parse_abbreviations(csv_text)
    assert abbr == {"cust": "customer", "acct": "account"} and skipped == ["Two Words,TW"]
    got = column_standard_name("CustomerAccountNumber", "varchar(20)", "x", "upper", abbr,
                               shorten=True)
    assert got == "CUST_ACCT_NUM"
    assert lint_column(got, "varchar(20)", "x", "upper", abbr, True) == []
    assert lint_column("cust_id", "int", "x", "upper", abbr, True) == [
        "use capital words joined with single underscores"]
    assert parse_abbreviations("ACCT,Account\nQTY,Quantity")[0] == {"acct": "account",
                                                                    "qty": "quantity"}
    assert column_standard_name("CustomerName", "varchar(20)", "x", "house", abbr,
                                shorten=True) == "cust_nm"


@pytest.mark.parametrize("name", ["retail", "insurance", "banking"])
@pytest.mark.parametrize("standard", ["upper", "house"])
def test_shortened_names_load_the_same_facts(name, standard):
    tables, batches = _rows(name, name)
    a, con_a = warehouse(_project(tables, "readable"), *batches)
    p = _project(tables, standard)
    abbr = {"cust": "customer", "prod": "product", "str": "store", "pol": "policy", "acct": "account",
            "trans": "transaction", "tot": "total"}
    t = p.schema_.tables
    p.naming = Naming(**standardize_schema_names(
        {x.full_name: [(c.name, c.data_type) for c in x.columns] for x in t}, abbr, standard,
        {x.full_name: column_prefix(x) for x in t}, True))
    b, con_b = warehouse(p, *batches)
    keys = {c.name.lower() for g in b.gold for c in g.columns if c.role in ("sk", "key")}
    assert not [k for k in keys if set(k.split("_")) & set(abbr.values())], keys
    for ga, gb in zip(a.gold, b.gold):
        if not ga.is_dim and ga.grain:
            assert fact_rows(a, con_a, ga) == fact_rows(b, con_b, gb), ga.name
