"""Data contracts: what sources promise (checked before gold), what the warehouse promises."""
import contextlib
import http.server
import json
import pathlib
import threading

import jsonschema
import pytest
import test_warehouse_tool as W
import v09_scenarios as V
import yaml

from dwwizard import contracts
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.project import (ColumnPrivacy, ContractSettings, FactSettings, KeySettings,
                              PublishedContract, SecuritySettings, SourcePromise, TablePromise)

SCHEMAS = pathlib.Path(__file__).parent / "fixtures" / "odcs"      # Apache-2.0, bitol.io


def project(target="duckdb", output="sql", on_break="stop", **more):
    p = V.project(target)
    p.output.output = output
    p.metrics = list(V.METRICS)
    p.contracts = ContractSettings(
        on=True, owner="Data team", contact="data@example.com", refresh_hours=24,
        sources={"shop": SourcePromise(owner="Shop team", contact="shop@example.com",
                                       on_break=on_break)},
        promises={"shop.dbo.orders": TablePromise(allowed={"Status": ["ok", "X"]})})
    for k, v in more.items():
        setattr(p.contracts, k, v)
    return p


def deploy(folder, p):
    W.write(folder, p)
    (folder / "settings" / "dev.toml").write_text(W.SETTINGS)
    return W.tool(folder, "deploy", "--env", "dev", "--yes")


@contextlib.contextmanager
def webhook():
    got = []

    class Hook(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", got
    finally:
        server.shutdown()
        server.server_close()


def gold(folder):
    return W.ask(folder, "SELECT order_id, amount FROM gold.fact_order ORDER BY 1")


GOOD = W.ORDERS
BAD = GOOD + [(None, 1, "2026-03-02", 5, "??", "2026-03-02")]


# ---------------------------------------------------------------- source contracts, running
def test_a_broken_promise_stops_the_load_before_gold(tmp_path):
    code, said = deploy(tmp_path, project())
    assert code == 0, said
    W.fill(tmp_path)
    code, said = W.tool(tmp_path, "load", "--env", "dev")
    assert code == 0 and "ok       contract shop" in said, said
    before = gold(tmp_path)
    assert len(before) == 3
    W.fill(tmp_path, BAD)
    code, said = W.tool(tmp_path, "load", "--env", "dev")
    assert code == 1, said
    assert "dbo.Orders: OrderID is never empty (1 broken)" in said
    assert "Status is one of: ok, X (1 broken)" in said
    assert "Ask Shop team (shop@example.com)" in said
    assert gold(tmp_path) == before                     # gold was not touched
    log = W.ask(tmp_path, "SELECT contract, table_name, promise, broken, on_break FROM "
                          "ops.contract_log ORDER BY promise")
    assert log == [("shop", "dbo.Orders", "OrderID is never empty", 1, "stop"),
                   ("shop", "dbo.Orders", "Status is one of: ok, X", 1, "stop")]
    code, said = W.tool(tmp_path, "status", "--env", "dev")
    assert "failed   contract shop" in said and "OrderID is never empty" in said
    # The source is corrected: restart carries on at the contract, and gold is loaded.
    W.fill(tmp_path, GOOD + [(4, 1, "2026-03-02", 5, "ok", "2026-03-02")])
    code, said = W.tool(tmp_path, "load", "--env", "dev", "--restart")
    assert code == 0, said
    assert len(gold(tmp_path)) == 4


def test_warn_loads_and_tells_someone(tmp_path):
    p = project(on_break="warn")
    p.output.stop_on_failed_checks = False
    deploy(tmp_path, p)
    W.fill(tmp_path, GOOD + [(4, 1, "2026-03-02", 5, "??", "2026-03-02")])
    with webhook() as (url, got):
        (tmp_path / "settings" / "dev.toml").write_text(W.SETTINGS + 'webhook_from = "env:HOOK"\n')
        code, said = W.tool(tmp_path, "load", "--env", "dev", HOOK=url)
    assert code == 0, said
    assert "WARNING contract shop: Broken promises: dbo.Orders: Status" in said
    assert len(gold(tmp_path)) == 4
    assert any("Look at this, the load went on" in json.dumps(x) for x in got)
    # A warning is not a failure: there is nothing to restart.
    code, said = W.tool(tmp_path, "load", "--env", "dev", "--restart")
    assert code == 0 and "everything runs" in said


def test_an_old_bad_copy_that_was_corrected_does_not_stop_the_load(tmp_path):
    deploy(tmp_path, project())
    W.fill(tmp_path, [(1, 1, "2026-03-01", 10, "??", "2026-03-01"),
                      (1, 1, "2026-03-01", 10, "ok", "2026-03-02")])
    code, said = W.tool(tmp_path, "load", "--env", "dev")
    assert code == 0, said


def test_a_full_copy_with_a_repeated_key_or_no_rows_is_caught(tmp_path):
    deploy(tmp_path, project())
    W.fill(tmp_path)
    with W.opened(tmp_path) as con:
        con.execute("INSERT INTO bronze.crm__dbo__customers VALUES (1, 'Again')")
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert code == 1 and "BROKEN   crm" in said and "CustomerID appears once (1 broken)" in said
    assert "kept     shop" in said and gold(tmp_path) == []         # nothing was loaded
    with W.opened(tmp_path) as con:
        con.execute("DELETE FROM bronze.crm__dbo__customers")
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert "dbo.Customers: has at least 1 row (1 broken)" in said


def test_freshness_and_the_window_of_a_big_table(tmp_path):
    p = project()
    p.contracts.sources["shop"].max_age_days = 2
    p.facts = {"shop.dbo.orders": FactSettings(compare_days=30)}
    deploy(tmp_path, p)
    W.fill(tmp_path, [(1, 1, "2020-01-01", 10, "??", "2020-01-01"),
                      (2, 1, "2020-03-01", 10, "ok", "2020-03-01")])
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert "the newest UpdatedAt is at most 2 days old (1 broken)" in said
    assert "Status is one of" not in said           # old rows are not read again on every load
    with W.opened(tmp_path) as con:
        con.execute("UPDATE bronze.shop__dbo__orders SET \"UpdatedAt\" = now()::timestamp, "
                    "\"Status\" = 'ok'")
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert "kept     shop" in said


def test_refresh_promise_uses_the_run_log(tmp_path):
    deploy(tmp_path, project())
    W.fill(tmp_path)
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert code == 1 and "every 24 hours: no good load yet" in said
    assert W.tool(tmp_path, "load", "--env", "dev")[0] == 0
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert code == 0 and "kept     a good load every 24 hours" in said, said
    with W.opened(tmp_path) as con:
        con.execute("UPDATE ops.run_log SET ended_at = ended_at - INTERVAL 30 HOUR")
    code, said = W.tool(tmp_path, "contract", "--env", "dev")
    assert code == 1 and "last good load 30.0 hours ago" in said


# ---------------------------------------------------------------- the warehouse contract
def test_deploy_stops_before_it_breaks_what_people_were_promised(tmp_path):
    code, said = deploy(tmp_path, project())
    assert code == 0 and "contract version 1.0.0" in said, said
    first = W.ask(tmp_path, "SELECT * FROM ops.contract")
    assert any(r[1] == "gold.fact_order.status" for r in first)
    p = project()
    p.security = SecuritySettings(columns=[ColumnPrivacy(
        table="shop.dbo.orders", column="Status", action="remove", kind="name")])
    p.contracts.promises = {}
    p.metrics[0] = p.metrics[0].model_copy(update={"kind": "average"})
    code, said = deploy(tmp_path, p)
    assert code == 1, said
    assert "breaks the contract people have (version 1.0.0): column gold.fact_order.status is " \
           "gone" in said
    assert "metric Sales means something else now" in said
    assert W.ask(tmp_path, "SELECT * FROM ops.contract") == first       # nothing changed
    code, said = W.tool(tmp_path, "deploy", "--env", "dev", "--yes", "--skip-decisions")
    assert code == 0, said
    now = W.ask(tmp_path, "SELECT item FROM ops.contract")
    assert ("gold.fact_order.status",) not in now


def test_a_new_column_is_no_reason_to_stop(tmp_path):
    p = project()
    p.contracts.tables = ["gold.fact_order"]
    assert deploy(tmp_path, p)[0] == 0
    code, said = deploy(tmp_path, project())        # now dimensions are promised too
    assert code == 0 and "new table gold.dim_customer" in said and "is the same" in said, said


def test_versions_follow_the_change():
    p = project()
    d = build_design(p)
    now = contracts.items(d, p)
    assert contracts.version(d, p)["version"] == "1.0.0"
    p.contracts.published = PublishedContract(version="1.4.0", items=now)
    assert contracts.version(d, p) == {"version": "1.4.0", "published": "1.4.0", "breaking": [],
                                       "safe": []}
    p.contracts.published.items = now[:-3]
    assert contracts.version(d, p)["version"] == "1.5.0"
    p.contracts.published.items = now + [["column", "gold.fact_order.gone", "INT"]]
    got = contracts.version(d, p)
    assert got["version"] == "2.0.0" and got["breaking"] == ["column gold.fact_order.gone is gone"]


@pytest.mark.parametrize("was,now,breaks", [
    ("INT", "BIGINT", False), ("BIGINT", "INT", True), ("VARCHAR(20)", "VARCHAR(50)", False),
    ("VARCHAR(50)", "VARCHAR(20)", True), ("NVARCHAR(20)", "NVARCHAR(MAX)", False),
    ("VARCHAR(MAX)", "VARCHAR(20)", True), ("VARCHAR", "VARCHAR(20)", True),
    ("DECIMAL(10,2)", "DECIMAL(12,2)", False), ("DECIMAL(10,2)", "DECIMAL(10,4)", True),
    ("DATE", "DATETIME2(6)", True), ("INT, never empty", "INT", True),
    ("INT", "INT, never empty", False), ("DATETIME2(6)", "DATETIME2(6)", False)])
def test_which_type_changes_break(was, now, breaks):
    breaking, _ = contracts.changes([["column", "gold.f.c", was]], [["column", "gold.f.c", now]])
    assert bool(breaking) is breaks


def test_a_table_that_goes_is_one_line_and_the_refresh_time_can_only_get_better():
    old = [["table", "gold.f", "One row per id"], ["column", "gold.f.a", "INT"],
           ["column", "gold.f.b", "INT"], ["refresh", "gold", "every 12 hours"]]
    breaking, safe = contracts.changes(old, [["refresh", "gold", "every 24 hours"]])
    assert breaking == ["table gold.f is gone", "refresh: every 12 hours -> every 24 hours"]
    assert contracts.changes(old, old[:-1] + [["refresh", "gold", "every 6 hours"]])[0] == []


# ---------------------------------------------------------------- the files
def _valid(doc):
    for name in ("odcs-json-schema-v3.1.0.json", "odcs-json-schema-v3.2.0.json"):
        schema = json.loads((SCHEMAS / name).read_text(encoding="utf-8"))
        cls = jsonschema.validators.validator_for(schema)
        bad = [f"{'/'.join(map(str, e.absolute_path))}: {e.message[:200]}"
               for e in cls(schema).iter_errors(doc)]
        assert not bad, (name, bad[:5])


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "pipeline"),
                                           ("spark", "pipeline"), ("duckdb", "dbt")])
def test_the_files_follow_the_open_standard(target, output):
    p = project(target, output)
    p.contracts.sources["shop"].max_age_days = 1
    p.keys = KeySettings(audit_dim=True)
    files = bundle_files(p)
    for name in ("contracts/sources/shop.odcs.yaml", "contracts/sources/crm.odcs.yaml",
                 "contracts/warehouse.odcs.yaml"):
        _valid(yaml.safe_load(files[name]))
    doc = yaml.safe_load(files["contracts/warehouse.odcs.yaml"])
    fact = next(t for t in doc["schema"] if t["name"] == "fact_order")
    cols = {c["name"]: c for c in fact["properties"]}
    assert cols["customer_key"]["relationships"] == [{"to": "dim_customer.customer_key"}]
    assert "audit_key" not in cols
    assert any(q["type"] == "sql" for q in cols["amount"]["quality"])
    source = yaml.safe_load(files["contracts/sources/shop.odcs.yaml"])
    assert source["team"] == {"name": "Shop team"}
    assert source["slaProperties"][0]["element"] == "Orders.UpdatedAt"


def test_off_means_off():
    p = project("tsql", "pipeline")
    p.contracts.on = False
    files = bundle_files(p)
    assert not any("contract" in k for k in files)
    assert "contract" not in files["sql/05_load_procedures.sql"]
    assert json.loads(files["deploy/plan.json"])["contract"] is None
    copy = json.dumps(json.loads(files["pipeline/adf/pipeline/pl_load_warehouse.json"]))
    assert "SELECT [" not in copy


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_a_pipeline_names_the_promised_columns(target):
    files = bundle_files(project(target, "pipeline"))
    body = next(v for k, v in files.items() if k.endswith(
        ("pl_load_warehouse.json", "pipeline-content.json")))
    for a in json.loads(body)["properties"]["activities"]:
        if a["type"] == "Copy":
            assert "SELECT *" not in json.dumps(a["typeProperties"]["source"])
            assert "SELECT [" in json.dumps(a["typeProperties"]["source"])


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_load_all_checks_the_contracts_first(target):
    sql = bundle_files(project(target))["sql/05_load_procedures.sql"]
    body = sql[sql.index("[load_all]"):]
    assert body.index("check_contract_shop") < body.index("[load_dim_customer]")
    assert "THROW 50004" in body
    warn = project(target, on_break="warn")
    warn.contracts.sources["crm"] = SourcePromise(on_break="warn")
    assert "50004" not in bundle_files(warn)["sql/05_load_procedures.sql"]


def test_two_sources_with_names_that_look_alike_get_two_files():
    d = build_design(project())
    for s, name in zip(d.silver, ("My CRM", "my-crm")):
        s.source = name
    assert sorted(contracts.source_slugs(d).values()) == ["my_crm", "my_crm_2"]


def test_a_removed_personal_column_is_in_no_contract():
    p = project("tsql")
    p.security = SecuritySettings(columns=[ColumnPrivacy(
        table="crm.dbo.customers", column="FullName", action="remove", kind="name")])
    files = bundle_files(p)
    assert not any("FullName" in v or "full_name" in v for k, v in files.items()
                   if k.startswith("contracts/"))


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_a_pipeline_tells_the_team_when_a_promise_only_warns(target):
    def acts(on_break):
        files = bundle_files(project(target, "pipeline", on_break))
        body = next(v for k, v in files.items() if k.endswith(
            ("pl_load_warehouse.json", "pipeline-content.json")))
        return {a["name"]: a for a in json.loads(body)["properties"]["activities"]}
    assert "Any warning" in acts("stop")         # rows that did not arrive warn as well
    got = acts("warn")
    tell = got["Any warning"]["typeProperties"]["ifTrueActivities"][-1]
    body = json.loads(tell["typeProperties"]["body"]["value"])
    assert "activity('Read warnings').output.firstRow.message" in body["text"]
    assert got["Record the failure"]["dependsOn"][0]["activity"] != "Any warning"


def test_a_value_the_column_cannot_hold_is_left_out_and_said():
    p = project("tsql")
    p.contracts.promises = {"shop.dbo.orders": TablePromise(allowed={
        "CustomerID": ["a", "7"], "OrderDate": ["soon"], "Status": ["ok"]})}
    d = build_design(p)
    table = next(t for s in contracts.describe(d, p)["sources"] for t in s["tables"]
                 if t["name"] == "dbo.Orders")
    said = [x["text"] for x in table["promises"]]
    assert "CustomerID is one of: 7" in said and not any("OrderDate" in x for x in said)
    assert table["notes"] == ["CustomerID holds integer values, so this is left out: a",
                              "OrderDate holds date values, so this is left out: soon"]
    assert "'soon'" not in bundle_files(p)["sql/04a_source_contracts.sql"]
