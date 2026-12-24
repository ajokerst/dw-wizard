"""Bugs found by an audit of 0.13.0. Each test failed before its fix."""
import datetime as dt
import json

import pytest
import test_table_loader as T
import test_warehouse_tool as W
import v09_scenarios as V
from test_table_loader import change, load, module, shop, start  # noqa: F401 (fixtures)

from dwwizard import contracts, table_loader
from dwwizard.conform import _widest
from dwwizard.design import CType
from dwwizard.output import bundle_files

LATE = "INSERT INTO dbo.\"Orders\" VALUES (9, 1, '2025-01-01', 90, 'ok', '2025-01-01')"


def test_a_deleted_row_does_not_hide_a_late_one(shop):
    load(shop)
    change(shop, f'DELETE FROM dbo."Orders" WHERE "OrderID" = 1; {LATE}')
    said = load(shop)
    assert "1 rows of the source were never copied" in said, said
    assert W.ask(shop, "SELECT amount FROM gold.fact_order WHERE order_id = 9") == [(90,)]
    said = load(shop)       # and it is not copied again and again
    assert "never copied" not in said and "did not arrive" not in said


def test_above_the_limit_the_rows_are_only_counted(shop):
    path = shop / table_loader.PATH
    path.write_text(path.read_text().replace("KEYS_AT_MOST = 1_000_000", "KEYS_AT_MOST = 2"))
    load(shop)
    change(shop, LATE)
    assert "1 rows of the source were never copied" in load(shop)


def test_a_key_that_does_not_fit_is_told_but_not_copied_for_ever(module):
    import duckdb
    source, here = duckdb.connect(), duckdb.connect()
    source.execute("CREATE SCHEMA s; CREATE TABLE s.t (k VARCHAR); "
                   "INSERT INTO s.t VALUES ('1'), ('2'), ('x'), (NULL), ('2')")
    here.execute("CREATE SCHEMA bronze; CREATE TABLE bronze.t (k INT); "
                 "INSERT INTO bronze.t VALUES (1), (7), (NULL)")
    db = object.__new__(module.Bronze)
    db.con, db.sql_server = here, False
    db.db = type("Db", (), {"rows": lambda _, sql, *v: here.execute(sql, list(v)).fetchall()})()
    t = {"engine": "duckdb", "schema": "s", "table": "t", "bronze": "t", "keys": ["k"],
         "full": False, "columns": [("k", "int")]}
    # 2 is late, x can never arrive, 7 was deleted in the source
    assert module.missing(db, source, t, module.source_count(source, t)) == (2, 1, 3)


def test_a_source_that_suddenly_sends_nothing_takes_nothing(shop):
    change(shop, "INSERT INTO dbo.\"Orders\" VALUES (4, 1, '2026-03-01', 40, 'ok', NULL)")
    load(shop)
    change(shop, 'DELETE FROM dbo."Orders"')
    said = load(shop)
    assert "the source has no rows at all. Bronze was left as it was" in said, said
    assert W.ask(shop, 'SELECT COUNT(*) FROM bronze.shop__dbo__orders WHERE "UpdatedAt" IS NULL'
                 ) == [(1,)]
    assert W.ask(shop, "SELECT COUNT(*) FROM gold.fact_order") == [(4,)]


def test_the_same_file_twice_in_a_folder_counts_once(tmp_path):
    text = "Sale ID,Amount\n1,5\n2,6\n"
    start(tmp_path, T.file_project(text, "changes"), "\n[source.till]\n")
    box = tmp_path / "data" / "till"
    box.mkdir(parents=True)
    (box / "sales_2026-03-01.csv").write_text(text)
    (box / "sales_2026-03-01 (1).csv").write_text(text)
    load(tmp_path)
    table = W.ask(tmp_path, "SELECT table_name FROM information_schema.tables WHERE "
                            "table_schema = 'bronze'")[0][0]
    assert W.ask(tmp_path, f"SELECT COUNT(*) FROM bronze.{table}") == [(2,)]


# ---------------------------------------------------------------- the overlap on a date column
@pytest.mark.parametrize("minutes,days", [(0, 1), (10, 1), (1440, 1), (1441, 2), (4320, 3)])
def test_the_overlap_is_rounded_up_to_whole_days(module, minutes, days):
    newest = dt.date(2026, 3, 10)

    class Db:
        class db:
            rows = staticmethod(lambda sql: [(newest,)])
        name = col = column = staticmethod(lambda x: x)

        @staticmethod
        def run(sql):
            return type("Cur", (), {"fetchone": lambda _: (newest,)})()
    t = {"newest": "d", "bronze": "t", "overlap": minutes}
    assert module.since_value(Db, t) == newest - dt.timedelta(days=days)
    from dwwizard.bundle import load_rest
    want = newest - dt.timedelta(days=days if minutes else 0)
    assert load_rest.since_value(Db, {"column": "d", "table": "t"}, minutes) == want.isoformat()


def test_the_pipeline_lookup_uses_whole_days_on_a_date():
    p = V.project("tsql")
    for t in p.schema_.tables:
        for c in t.columns:
            if c.name == "UpdatedAt":
                c.data_type, c.source_type = "date", None
    text = json.dumps([v for k, v in bundle_files(p).items() if k.startswith("pipeline/adf")])
    assert "DATEADD(MINUTE, -1440," in text and "DATEADD(MINUTE, -10," not in text


# ---------------------------------------------------------------- contracts, types
def test_text_that_loses_its_alphabet_breaks_the_contract():
    def both(old, new):
        breaking, safe = contracts.changes([["column", "gold.d.n", old]], [["column", "gold.d.n", new]])
        return len(breaking), len(safe)
    assert both("NVARCHAR(50)", "VARCHAR(50)") == (1, 0)
    assert both("NVARCHAR(50)", "VARCHAR(MAX)") == (1, 0)
    assert both("VARCHAR(50)", "NVARCHAR(50)") == (0, 1)
    assert both("NVARCHAR(50)", "NVARCHAR(60)") == (0, 1)


@pytest.mark.parametrize("a,b,want", [
    (CType("varchar"), CType("int"), CType("varchar")),
    (CType("varchar", length=100), CType("int"), CType("varchar", length=100)),
    (CType("decimal", precision=38, scale=0), CType("decimal", precision=38, scale=10),
     CType("decimal", precision=38, scale=0)),
    (CType("decimal", precision=30, scale=2), CType("decimal", precision=20, scale=15),
     CType("decimal", precision=38, scale=10)),
    (CType("decimal", precision=10, scale=2), CType("int"),
     CType("decimal", precision=12, scale=2))])
def test_the_widest_type_holds_both(a, b, want):
    assert _widest(a, b) == _widest(b, a) == want


def test_a_number_that_became_text_is_told(shop):
    load(shop)
    with W.opened(shop) as con:
        con.execute("ALTER TABLE gold.fact_order ALTER COLUMN status TYPE INT USING NULL")
    code, said = W.tool(shop, "deploy", "--env", "dev", "--yes")
    assert code == 1 and "gold.fact_order.status is int and the design has text" in said, said
    assert "Nothing to change" not in said


# ---------------------------------------------------------------- restart
def last_steps(folder):
    return [r[0] for r in W.ask(folder, "SELECT step FROM ops.run_log WHERE step LIKE 'gold.%' "
            "AND run_id = (SELECT run_id FROM ops.run_log WHERE step_no = 0 ORDER BY started_at "
            "DESC LIMIT 1) ORDER BY step_no")]


def fail_the_fact(folder):
    change(folder, "INSERT INTO dbo.\"Orders\" VALUES (4, 2, '2026-03-02', 5, 'ok', '2026-03-02')")
    with W.opened(folder) as con:
        con.execute("ALTER TABLE gold.fact_order RENAME COLUMN amount TO amount_x")
    load(folder, ok=False)
    with W.opened(folder) as con:
        con.execute("ALTER TABLE gold.fact_order RENAME COLUMN amount_x TO amount")


def test_restart_finds_the_failed_table_by_name(shop):
    load(shop)
    fail_the_fact(shop)
    path = shop / "deploy" / "plan.json"
    plan = json.loads(path.read_text())
    assert [s["name"] for s in plan["steps"]][:2] == ["gold.dim_customer", "gold.fact_order"]
    del plan["steps"][0]                    # deployed again with one table fewer
    path.write_text(json.dumps(plan))
    code, said = W.tool(shop, "load", "--env", "dev", "--restart")
    assert code == 0, said
    assert last_steps(shop) == ["gold.fact_order"]
    assert W.ask(shop, "SELECT COUNT(*) FROM gold.fact_order WHERE order_id = 4") == [(1,)]


def test_restart_does_not_skip_a_table_that_is_new(shop):
    load(shop)
    fail_the_fact(shop)
    path = shop / "deploy" / "plan.json"
    plan = json.loads(path.read_text())
    plan["steps"].insert(0, {**plan["steps"][0], "name": "gold.dim_new"})
    path.write_text(json.dumps(plan))
    code, said = W.tool(shop, "load", "--env", "dev", "--restart")
    assert code == 0 and "Carrying on at step 1" in said, said


def test_restart_twice_carries_on_where_it_was(shop):
    load(shop)
    fail_the_fact(shop)
    for ok in (False, True):
        with W.opened(shop) as con:
            con.execute("ALTER TABLE gold.fact_order RENAME COLUMN "
                        + ("amount_x TO amount" if ok else "amount TO amount_x"))
        code, said = W.tool(shop, "load", "--env", "dev", "--restart")
        assert (code == 0) is ok, said
        assert last_steps(shop) == ["gold.fact_order"]


def test_restart_after_a_failed_date_reload(shop):
    load(shop)
    path = shop / "deploy" / "plan.json"
    good = path.read_text()
    plan = json.loads(good)
    next(s for s in plan["steps"] if s["reload"])["sql"].insert(0, "SELECT error('line lost')")
    path.write_text(json.dumps(plan))
    code, said = W.tool(shop, "reload", "--env", "dev", "--from", "2025-01-01", "--to", "2026-03-31")
    assert code == 1 and "run the reload again from 2025-01-01 to 2026-03-31" in said, said
    path.write_text(good)
    code, said = W.tool(shop, "load", "--env", "dev", "--restart")
    assert code == 1 and "The last run was a date reload" in said, said
    assert W.tool(shop, "reload", "--env", "dev", "--from", "2025-01-01")[0] == 0
    assert W.tool(shop, "load", "--env", "dev", "--restart")[0] == 0


def test_the_sql_server_restart_goes_by_name_too():
    every = "\n".join(v for k, v in bundle_files(V.project("tsql")).items() if k.endswith(".sql"))
    assert "p.step = @failed OR NOT EXISTS" in every
    assert "AS step_no, 'gold.fact_order' AS step" in every
    assert "IF @failed LIKE '% date reload' AND @from IS NULL" in every
    assert "MIN(step_no) FROM ops.run_log" not in every


def test_the_spark_restart_follows_the_same_rules():
    import test_spark_notebook as S
    spark, p = S.FakeSpark(), S.project()
    S.land(spark, p)
    env = S.run(spark, p, run_id="good")
    steps = [s for s in env["STEPS"] if "reload" not in s]
    log = ("INSERT INTO ops.run_log (run_id, step_no, step, status, started_at) VALUES "
           "('bad', {}, '{}', '{}', now()::TIMESTAMP)")
    spark.con.execute(log.format(0, "run", "failed"))
    for no, name in enumerate(steps, 1):        # one table is not in that run: it is new
        if name != steps[1] and no <= 5:
            spark.con.execute(log.format(no, name, "failed" if no == 5 else "ok"))
    S.run(spark, p, run_id="again", restart=True)
    assert [r[0] for r in S.log(spark, "again") if r[0].startswith("gold.")] == steps[1:]
    spark.con.execute(log.replace("'bad'", "'late'").format(0, "run", "failed"))
    spark.con.execute(log.replace("'bad'", "'late'").format(
        7, "gold.fact_order date reload", "failed"))
    with pytest.raises(RuntimeError, match="a restart has no dates"):
        S.run(spark, p, run_id="more", restart=True)
