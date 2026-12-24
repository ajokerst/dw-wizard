"""One thing, many sources: the customers of two systems as one dimension (step 2)."""
import json

import duckdb
import pytest
import shared_scenarios as S
import sqlglot

from dwwizard import conform, dq, lineage
from dwwizard.design import build_design
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import ColumnPrivacy, KeySettings, Naming, ScdChoice, SharedMember
from dwwizard.sample import run_test
from dwwizard.sqlgen import finalize, silver_views

DIALECT = {"tsql": "tsql", "fabric": "tsql", "spark": "spark", "duckdb": "duckdb"}


def dim(r):
    t = next(t for t in r.tables if t.name == "gold.dim_customer")
    return [dict(zip(t.preview_columns, row)) for row in t.preview]


def fact(r, name):
    t = next(t for t in r.tables if t.name == name)
    return [dict(zip(t.preview_columns, row)) for row in t.preview]


def test_two_systems_give_one_customer():
    p = S.project()
    d = build_design(p)
    assert [g.name for g in d.gold if g.is_dim] == ["dim_customer"]
    r = run_test(p, d, S.samples())
    assert all(s.ok for s in r.steps) and not r.rerun_changes
    got = {x["customer_match_id"]: x for x in dim(r)}
    assert set(got) == {"-1", "US100", "US200", "US300", "crm:3", "erp:C-4"}
    both = got["US100"]
    assert (both["crm_customer_id"], both["erp_client_number"]) == (1, "C-1")
    assert both["customer_name"] == "Contoso Foods"         # the first source wins
    assert got["US200"]["city"] == "Cleveland"              # and the second fills its gaps
    assert got["US300"]["customer_name"] == "Only in ERP"   # one name column, not two
    key = {k: v["customer_key"] for k, v in got.items()}
    assert {x["order_id"]: x["customer_key"] for x in fact(r, "gold.fact_orders")} == {
        10: key["US100"], 11: key["crm:3"], 12: key["-1"]}
    assert {x["invoice_id"]: x["customer_key"] for x in fact(r, "gold.fact_invoices")} == {
        20: key["US100"], 21: key["US300"], 22: key["-1"]}


def test_history_and_a_customer_that_arrives_late():
    p = S.project()
    later = S.samples("Cincinnati", "2026-03-01")
    later[S.ERP].rows.append(["C-9", "Late one", "US900", "Lima", 1])
    r = run_test(p, build_design(p), S.samples(), samples2=later)
    assert all(s.ok for s in r.steps), [s for s in r.steps if not s.ok]
    assert r.batch2_changes == {"dim_customer": 2}          # a new version and the late one
    old = [x for x in dim(r) if x["customer_match_id"] == "US100"]
    assert sorted((x["city"], x["is_current"]) for x in old) == [
        ("Cincinnati", True), ("Columbus", False)]
    late = next(x["customer_key"] for x in dim(r) if x["customer_match_id"] == "US900") \
        if any(x["customer_match_id"] == "US900" for x in dim(r)) else None
    waiting = next(x for x in fact(r, "gold.fact_invoices") if x["invoice_id"] == 22)
    assert waiting["customer_key"] != 1 and (late is None or waiting["customer_key"] == late)


def test_the_five_cs_check_the_match():
    p = S.project()
    r = run_test(p, build_design(p), S.samples())
    d = build_design(p)
    checks = dq.suggest_checks(d)
    mine = {c.id: c for c in checks if dq.area(c) == "conformed"}
    failed = {c.id: c.failures for c in run_test(p, d, S.samples(), checks=checks).checks
              if not c.passed}
    said = {mine[k].description: n for k, n in failed.items() if k in mine}
    assert said == {"Every customer of erp_clients is also in crm_customers": 2,
                    "Every customer of crm_customers has a value to match on": 1,
                    "Every customer of erp_clients has a value to match on": 1}
    # a number no customer has is still reported, against the source's own table
    assert any("Source value client_number has a match in erp_clients" in dq.describe(c)
               and failed.get(c.id) == 1 for c in checks)
    assert r.ok


@pytest.mark.parametrize("standard", ["house", "dbt", "upper", "readable"])
@pytest.mark.parametrize("scd", [1, 2, 3, 4, 5, 6, 7])
def test_every_history_type_and_naming_standard(scd, standard):
    p = S.project(scd=scd)
    names = {t.full_name: [c.name for c in t.columns] for t in p.schema_.tables}
    p.naming = Naming(**standardize_schema_names(names, standard=standard)) \
        if standard != "readable" else Naming(**standardize_schema_names(names))
    p.scd = {S.CRM: ScdChoice(type=scd, tracked=["City"], mini=["IsActive"] if scd == 5 else [],
                              effective_column="LastModified" if scd in (2, 4, 6) else None)}
    p.extracts = {"crm": "full", "erp": "full"}
    d = build_design(p)
    first = S.samples()
    later = S.samples("Cincinnati", "2026-03-01")
    later[S.CRM].rows.pop(2)                                # customer 3 is gone
    r = run_test(p, d, first, samples2=later)
    assert all(s.ok for s in r.steps), [s for s in r.steps if not s.ok][:2]
    assert not r.rerun_changes
    assert not [c for c in r.checks if c.error], [c for c in r.checks if c.error][:2]
    gone = [x for x in dim(r) if "crm:3" in x.values()]
    assert gone and all(x["is_deleted"] for x in gone)


@pytest.mark.parametrize("output", ["sql", "dbt", "pipeline"])
@pytest.mark.parametrize("target", ["tsql", "fabric", "spark", "duckdb"])
def test_every_output_has_the_shared_view(target, output):
    p = S.project(target)
    p.output.output = output
    p.contracts.on = True
    files = bundle_files(p)
    text = "\n".join(files.values())
    assert "customer_match_id" in text and "One thing, many sources" in files["docs/design.md"]
    for v in silver_views(build_design(p), p)[0]:
        sqlglot.parse_one(finalize(v.sql, target), read=DIALECT[target])
    if output == "dbt":
        model = next(v for k, v in files.items() if k.endswith("silver_customer.sql"))
        assert "ref('silver_crm_customers')" in model and "ref('silver_erp_clients')" in model


def test_lineage_follows_both_sources():
    p = S.project()
    d = build_design(p)
    got = lineage.lineage(d, p)
    into = {tuple(x["from"]) for x in got["links"] if x["to"] == ["silver:customer", "customer_name"]}
    assert into == {("silver:crm_customers", "customer_name"), ("silver:erp_clients", "client_name")}
    rows = bundle_files(p)["docs/data_dictionary.csv"].splitlines()
    assert any(x.startswith("erp,dbo,Clients,ClientName") and "dim_customer.customer_name" in x
               for x in rows)


def test_personal_match_columns_are_never_shown():
    p = S.project()
    p.schema_.tables[0].columns[2].name = p.schema_.tables[2].columns[2].name = "Email"
    from dwwizard.suggest import suggest
    p.suggestions = suggest(p.schema_)
    for m in p.shared[0].members:
        m.match = ["Email"]
    s = S.samples()
    for k in (S.CRM, S.ERP):
        s[k].columns[2] = "Email"
    d = build_design(p)
    assert next(c for c in d.shared[0].columns if c.name == "customer_match_id").ctype.base == "bigint"
    r = run_test(p, d, s)
    assert all(x.ok for x in r.steps) and len(dim(r)) == 6
    # said not to be personal: the value itself is fine
    p.security.columns = [ColumnPrivacy(table=t, column="Email", action="not_personal")
                          for t in (S.CRM, S.ERP)]
    assert build_design(p).shared[0].columns[0].ctype.base == "varchar"
    # it cannot be left out while it recognizes people
    p.security.columns = [ColumnPrivacy(table=S.CRM, column="Email", action="remove")]
    assert any("recognizes the same record" in w for w in build_design(p).warnings)


def test_an_encrypted_column_is_encrypted_from_both_sources():
    p = S.project("tsql")
    p.security.columns = [ColumnPrivacy(table=S.CRM, column="City", action="keep", encrypt=True)]
    d = build_design(p)
    assert {k for k, _, _ in d.secrets} == {S.CRM, S.ERP}
    assert "gold.dim_customer.city" in d.hidden
    assert bundle_files(p)["sql/10_security.sql"]


@pytest.mark.parametrize("change,why", [
    (lambda p: p.shared[0].members.pop(), "fewer than two"),
    (lambda p: p.shared[0].members[1].match.clear(), "same number of columns"),
    (lambda p: setattr(p.shared[0].members[1], "match", ["Nope"]), "no column Nope"),
    (lambda p: p.kind_overrides.update({S.ERP: "fact"}), "not a dimension"),
    (lambda p: p.suggestions.tables[2].natural_key.append("City"), "one key column"),
])
def test_what_cannot_be_joined_is_said_and_stays_apart(change, why):
    p = S.project()
    change(p)
    d = build_design(p)
    assert any(why in w for w in d.warnings), d.warnings
    assert not d.shared
    r = run_test(p, d, S.samples())
    assert all(s.ok for s in r.steps)


def test_switched_off_is_the_same_as_not_there():
    p, q = S.project(), S.project(joined=False)
    p.shared[0].on = False
    assert [g.name for g in build_design(p).gold] == [g.name for g in build_design(q).gold]


def test_ideas_find_the_columns_and_the_spelling():
    p = S.project(joined=False)
    got, = conform.suggest(p, S.samples())
    assert got["name"] == "customer" and got["ignore_punctuation"] is True
    assert [m["match"] for m in got["members"]] == [["VatNumber"], ["VatNo"]]
    assert got["members"][1]["columns"] == {"ClientName": "CustomerName"}
    assert conform.suggest(S.project(), {}) == []           # joined already


def test_counters_are_never_offered_as_a_match():
    """1, 2, 3 in two systems are two counters. Matching on them would join strangers."""
    p = S.project(joined=False)
    p.schema_.tables[2].columns[0].data_type = "int"
    p.schema_.tables[0].columns[2].name, p.schema_.tables[2].columns[2].name = "Note", "Memo"
    s = S.samples()
    s[S.CRM].columns[2], s[S.ERP].columns[2] = "Note", "Memo"
    s[S.ERP].rows = [[i + 1, *r[1:]] for i, r in enumerate(s[S.ERP].rows)]
    got = conform.suggest(p, s)[0]
    assert got["members"][0]["match"] != ["CustomerID"]


def test_the_match_report():
    p = S.project()
    a, b = conform.look(p, S.samples())["groups"][0]["members"]
    assert (a["rows"], a["blank"]) == (3, 1)
    assert (b["matched"], b["missing"], b["blank"], b["examples"]) == (2, 1, 1, ["US300"])
    json.dumps(conform.look(p, {}))                         # works without rows


def test_three_sources_and_two_records_with_the_same_number():
    p = S.project()
    t = p.schema_.tables[0].model_copy(deep=True)
    t.source = "shop"
    p.schema_.tables.append(t)
    from dwwizard.suggest import suggest
    p.suggestions = suggest(p.schema_)
    p.kind_overrides["shop.dbo.customers"] = "dimension"
    p.shared[0].members.append(SharedMember(table="shop.dbo.customers", match=["VatNumber"]))
    s = S.samples()
    s["shop.dbo.customers"] = S.rows(s[S.CRM].columns, [
        (7, "Shop only", "US-700", "Mansfield", 1, "2026-01-01"),
        (8, "Older double", "US 700", "Marion", 1, "2025-01-01")])
    d = build_design(p)
    r = run_test(p, d, s, checks=dq.suggest_checks(d))
    got = [x for x in dim(r) if x["customer_match_id"] == "US700"]
    assert len(got) == 1 and got[0]["customer_name"] == "Shop only"      # the newest of the two
    assert any(c.failures == 1 and c.description.startswith("No two rows of shop_customers")
               for c in r.checks)
    assert all(x.ok for x in r.steps)


def test_hash_keys_and_no_unknown_member():
    for keys in (KeySettings(strategy="hash"), KeySettings(unknown_member=False)):
        p = S.project()
        p.keys = keys
        r = run_test(p, build_design(p), S.samples())
        assert all(s.ok for s in r.steps) and not r.rerun_changes
    assert duckdb.__version__


def test_two_days_on_a_real_warehouse(tmp_path):
    """The same two days tests/live_sqlserver_check.py plays on SQL Server and live_dbt_check.py
    with dbt."""
    import test_warehouse_tool as W

    from dwwizard.sample import load_bronze
    p = S.project()
    p.extracts = {"crm": "full", "erp": "full"}
    W.write(tmp_path, p)
    (tmp_path / "settings" / "dev.toml").write_text(W.SETTINGS)
    assert W.tool(tmp_path, "deploy", "--env", "dev", "--yes")[0] == 0

    def fill(samples):
        with W.opened(tmp_path) as con:
            for s in build_design(p).silver:
                con.execute(f"DROP TABLE bronze.{s.bronze_name}")
            load_bronze(con, build_design(p), samples, [], [])
    assert S.two_days(fill, lambda: W.tool(tmp_path, "load", "--env", "dev"),
                      lambda sql: W.ask(tmp_path, sql)) == []


def test_joining_in_a_warehouse_that_runs_keeps_keys_and_history(tmp_path):
    import test_warehouse_tool as W

    from dwwizard.sample import load_bronze

    def write(p):
        W.write(tmp_path, p)
        (tmp_path / "settings" / "dev.toml").write_text(W.SETTINGS)

    def fill(p, samples):
        d = build_design(p)
        with W.opened(tmp_path) as con:
            for s in d.silver:
                con.execute(f"DROP TABLE bronze.{s.bronze_name}")
            load_bronze(con, d, samples, [], [])
    assert S.join_later("duckdb", write, lambda *w: W.tool(tmp_path, *w, "--env", "dev"), fill,
                        lambda sql: W.ask(tmp_path, sql)) == []


def test_a_key_the_rows_do_not_have_stops_the_deploy(tmp_path):
    import test_warehouse_tool as W
    p = S.named(S.project(joined=False))
    W.write(tmp_path, p)
    (tmp_path / "settings" / "dev.toml").write_text(W.SETTINGS)
    assert W.tool(tmp_path, "deploy", "--env", "dev", "--yes")[0] == 0
    code, said = W.tool(tmp_path, "load", "--env", "dev")       # the unknown member is a row
    assert code == 0, said
    next(t for k, t in p.naming.tables.items() if "Clients" in k).columns["ClientNo"] = "client_ref"
    W.write(tmp_path, p)
    code, said = W.tool(tmp_path, "deploy", "--env", "dev", "--yes")
    assert code == 1 and "gold.dim_client tells its rows apart by client_ref now" in said, said
