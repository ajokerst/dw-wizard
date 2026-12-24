"""Daily loads: database copies of only newer rows, checks that fail the run, bronze clean-up.

The generated SQL Server and Fabric text is translated to DuckDB and run, standing in for the
source database and the warehouse.
"""
import datetime as dt
import json
import random
import re
import subprocess
import sys

import duckdb
import pytest
import sqlglot

import industry as I
from dwwizard import dq
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.project import Check, Rule, SourceInfo
from dwwizard.sample import load_bronze
from dwwizard.sqlgen import bronze_cleanup, finalize, qt, schema_ddl, silver_views

ORDERS = {"orders": ["OrderID|int|k", "Note|varchar(20)|n", "UpdatedAt|datetime|n"]}
PIPE = "pipeline/adf/pipeline/pl_load_warehouse.json"
FABRIC = "pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json"


def project(tables=ORDERS, engine="sqlserver", target="tsql", mode="changes", **kw):
    p = I.project(tables, target=target, **kw)
    p.sources = {"s": SourceInfo(kind="db", connection={"kind": engine})}
    p.extracts = {"s": mode} if mode else {}
    p.output.output = "pipeline"
    return p


def activities(p):
    files = bundle_files(p)
    path = PIPE if PIPE in files else FABRIC
    return {a["name"]: a for a in json.loads(files[path])["properties"]["activities"]}


def parts(p):
    acts = activities(p)
    copy = next(a for a in acts.values() if a["type"] == "Copy")
    look = next((a for a in acts.values() if a["name"].startswith("Newest")), None)
    return acts, look, copy


def filter_of(copy):
    src = copy["typeProperties"]["source"]
    got = src.get("sqlReaderQuery") or src.get("query")
    return got["value"] if got else None


def run(con, sql, read="tsql"):
    """SQL Server (or Postgres) text on DuckDB. Style 126 is ISO 8601, DuckDB's own cast."""
    sql = re.sub(r"CONVERT\(VARCHAR\(33\), (.*?), 126\)", r"STRFTIME(\1, '%Y-%m-%dT%H:%M:%S.%f')",
                 sql)
    sql = re.sub(r"CONVERT\(DATETIME2\(6\), ('.*?'), 126\)", r"CAST(\1 AS DATETIME2(6))", sql)
    return con.execute(sqlglot.transpile(sql, read=read, write="duckdb")[0])


def test_copy_reads_the_newest_value_then_filters_the_source():
    acts, look, copy = parts(project())
    name = look["name"]
    assert look["typeProperties"]["source"]["type"] == "AzureSqlSource"
    assert look["typeProperties"]["firstRowOnly"] is True
    assert copy["dependsOn"][0] == {"activity": name, "dependencyConditions": ["Succeeded"]}
    assert [x["activity"] for x in copy["dependsOn"][1:]] == ["Count rows in s"]
    assert f"activity('{name}').output.firstRow.since_value, pipeline().parameters.reload_from)}}" in filter_of(copy)
    assert "[UpdatedAt] >= CONVERT(DATETIME2(6)," in filter_of(copy)
    assert "OR [UpdatedAt] IS NULL" in filter_of(copy)
    assert "TRUNCATE" not in json.dumps(copy)
    assert "deleted" in copy["description"]
    assert name not in [d["activity"] for d in acts["Load gold"]["dependsOn"]]


@pytest.mark.parametrize("engine,key,quote", [("azuresql", "sqlReaderQuery", "["),
                                              ("sqlserver", "sqlReaderQuery", "["),
                                              ("fabric", "sqlReaderQuery", "["),
                                              ("postgres", "query", '"'),
                                              ("duckdb", "query", '"')])
def test_query_property_and_quoting_per_engine(engine, key, quote):
    _, _, copy = parts(project(engine=engine))
    text = copy["typeProperties"]["source"][key]["value"]
    assert f"FROM {quote}dbo" in text


def test_fabric_warehouse_lookup():
    _, look, copy = parts(project(target="fabric"))
    source = look["typeProperties"]["source"]
    assert source["type"] == "DataWarehouseSource" and "datasetSettings" in source
    assert filter_of(copy)


@pytest.mark.parametrize("engine", ["sqlserver", "postgres"])
def test_daily_runs_keep_silver_equal_to_the_source(engine):
    p = project(engine=engine)
    d = build_design(p)
    s = d.silver[0]
    _, look, copy = parts(p)
    query, sink = filter_of(copy), copy["typeProperties"]["sink"]
    con = duckdb.connect()
    for x in schema_ddl("duckdb"):
        con.execute(x)
    con.execute("CREATE SCHEMA dbo")
    con.execute('CREATE TABLE dbo."Orders" ("OrderID" INT, "Note" VARCHAR, "UpdatedAt" TIMESTAMP)')
    load_bronze(con, d, I.samples(ORDERS, {"orders": []}), [], [])
    bronze = qt("bronze", s.bronze_name)
    view, _ = silver_views(d, p)
    con.execute(f"CREATE VIEW silver_orders AS {finalize(view[0].sql, 'duckdb')}")
    base = dt.datetime(2026, 3, 1, 8, 0, 0, 123000)

    def at(day, minutes=0):
        return base + dt.timedelta(days=day, minutes=minutes)

    def put(i, note, when):
        con.execute('DELETE FROM dbo."Orders" WHERE "OrderID" = ?', [i])
        con.execute('INSERT INTO dbo."Orders" VALUES (?, ?, ?)', [i, note, when])

    def load():
        since = run(con, look["typeProperties"]["source"]["sqlReaderQuery"]).fetchone()[0]
        if "preCopyScript" in sink:
            run(con, sink["preCopyScript"])
        sql = query.replace("@{if(empty(pipeline().parameters.reload_from), activity('%s').output.firstRow."
            "since_value, pipeline().parameters.reload_from)}" % look["name"], since)
        rows = run(con, sql, "postgres" if engine == "postgres" else "tsql").fetchall()
        if rows:
            con.executemany(f"INSERT INTO {bronze} VALUES (?, ?, ?)", rows)
        source = con.execute('SELECT * FROM dbo."Orders" ORDER BY 1').fetchall()
        assert con.execute("SELECT * FROM silver_orders ORDER BY 1").fetchall() == source
        return len(rows), con.execute(f"SELECT COUNT(*) FROM {bronze}").fetchone()[0]

    for i in range(1, 101):
        put(i, "new", at(0, -i * 30))
    put(101, "never dated", None)
    assert load() == (101, 101)                     # empty bronze: everything
    put(5, "changed", at(1))
    put(102, "added", at(1, 1))
    read, kept = load()
    assert read < 10 and kept < 110
    put(103, "saved late, inside the overlap", at(1, -5))
    put(101, "undated row changed", None)
    put(7, "changed", at(2))
    read, kept2 = load()
    assert read < 10 and kept2 < kept + 8
    for _ in range(3):                              # nothing changes
        read, kept3 = load()
    assert read <= 3 and kept3 < kept2 + 10         # not a full copy per run
    put(101, "dated at last", at(3))
    load()


def test_date_column_and_time_zones():
    day = {"Orders": ["OrderID|int|k", "UpdatedOn|date|n"]}
    _, look, _ = parts(project(day))
    assert "CAST(MAX([UpdatedOn]) AS DATETIME2(6))" in \
        look["typeProperties"]["source"]["sqlReaderQuery"]
    zoned = {"Orders": ["OrderID|int|k", "UpdatedAt|timestamp with time zone|n"]}
    p = project(zoned, engine="postgres")
    p.output.copy_overlap_minutes = 15
    _, look, _ = parts(p)
    assert "DATEADD(MINUTE, -2895," in look["typeProperties"]["source"]["sqlReaderQuery"]


@pytest.mark.parametrize("cols,engine,why", [
    (["OrderID|int|k", "Note|varchar(20)|n"], "sqlserver", "no last-changed column"),
    (["OrderID|int", "UpdatedAt|datetime|n"], "sqlserver", "no key"),
    (["OrderID|int|k", "InsertedAt|datetime|n"], "sqlserver", "only says when a row was added"),
])
def test_full_copy_when_nothing_to_filter_on(cols, engine, why):
    p = project({"Orders": cols}, engine=engine)
    p.suggestions.tables[0].natural_key = [] if why == "no key" else ["OrderID"]
    p.suggestions.tables[0].grain = []
    _, look, copy = parts(p)
    assert look is None and filter_of(copy) is None
    assert "TRUNCATE TABLE [bronze]" in copy["typeProperties"]["sink"]["preCopyScript"]
    assert why in copy["description"]
    assert why in bundle_files(p)["README.md"]


def test_spark_overwrites_and_says_so():
    p = project(target="spark")
    _, look, copy = parts(p)
    assert look is None
    assert copy["typeProperties"]["sink"]["tableActionOption"] == "Overwrite"
    assert "Lakehouse" in copy["description"]


@pytest.mark.parametrize("mode,truncates", [(None, True), ("full", True)])
def test_full_and_unset_sources_are_as_before(mode, truncates):
    _, look, copy = parts(project(mode=mode))
    assert look is None and filter_of(copy) is None
    assert ("TRUNCATE" in json.dumps(copy)) is truncates


def test_long_table_names_keep_activity_names_apart():
    stem = "AVeryLongTableNameThatGoesOnAndOnForTheWarehouse"
    tables = {stem + x: ORDERS["orders"] for x in ("North", "South")}
    names = list(activities(project(tables)))
    assert len(names) == len(set(names)) and all(len(n) <= 55 for n in names)
    assert sum(n.startswith("Newest in") for n in names) == 2


# ---------------------------------------------------------------- failed checks fail the run
CHECKS = [Check(id="note_filled", table="silver.orders", kind="not_null", columns=["note"]),
          Check(id="id_unique", table="silver.orders", kind="unique", columns=["order_id"]),
          Check(id="note_known", table="silver.orders", kind="accepted_values", columns=["note"],
                values=["a;b"], severity="warn")]


def checked(target="tsql", **kw):
    p = project(target=target, checks=[c.model_copy() for c in CHECKS], **kw)
    p.keys.readable_dims = False          # or an empty note reads "Unknown"
    d = build_design(p)
    p.checks = [c.model_copy(update={"table": f"silver.{d.silver[0].name}", "columns": [
        d.silver[0].columns[1 if c.columns == ["note"] else 0].name]}) for c in p.checks]
    return p, build_design(p)


@pytest.mark.parametrize("target", ["tsql", "fabric"])
@pytest.mark.parametrize("rows,failed", [([(1, "x")], []), ([(1, None)], ["note_filled"]),
                                         ([(1, None), (1, "x")], ["note_filled", "id_unique"])])
def test_gate_names_the_error_checks_that_failed(target, rows, failed):
    p, d = checked(target)
    gate = dq.render_sql_gate(p.checks, d, target)
    assert "NVARCHAR" not in gate and "STRING_AGG" not in gate and "TABLE @" not in gate
    before, throw = gate.rsplit("\n\n", 1)
    assert before.endswith(";") and throw == "IF @failed <> '' BEGIN THROW 50001, @failed, 1; END;\n"
    assert sqlglot.parse(gate, read="tsql")
    con = duckdb.connect()
    con.execute("CREATE SCHEMA silver")
    cols = [c.name for c in d.silver[0].columns]
    con.execute(f'CREATE TABLE {qt("silver", d.silver[0].name)} ("{cols[0]}" INT, '
                f'"{cols[1]}" VARCHAR, "{cols[2]}" TIMESTAMP)')
    for r in rows:
        con.execute(f"INSERT INTO {qt('silver', d.silver[0].name)} VALUES (?, ?, NULL)", list(r))
    counts = {n: run(con, q).fetchone()[0]
              for n, q in re.findall(r"SET (@c\d+) = \(\n(.*?)\n\);", gate, re.S)}
    ids = dict((n, i) for i, n in re.findall(r"SELECT '(\w+)' AS check_id, '\w+' AS severity, "
                                             r"(@c\d+)", gate))
    assert len(counts) == len(ids) == 3
    raised = re.findall(r"CASE WHEN (@c\d+) > 0 THEN CONCAT", gate)
    assert [ids[n] for n in raised if counts[n] > 0] == failed
    assert "note_known" not in [ids[n] for n in raised]     # warnings never stop a run


def test_pipeline_uses_the_gate_and_the_alert_still_follows_it():
    p, d = checked()
    p.output.failure_alert = True
    files = bundle_files(p)
    acts = activities(p)
    assert "THROW" in acts["Data quality"]["typeProperties"]["scripts"][0]["text"]
    assert acts["Data quality"]["dependsOn"][0]["activity"] == "Load gold"
    assert acts["Record the failure"]["dependsOn"] == [
        {"activity": "Data quality", "dependencyConditions": ["Failed", "Skipped"]}]
    assert "THROW" not in files["dq/dq_checks.sql"]
    assert "THROW" in files["dq/dq_gate.sql"] and "Run in:" in files["dq/dq_gate.sql"]
    p.output.stop_on_failed_checks = False
    assert "THROW" not in activities(p)["Data quality"]["typeProperties"]["scripts"][0]["text"]


@pytest.mark.parametrize("stop", [True, False])
def test_spark_notebook_raises_only_when_asked(stop):
    p, _ = checked("spark")
    p.output.stop_on_failed_checks = stop
    nb = json.loads(bundle_files(p)["pipeline/notebooks/nb_run_checks.ipynb"])

    class Spark:
        def sql(self, _):
            return self

        def collect(self):
            return [{"failures": 1}]

    env = {"spark": Spark()}
    code = "\n".join("".join(c["source"]) for c in nb["cells"] if c["cell_type"] == "code")
    if stop:
        with pytest.raises(Exception, match="data quality"):
            exec(code, env)
    else:
        exec(code, env)


def duckdb_run(tmp_path, p, rows):
    files = bundle_files(p)
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    (tmp_path / "settings/dev.toml").write_text('[warehouse]\npath = "w.duckdb"\n')

    def tool(*args):
        return subprocess.run([sys.executable, "warehouse.py", *args, "--env", "dev"],
                              cwd=tmp_path, capture_output=True, text=True).returncode
    assert tool("deploy", "--yes") == 0
    d = build_design(p)
    db = str(tmp_path / "w.duckdb")
    con = duckdb.connect(db)
    for r in rows:
        con.execute(f"INSERT INTO {qt('bronze', d.silver[0].bronze_name)} VALUES (?, ?, ?)", r)
    con.close()
    code = tool("load")
    con = duckdb.connect(db)
    left = con.execute(f"SELECT COUNT(*) FROM {qt('bronze', d.silver[0].bronze_name)}").fetchone()
    return code, left[0]


@pytest.mark.parametrize("note,stop,code,left", [
    (None, True, 1, 2),     # a failed check: non-zero, and no clean-up
    (None, False, 0, 1),
    ("a;b", True, 0, 1),    # a semicolon inside a value must not split a check
])
def test_duckdb_runner(tmp_path, note, stop, code, left):
    p, _ = checked("duckdb", mode="changes")
    p.output.stop_on_failed_checks = stop
    p.output.bronze_keep_days = 1
    rows = [(1, "old", "2020-01-01"), (1, note, "2020-02-01")]
    assert duckdb_run(tmp_path, p, rows) == (code, left)


# ---------------------------------------------------------------- bronze clean-up
KEEP = 30


def batches(tables, rng, count=4):
    rows = I.random_rows(tables, rng)
    now = dt.datetime.now().replace(microsecond=0)
    for _ in range(count):
        for t, cols in tables.items():
            at = next(i for i, c in enumerate(cols) if c.startswith("UpdatedAt|"))
            for r in rows[t].values():
                r[at] = None if rng.random() < 0.15 else \
                    str(now - dt.timedelta(days=rng.choice([1, 5, 40, 40, 90, 200])))
        yield I.samples(tables, I.as_rows(rows))
        yield I.samples(tables, I.as_rows(rows))            # the same rows read again
        rows = I.mutate(tables, rows, rng, set())


def appended(tables, p, seed=1):
    d = build_design(p)
    con = duckdb.connect()
    for x in schema_ddl("duckdb"):
        con.execute(x)
    for b in batches(tables, random.Random(seed)):
        load_bronze(con, d, b, [], [])      # creates once, then appends
    for v in silver_views(d, p)[0]:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    return d, con


def silver_of(d, con):
    return {s.name: sorted(con.execute(f"SELECT * FROM {qt('silver', s.name)}").fetchall(),
                           key=str) for s in d.silver}


def count(con, s):
    return con.execute(f"SELECT COUNT(*) FROM {qt('bronze', s.bronze_name)}").fetchone()[0]


def check_clean_up(d, con, p, rebuild):
    before = silver_of(d, con)
    removed = 0
    for s in d.silver:
        statements = bronze_cleanup(d, s, p.rules, KEEP, rebuild=rebuild)
        if not statements:
            continue
        had = count(con, s)
        for x in statements:
            con.execute(x)
        removed += had - count(con, s)
        # Nothing old is left to remove: a second run changes nothing.
        now = count(con, s)
        for x in statements:
            con.execute(x)
        assert count(con, s) == now
        bronze = {c.name: c.bronze for c in s.columns}
        keys = ", ".join(f'"{bronze[k]}"' for k in s.natural_key)
        stamp = f'"{bronze[s.order_by]}"'
        filled = " AND ".join(f'"{bronze[k]}" IS NOT NULL' for k in s.natural_key)
        extra = con.execute(
            f"SELECT COUNT(*) FROM (SELECT {keys} FROM {qt('bronze', s.bronze_name)} "
            f"WHERE {filled} GROUP BY {keys} HAVING COUNT(*) FILTER (WHERE {stamp} < "
            f"CURRENT_TIMESTAMP - INTERVAL {KEEP} DAY) > 1 OR MIN({stamp}) < LEAST(MAX({stamp}), "
            f"CURRENT_TIMESTAMP - INTERVAL {KEEP} DAY))").fetchone()[0]
        if not p.rules:
            assert extra == 0, s.name
    assert silver_of(d, con) == before
    return removed


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("rebuild", [False, True])
def test_clean_up_leaves_silver_as_it_was(name, rebuild):
    tables = {t: cols + ["UpdatedAt|datetime|n"]
              for t, cols in I.load(name)["tables"].items()}
    p = I.project(tables)
    p.extracts = {"s": "changes"}
    d, con = appended(tables, p)
    assert check_clean_up(d, con, p, rebuild) > 0


@pytest.mark.parametrize("rebuild", [False, True])
def test_clean_up_with_rules_keeps_the_newest_of_every_key(rebuild):
    """A rule that changes the key, and a filter that drops the newest copy."""
    tables = {"orders": ["Code|varchar(10)|k", "Status|varchar(10)", "UpdatedAt|datetime|n"]}
    p = I.project(tables)
    p.extracts = {"s": "changes"}
    key = build_design(p).silver[0].key
    p.rules = [Rule(id="u", table=key, kind="clean_text", column="Code", actions=["upper"]),
               Rule(id="f", table=key, kind="filter", column="Status", op="!=", value="gone")]
    d = build_design(p)
    con = duckdb.connect()
    for x in schema_ddl("duckdb"):
        con.execute(x)
    old = "2020-01-0"
    load_bronze(con, d, I.samples(tables, {"orders": [
        ["a", "open", old + "1"], ["A", "gone", old + "3"], ["a", "open", old + "2"],
        ["b", "open", old + "1"], ["b", "open", old + "1"], ["c", "open", None],
        ["c", "open", old + "1"], [None, "open", old + "1"], [None, "open", old + "2"]]}), [], [])
    s = d.silver[0]
    for v in silver_views(d, p)[0]:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    check_clean_up(d, con, p, rebuild)
    left = con.execute(f'SELECT "Code", "Status", CAST("UpdatedAt" AS DATE)::VARCHAR FROM '
                       f"{qt('bronze', s.bronze_name)}").fetchall()
    assert sorted(left, key=str) == sorted([
        ("A", "gone", old + "3"), ("b", "open", old + "1"), ("c", "open", None),
        ("c", "open", old + "1"), (None, "open", old + "1"), (None, "open", old + "2")], key=str)


def test_clean_up_files_and_activity():
    p = project()
    p.output.bronze_keep_days = 30
    p.output.failure_alert = True
    files = bundle_files(p)
    sql = files["sql/09_bronze_clean_up.sql"]
    assert "CREATE OR ALTER PROCEDURE [bronze].[clean_up]" in sql and "Run in:" in sql
    assert "DATEADD(DAY, -30, SYSUTCDATETIME())" in sql and "BEGIN TRANSACTION;" in sql
    body = sql[sql.index("    INSERT INTO"):sql.index("    COMMIT")]
    assert len(sqlglot.parse(body, read="tsql")) >= 3
    acts = activities(p)
    assert acts["Clean up bronze"]["typeProperties"]["storedProcedureName"] == \
        "[bronze].[clean_up]"
    assert acts["Clean up bronze"]["dependsOn"] == [
        {"activity": "Data quality", "dependencyConditions": ["Succeeded"]}]
    assert acts["Record the failure"]["dependsOn"][0]["activity"] == "Clean up bronze"
    for target in ("fabric", "spark", "duckdb"):
        q = project(target=target)
        q.output.bronze_keep_days = 30
        got = bundle_files(q)
        assert "sql/09_bronze_clean_up.sql" in got
        if target == "spark":
            assert "INSERT OVERWRITE TABLE `bronze`" in got["sql/09_bronze_clean_up.sql"]
            assert "pipeline/notebooks/nb_bronze_clean_up.ipynb" in got
    for q in (project(), project(mode="full")):
        q.output.bronze_keep_days = 30 if q.extracts["s"] == "full" else None
        got = bundle_files(q)
        assert "sql/09_bronze_clean_up.sql" not in got
        assert "Clean up bronze" not in got[PIPE]
