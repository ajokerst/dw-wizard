"""v0.11 parts that were built apart, used together."""
import json

import pytest
import test_rest_source as R
import v09_scenarios as V

from dwwizard.output import bundle_files
from dwwizard.project import ColumnPrivacy, SecuritySettings, SourceInfo


def _drop(p, table, column):
    p.security = SecuritySettings(columns=[ColumnPrivacy(table=table, column=column,
                                                         action="remove", kind="name")])
    return p


@pytest.mark.parametrize("kind", ["oracle", "mysql", "mariadb", "snowflake", "postgres",
                                  "sqlserver"])
@pytest.mark.parametrize("target", ["tsql", "fabric"])
@pytest.mark.parametrize("mode", ["full", "changes"])
def test_a_removed_column_is_never_read_from_any_database(kind, target, mode):
    p = V.project(target)
    p.sources = {n: SourceInfo(kind="db", connection={"kind": kind}) for n in ("shop", "crm")}
    p.extracts = {"crm": mode, "shop": mode}
    p.metrics, p.checks = [], []
    _drop(p, "shop.dbo.orders", "Status")
    files = bundle_files(p)
    body = json.loads(next(v for k, v in files.items() if k.endswith(
        ("pl_load_warehouse.json", "pipeline-content.json"))))["properties"]["activities"]
    copy = next(a for a in body if a["type"] == "Copy" and "orders" in json.dumps(a).lower())
    source = json.dumps(copy["typeProperties"]["source"])
    assert "Status" not in json.dumps(copy) and "SELECT *" not in source
    assert "Amount" in source
    if kind == "snowflake":             # staging must survive next to the column list
        assert copy["typeProperties"]["enableStaging"] is True
    assert "Status" not in files["sql/01_bronze_tables.sql"]


@pytest.fixture
def web():
    api = R.Api()
    with R.serving(api) as base:
        yield api, base


@pytest.mark.parametrize("target", ["duckdb", "tsql", "fabric"])
def test_a_removed_api_field_is_never_written(web, tmp_path, target):
    _, base = web
    found = R.probe(R.Probe(url=base + "/orders?page=1"))
    p = _drop(R.project(found, target, "sql" if target == "duckdb" else "pipeline"),
              "api.api.orders", "customer_name")
    files = R.bundle(p)
    assert not any("customer_name" in t for k, t in files.items()
                   if k.startswith(("sql/", "pipeline/")))
    if target != "duckdb":
        return
    R.write(tmp_path, files)
    (tmp_path / "settings" / "dev.toml").write_text(R.SETTINGS)
    for words in (("deploy", "--yes"), ("load",)):
        code, said = R.run(tmp_path, "warehouse.py", *words, "--env", "dev")
        assert code == 0, said
    assert R.ask(tmp_path, "SELECT COUNT(*) FROM bronze.api__api__orders") == [(7,)]
    names = R.ask(tmp_path, "SELECT column_name FROM information_schema.columns "
                            "WHERE column_name = 'customer_name'")
    assert names == []


def test_metrics_and_questions_give_the_numbers_the_live_check_expects(tmp_path):
    """The same queries and answers as run_v10 in live_sqlserver_check.py, on DuckDB."""
    import test_warehouse_tool as T
    p = V.project("duckdb")
    p.metrics, p.questions = V.METRICS, V.QUESTIONS
    T.write(tmp_path, p)
    (tmp_path / "settings" / "dev.toml").write_text(T.SETTINGS)
    assert T.tool(tmp_path, "deploy", "--env", "dev", "--yes")[0] == 0
    T.fill(tmp_path, [(1, 1, "2025-06-01", 11, "ok", "2026-01-01")] + T.ORDERS[1:])
    assert T.tool(tmp_path, "load", "--env", "dev")[0] == 0
    with T.opened(tmp_path) as con:
        def every(name):
            return [con.execute(s).fetchall() for s in con.extract_statements(
                (tmp_path / "metrics" / name).read_text())]
        assert [float(x[0][0]) for x in every("metrics.sql")] == [61, 3, 61 / 3, 2]
        assert [(r[0], float(r[1]), float(r[2])) for r in every("questions.sql")[0]] == [
            ("Ann", 41, 20.5), ("Bob", 20, 20)]
