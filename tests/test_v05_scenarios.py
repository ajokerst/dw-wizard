"""v0.5 scenarios run through the generated DuckDB SQL files (not the in-memory loads).

The same scenarios run on SQL Server (tests/live_sqlserver_check.py) and Spark
(tests/live_spark_check.py).
"""
import duckdb
import pytest

from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.sample import load_bronze
from dwwizard.sqlgen import finalize, qt
from v05_scenarios import ALL, norm

FILES = ["sql/00_schemas.sql", "sql/01_bronze_tables.sql", "sql/02_silver_views.sql",
         "sql/03_gold_tables.sql", "sql/04_dim_date.sql"]


def reload(con, d, batch):
    for s in d.silver:
        con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
    load_bronze(con, d, batch, [], [])


@pytest.mark.parametrize("sc", ALL, ids=[s.name for s in ALL])
def test_scenario_on_duckdb_files(sc):
    p = sc.project("duckdb")
    d = build_design(p)
    files = bundle_files(p)
    con = duckdb.connect()
    for f in FILES:
        if f in files:
            con.execute(files[f])
    for batch in (sc.batch1(), sc.batch2()):
        reload(con, d, batch)
        con.execute(files["sql/05_load_gold.sql"])
    for label, query, want in sc.expect:
        got = norm(con.execute(finalize(query, "duckdb", pretty=False)).fetchall())
        assert got == want, f"{sc.name}: {label}: {got}"


@pytest.mark.parametrize("sc", ALL, ids=[s.name for s in ALL])
@pytest.mark.parametrize("target", ["tsql", "spark"])
def test_scenario_queries_transpile(sc, target):
    for _, query, _ in sc.expect:
        assert finalize(query, target, pretty=False)


def test_dbt_keeps_as_of_load_keys():
    """dbt: later runs write only new and changed rows and hold as-of-load keys; junk and
    mini-dimensions never drop a combination. tests/live_dbt_check.py runs real dbt."""
    from v05_scenarios import SCD
    p = SCD.project("duckdb")
    p.output.output = "dbt"
    files = bundle_files(p)
    fact = next(v for k, v in files.items() if k.endswith("gold/fact_order.sql"))
    later, first = fact.split("{% else %}")
    assert "{% if is_incremental() %}" in later and "{{ this }}" in later
    assert "{{ this }}" not in first                     # a first build has no table yet
    mini = next(v for k, v in files.items() if k.endswith("gold/dim_customer_profile.sql"))
    assert "materialized='incremental', unique_key='customer_profile_key'" in mini
