"""The Spark load notebook, run cell by cell against a stand-in `spark` backed by DuckDB.

This proves the notebook's Python (run log, restart, date reload, upgrade, alerts) and the
logic of its SQL. It is not Spark or Delta: the SQL is translated back to DuckDB first."""
from __future__ import annotations

import json
import re
import urllib.request

import duckdb
import pytest
import sqlglot

from dwwizard import output
from dwwizard.design import build_design, render_type
from dwwizard.output import bundle_files
from dwwizard.project import ContractSettings, FactSettings, SourcePromise, TablePromise
from dwwizard.sample import run_test
from test_phase3 import demo_samples, make_project

NOTEBOOK = "pipeline/notebooks/nb_load_gold.ipynb"


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def collect(self):
        return self.rows


class FakeSpark:
    def __init__(self):
        self.con = duckdb.connect()
        self.con.execute("CREATE MACRO xxhash64(x) AS CAST(hash(x) >> 1 AS BIGINT)")
        self.properties: dict[str, str] = {}
        self.broken = None          # a statement containing this fails
        self.conf = self

    def get(self, key, default=None):
        return self.properties.get(key, default)

    def sql(self, query, args=None):
        if self.broken and self.broken in query:
            raise ValueError("Table 'x' said \"no\"")
        add = re.match(r"ALTER TABLE (\S+) ADD COLUMNS \((.*)\)$", query, re.S)
        if add:
            for column in add[2].split(", `"):
                name, kind = column.strip("`").split("` ")
                kind = sqlglot.exp.DataType.build(kind, dialect="spark").sql("duckdb")
                self.con.execute(f"ALTER TABLE {add[1].replace('`', '')} ADD COLUMN "
                                 f'"{name}" {kind}')
            return Rows([])
        text = query.replace("USING DELTA", "")
        text = sqlglot.parse_one(text, read="spark").sql("duckdb")
        for name in args or {}:
            text = re.sub(rf"(?<![\w:]):{name}\b", f"${name}", text)
        cursor = self.con.execute(text, args) if args else self.con.execute(text)
        names = [c[0] for c in cursor.description or []]
        return Rows([dict(zip(names, row)) for row in cursor.fetchall()])

    def table(self, name):
        cursor = self.con.execute(f"SELECT * FROM {name.replace('`', '')} LIMIT 0")
        return type("Frame", (), {"columns": [c[0] for c in cursor.description]})

    def rows(self, query):
        return self.con.execute(query).fetchall()


def project(**out):
    p = make_project("spark")
    p.output.output = "pipeline"
    p.output.failure_alert = True
    for k, v in out.items():
        setattr(p.output, k, v)
    return p


def code_cells(p):
    nb = json.loads(bundle_files(p)[NOTEBOOK])
    return [c for c in nb["cells"] if c["cell_type"] == "code"]


def run(spark, p, **parameters):
    """Run all, the way Fabric does: parameters are set right after the parameters cell."""
    env = {"spark": spark}
    for cell in code_cells(p):
        exec("".join(cell["source"]), env)
        if "parameters" in cell["metadata"].get("tags", []):
            env.update(parameters)
    return env


def land(spark, p):
    """sql/00 and 01 by the notebook's own upgrade cell, then the demo rows into bronze."""
    env = {"spark": spark}
    for cell in code_cells(p):
        src = "".join(cell["source"])
        exec(src, env)
        if "def upgrade" in src:
            break
    d = build_design(p)
    samples = demo_samples()
    for s in d.silver:
        sample = samples.get(s.key)
        if not sample:
            continue
        names = {c.lower(): i for i, c in enumerate(sample.columns)}
        typed = [(n, render_type(t, "duckdb")) for n, t, _ in s.bronze_columns
                 if n.lower() in names]
        sql = (f"INSERT INTO bronze.{s.bronze_name} (" + ", ".join(f'"{n}"' for n, _ in typed)
               + ") VALUES (" + ", ".join(f"TRY_CAST(? AS {t})" for _, t in typed) + ")")
        for row in sample.rows:     # text that does not fit its type lands as NULL
            values = [row[names[n.lower()]] for n, _ in typed]
            spark.con.execute(sql, [None if v == "" else v for v in values])
    spark.con.execute("DELETE FROM ops.run_log")
    return d


@pytest.fixture
def loaded():
    spark, p = FakeSpark(), project()
    d = land(spark, p)
    return spark, p, d


@pytest.fixture
def posted(monkeypatch):
    sent = []
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda request, timeout: sent.append(
                            (request.full_url, json.loads(request.data))))
    monkeypatch.setenv("DW_ALERT_URL", "https://example.test/hook")
    return sent


def log(spark, run_id):
    return spark.rows("SELECT step, status, rows_before, rows_after, message FROM ops.run_log "
                      f"WHERE run_id = '{run_id}' ORDER BY step_no")


def test_a_good_run_loads_gold_and_logs_every_step(loaded, posted):
    spark, p, d = loaded
    run(spark, p, run_id="one")
    want = {t.name: t.rows for t in run_test(p, d, demo_samples()).tables if t.layer == "gold"}
    for name, rows in want.items():
        assert spark.rows(f"SELECT COUNT(*) FROM {name}") == [(rows,)], name
    got = {r[0]: r for r in log(spark, "one")}
    assert {r[1] for r in got.values()} == {"ok"}
    assert got["run"] and got["gold.fact_order"][3] == want["gold.fact_order"]
    assert got["gold.fact_order"][2] == 0
    assert got["bronze.tms__dbo__orders"][3] > 0
    assert not posted
    run(spark, p, run_id="two")     # again: nothing doubles
    for name, rows in want.items():
        assert spark.rows(f"SELECT COUNT(*) FROM {name}") == [(rows,)], name


def test_a_failed_step_is_logged_alerted_and_raised_and_restart_skips_the_rest(loaded, posted):
    spark, p, _ = loaded
    spark.broken = "INSERT INTO `gold`.`fact_order`"
    with pytest.raises(RuntimeError, match="Step gold.fact_order: Table"):
        run(spark, p, run_id="bad")
    got = {r[0]: r for r in log(spark, "bad")}
    assert got["gold.fact_order"][1] == got["run"][1] == "failed"
    assert "Step gold.fact_order" in got["run"][4]
    assert got["gold.dim_customer"][1] == "ok"
    (url, card), = posted
    assert url == "https://example.test/hook" and "Step gold.fact_order" in card["text"]
    assert "bad" in card["text"]

    spark.broken = None
    env = run(spark, p, run_id="again", restart="True")
    names = [r[0] for r in log(spark, "again") if not r[0].startswith("bronze.")]
    after = env["STEPS"][env["STEPS"].index("gold.fact_order"):]
    assert names == ["run"] + [s for s in after if "reload" not in s]     # no dates given
    assert {r[1] for r in log(spark, "again")} == {"ok"}
    env = run(spark, p, run_id="third", restart=True)       # nothing failed: a whole run
    assert [r[0] for r in log(spark, "third") if r[0].startswith("gold.")] == \
        [s for s in env["STEPS"] if "reload" not in s]


def test_pipeline_runs_leave_the_alert_to_the_pipeline(loaded, posted):
    spark, p, _ = loaded
    spark.broken = "INSERT INTO `gold`.`fact_order`"
    with pytest.raises(RuntimeError):
        run(spark, p, in_pipeline=True)
    assert not posted


def test_no_alert_address_or_a_bad_one_never_hides_the_failure(loaded, monkeypatch, capsys):
    spark, p, _ = loaded
    spark.broken = "INSERT INTO `gold`.`fact_order`"
    monkeypatch.delenv("DW_ALERT_URL", raising=False)
    with pytest.raises(RuntimeError, match="gold.fact_order"):
        run(spark, p)
    assert "No alert address" in capsys.readouterr().out
    spark.properties["spark.dw.alert_url"] = "not-an-address-SECRET"
    with pytest.raises(RuntimeError, match="gold.fact_order"):
        run(spark, p)
    assert "SECRET" not in capsys.readouterr().out


def test_date_reload_repairs_old_rows(loaded):
    spark, p, d = loaded
    p.facts = {"tms.dbo.orders": FactSettings(append_only=True)}
    run(spark, p)
    fact = next(g for g in d.gold if g.name == "fact_order")
    measure = next(c.name for c in fact.columns if c.role == "measure")
    key = next(c.name for c in fact.columns if c.name.endswith("date_key"))
    dated = f'SELECT SUM("{measure}") FROM gold.fact_order WHERE "{key}" <> -1'
    good = spark.rows(dated)
    spark.con.execute(f'UPDATE gold.fact_order SET "{measure}" = 0')
    run(spark, p)       # append only: a normal load leaves loaded rows alone
    assert spark.rows(dated) != good
    run(spark, p, run_id="r", reload_from="2000-01-01")
    assert spark.rows(dated) == good
    assert ("gold.fact_order date reload", "ok") in [r[:2] for r in log(spark, "r")]
    with pytest.raises(RuntimeError, match="Step start"):
        run(spark, p, reload_from="2000-01-01'; DROP TABLE x")


def test_a_new_column_reaches_live_tables_and_nothing_is_dropped(loaded):
    spark, p, _ = loaded
    run(spark, p)
    current = "SELECT COUNT(*) FROM gold.dim_customer WHERE is_current"
    rows = spark.rows(current)
    # An older warehouse: one column the design has now is not there yet, one extra is.
    spark.con.execute("ALTER TABLE gold.dim_customer DROP COLUMN city")
    spark.con.execute("ALTER TABLE gold.dim_customer ADD COLUMN mine VARCHAR")
    run(spark, p)
    columns = spark.table("`gold`.`dim_customer`").columns
    assert "city" in columns and "mine" in columns
    assert spark.rows(current) == rows       # Type 2 keeps the old versions beside them
    assert spark.rows("SELECT COUNT(city) > 1 FROM gold.dim_customer") == [(True,)]
    run(spark, p)       # safe to run again


def test_contract_cells_run_before_gold_and_can_stop_the_load(monkeypatch, posted):
    cell = ('def check():\n    raise ValueError("orders has no rows")\n'
            'guard("source contracts", check)\n')
    spark, p = FakeSpark(), project()
    land(spark, p)
    monkeypatch.setattr(output, "before_gold", lambda d, p: [output._cell(cell)])
    with pytest.raises(RuntimeError, match="Step source contracts: orders has no rows"):
        run(spark, p, run_id="c")
    assert not [r for r in log(spark, "c") if r[0].startswith("gold.")]
    assert len(posted) == 1


def test_parameters_cell_widgets_and_no_address_in_the_file(loaded):
    spark, p, _ = loaded
    cells = code_cells(p)
    assert cells[0]["metadata"] == {"tags": ["parameters"]}
    assert all(name in cells[0]["source"][0] for name in
               ("run_id", "restart", "reload_from", "reload_to"))
    assert "https://" not in "".join(c["source"][0] for c in cells)

    class Widgets:      # Databricks
        def get(self, name):
            if name == "run_id":
                return "from-job"
            raise ValueError(name)

    env = {"spark": spark, "dbutils": type("D", (), {"widgets": Widgets()})}
    for cell in cells:
        exec("".join(cell["source"]), env)
    assert log(spark, "from-job")[0][1] == "ok"


def test_backslashes_in_the_sql_survive_python(loaded):
    """The hash key escapes backslashes; a plain Python string would have eaten them."""
    _, p, d = loaded
    text = "".join(c["source"][0] for c in code_cells(p))
    assert 'r"""' in text
    for literal in re.findall(r'r"""\n(.*?)\n"""', text, re.S):
        sqlglot.parse_one(literal.replace("USING DELTA", ""), read="spark")


def test_pipeline_passes_the_run_and_alerts_with_the_notebook_message():
    p = project()
    files = bundle_files(p)
    body = json.loads(files["pipeline/fabric/pl_load_warehouse.DataPipeline/"
                            "pipeline-content.json"])["properties"]
    acts = {a["name"]: a for a in body["activities"]}
    given = acts["Load gold"]["typeProperties"]["parameters"]
    assert given["run_id"]["value"]["value"] == "@pipeline().RunId"
    assert given["in_pipeline"]["value"] is True and set(body["parameters"]) == {
        "reload_from", "reload_to"}
    assert acts["Load gold"]["policy"]["retry"] == 0
    tell = acts["Tell the team"]
    assert tell["dependsOn"][0]["dependencyConditions"] == ["Failed", "Skipped"]
    card = json.loads(tell["typeProperties"]["body"]["value"])
    assert "activity('Load gold')?.output?.result?.error?.evalue" in card["text"]
    assert "notebook run by hand" in files["alerts/README.md"].lower()
    fabric = project()
    fabric.target = "fabric"
    fabric.keys.strategy = "identity"
    assert "evalue" not in bundle_files(fabric)[
        "pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json"]


@pytest.mark.parametrize("on_break", ["stop", "warn"])
def test_source_contracts_in_the_notebook(posted, on_break):
    p = project()
    p.contracts = ContractSettings(on=True, sources={"tms": SourcePromise(
        on_break=on_break, owner="TMS team")},
        # One demo order has no date on purpose, so only its key is promised here.
        promises={"tms.dbo.orders": TablePromise(never_empty=["OrderID"])})
    spark = FakeSpark()
    d = land(spark, p)
    run(spark, p, run_id="first")
    assert not spark.rows("SELECT * FROM ops.contract_log")
    spark.con.execute("UPDATE bronze.tms__dbo__customers SET \"CustomerID\" = NULL WHERE "
                      "\"CustomerID\" = (SELECT MIN(\"CustomerID\") FROM bronze.tms__dbo__customers)")
    before = {g.name: spark.rows(f"SELECT COUNT(*) FROM gold.{g.name}") for g in d.gold}
    posted.clear()
    if on_break == "stop":
        with pytest.raises(RuntimeError, match="CustomerID is never empty .1 broken.*TMS team"):
            run(spark, p, run_id="two", in_pipeline=True)
        assert not posted                       # the pipeline tells them
        assert {g.name: spark.rows(f"SELECT COUNT(*) FROM gold.{g.name}") for g in d.gold} == before
    else:
        run(spark, p, run_id="two", in_pipeline=True)
        assert "load went on" in posted[0][1]["subject"]        # the pipeline would stay silent
    got = {r[0]: r[1] for r in log(spark, "two")}
    assert got["contract tms"] == ("failed" if on_break == "stop" else "warning")
    assert ("dbo.Customers", "CustomerID is never empty", 1) in spark.rows(
        "SELECT table_name, promise, broken FROM ops.contract_log WHERE run_id = 'two'")
