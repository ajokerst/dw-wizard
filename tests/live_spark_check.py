"""Run a generated Spark SQL (Delta) bundle on a local Spark and compare with the DuckDB test.

Also runs the v0.5 scenarios in tests/v05_scenarios.py.
Needs a Python with pyspark (4.x) and delta-spark, plus Java 17+ (set JAVA_HOME) and on
Windows HADOOP_HOME with winutils.exe. Example (temporary env):
    set JAVA_HOME=...\\jre17\\jdk-17...-jre
    set HADOOP_HOME=...\\hadoop
    sparkenv\\Scripts\\python.exe tests\\live_spark_check.py

Run only on a development machine: it uses a temporary warehouse directory.
"""
from __future__ import annotations

import datetime as dt
import decimal
import os
import pathlib
import shutil
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))


def _setup_java() -> None:
    if not os.environ.get("JAVA_HOME"):
        java = shutil.which("java")
        if java:
            os.environ["JAVA_HOME"] = os.path.dirname(os.path.dirname(os.path.realpath(java)))
    os.environ.setdefault("SPARK_LOCAL_IP", "127.0.0.1")
    # The Python worker must be the same interpreter as the driver.
    os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
    os.environ.setdefault("PYSPARK_DRIVER_PYTHON", sys.executable)


_setup_java()

from pyspark.sql import SparkSession  # noqa: E402
from pyspark.sql import types as T  # noqa: E402
from delta import configure_spark_with_delta_pip  # noqa: E402

from dwwizard.design import build_design  # noqa: E402
from dwwizard.output import bundle_files  # noqa: E402
from dwwizard.project import ScdChoice  # noqa: E402
from dwwizard.sample import run_test  # noqa: E402
from test_phase3 import (SampleTable, _composite_project, demo_samples,  # noqa: E402
                         make_project)


def split_sql(text: str) -> list[str]:
    """Split on ';' outside single-quoted strings, dropping comment-only lines."""
    out, buf, in_str = [], [], False
    for ch in text:
        if ch == "'":
            in_str = not in_str
        if ch == ";" and not in_str:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        out.append("".join(buf))
    stmts = []
    for s in out:
        body = "\n".join(l for l in s.splitlines() if not l.strip().startswith("--")).strip()
        if body:
            stmts.append(body)
    return stmts


def convert(value, ctype):
    if value is None or value == "":
        return None
    v = str(value)
    try:
        if ctype.base in ("int", "bigint", "smallint"):
            return int(float(v))
        if ctype.base == "decimal":
            return decimal.Decimal(v)
        if ctype.base == "float":
            return float(v)
        if ctype.base == "boolean":
            return {"1": True, "0": False, "true": True, "false": False, "y": True,
                    "n": False, "yes": True, "no": False}.get(v.strip().lower())
        if ctype.base == "date":
            return dt.date.fromisoformat(v[:10])
        if ctype.base == "datetime":
            return dt.datetime.fromisoformat(v.replace("Z", "").replace("T", " ")[:19])
        return v
    except Exception:
        return None


def spark_type(ctype):
    base = ctype.base
    if base == "int":
        return T.IntegerType()
    if base == "bigint":
        return T.LongType()
    if base == "smallint":
        return T.ShortType()
    if base == "decimal":
        return T.DecimalType(ctype.precision or 18, ctype.scale or 0)
    if base == "float":
        return T.DoubleType()
    if base == "boolean":
        return T.BooleanType()
    if base == "date":
        return T.DateType()
    if base == "datetime":
        return T.TimestampType()
    if base == "binary":
        return T.BinaryType()
    return T.StringType()


def load_bronze(spark, d, samples) -> None:
    for s in d.silver:
        sample = samples.get(s.key)
        if sample is None:
            continue
        idx = {c.lower(): i for i, c in enumerate(sample.columns)}
        cols = [n for n, _, _ in s.bronze_columns]
        schema = T.StructType([T.StructField(n, spark_type(ct), True)
                               for n, ct, _ in s.bronze_columns])
        rows = []
        for r in sample.rows:
            rows.append(tuple(
                convert(r[idx[n.lower()]], ct) if n.lower() in idx and idx[n.lower()] < len(r)
                else None
                for n, ct, _ in s.bronze_columns))
        if not rows:
            continue
        df = spark.createDataFrame(rows, schema=schema)
        df.write.mode("append").insertInto(f"bronze.{s.bronze_name}")
    return cols


def run_stmts(spark, text: str, label: str, failures: list[str]) -> int:
    n = 0
    for stmt in split_sql(text):
        try:
            spark.sql(stmt)
            n += 1
        except Exception as e:
            failures.append(f"{label}: {type(e).__name__}: {str(e)[:500]}")
    return n


def gold_counts(spark, d) -> dict[str, int]:
    out = {}
    names = [g.name for g in d.gold] + [g.history for g in d.gold if g.history]
    for n in names:
        out[n] = spark.sql(f"SELECT COUNT(*) AS c FROM gold.{n}").collect()[0]["c"]
    if d.date_dim:
        out["dim_date"] = spark.sql("SELECT COUNT(*) AS c FROM gold.dim_date").collect()[0]["c"]
    return out


def main() -> int:
    warehouse = tempfile.mkdtemp(prefix="dw_wizard_spark_")
    builder = (SparkSession.builder.appName("dw_wizard_check").master("local[1]")
               .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
               .config("spark.sql.catalog.spark_catalog",
                       "org.apache.spark.sql.delta.catalog.DeltaCatalog")
               .config("spark.ui.enabled", "false")
               .config("spark.sql.shuffle.partitions", "1")
               .config("spark.driver.host", "127.0.0.1")
               .config("spark.sql.session.timeZone", "UTC")
               .config("spark.sql.warehouse.dir", warehouse))
    spark = configure_spark_with_delta_pip(builder).getOrCreate()
    spark.sparkContext.setLogLevel("ERROR")
    failures: list[str] = []
    p = make_project("spark")
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName", "City"]),
             "tms.dbo.carriers": ScdChoice(type=3, tracked=["Phone"]),
             "tms.dbo.locations": ScdChoice(type=6, tracked=["LocName"]),
             "tms.dbo.tags": ScdChoice(type=4, tracked=["TagName"]),
             "tms.dbo.statuscodes": ScdChoice(type=0)}
    d = build_design(p)
    files = bundle_files(p)
    samples = demo_samples()
    checks = run_test(p, d, samples)

    try:
        for path in ("sql/00_schemas.sql", "sql/01_bronze_tables.sql", "sql/02_silver_views.sql",
                     "sql/03_gold_tables.sql", "sql/04_dim_date.sql", "sql/05_load_gold.sql"):
            n = run_stmts(spark, files[path], path, failures)
            print(f"{path}: {n} statement(s), {'ok' if not failures else 'see errors'}")
        if failures:
            return report(failures)
        load_bronze(spark, d, samples)
        # gold load statements are the INSERT/MERGE statements in 05; those before data were no-ops
        n = run_stmts(spark, files["sql/05_load_gold.sql"], "05_load_gold.sql (load)", failures)
        first = gold_counts(spark, d)
        run_stmts(spark, files["sql/05_load_gold.sql"], "05_load_gold.sql (re-run)", failures)
        second = gold_counts(spark, d)
        print("gold counts after load:", first)
        if first != second:
            failures.append(f"re-run changed row counts: {first} -> {second}")
        expected = {t.name.split(".", 1)[1]: t.rows for t in checks.tables
                    if t.layer == "gold"}
        for name, want in expected.items():
            if first.get(name) != want:
                failures.append(f"gold.{name}: Spark has {first.get(name)}, DuckDB expected {want}")
        print("compared with DuckDB sample test:", "match" if not any(
            "DuckDB expected" in f for f in failures) else "MISMATCH")

        dq_ok = 0
        for stmt in split_sql(files["dq/dq_checks.sql"]):
            try:
                row = spark.sql(stmt).collect()[0]
                vals = tuple(row)
                if len(vals) != 3:
                    failures.append(f"dq unexpected row: {vals}")
                else:
                    dq_ok += 1
            except Exception as e:
                failures.append(f"dq: {type(e).__name__}: {str(e)[:300]}")
        print(f"dq checks ran on Spark: {dq_ok}")

        # SCD changes on the real Spark engine (Delta MERGE)
        spark.sql("UPDATE bronze.tms__dbo__customers SET CustName = 'Contoso Foods Inc', "
                  "Addr1 = '1 New St' WHERE CustomerID = 1")
        spark.sql("UPDATE bronze.tms__dbo__carriers SET Phone = '614-555-0999' "
                  "WHERE CarrierID = 10")
        spark.sql("UPDATE bronze.tms__dbo__customers SET CustName = UPPER(CustName) "
                  "WHERE CustomerID = 2")
        spark.sql("UPDATE bronze.tms__dbo__locations SET LocName = 'Columbus Main' "
                  "WHERE LocationID = 100")
        n = run_stmts(spark, files["sql/05_load_gold.sql"], "05_load_gold.sql (changed)", failures)
        rows = spark.sql("SELECT customer_name, address_1, is_current FROM gold.dim_customer "
                         "WHERE customer_id = 1 ORDER BY effective_from").collect()
        got = [(r["customer_name"], r["address_1"], r["is_current"]) for r in rows]
        if got != [("Contoso Foods", "1 New St", False), ("Contoso Foods Inc", "1 New St", True)]:
            failures.append(f"Type 2 history on Spark wrong: {got}")
        rows = spark.sql("SELECT customer_name FROM gold.dim_customer WHERE customer_id = 2 "
                         "ORDER BY effective_from").collect()
        if [r["customer_name"] for r in rows] != ["Litware Supply", "LITWARE SUPPLY"]:
            failures.append(f"case-only Type 2 change missed on Spark: {rows}")
        gap = spark.sql(
            "SELECT COUNT(*) AS c FROM (SELECT customer_id, effective_to, "
            "LEAD(effective_from) OVER (PARTITION BY customer_id ORDER BY effective_from) AS nxt "
            "FROM gold.dim_customer WHERE customer_id <> -1) WHERE nxt IS NOT NULL "
            "AND effective_to <> nxt").collect()[0]["c"]
        if gap:
            failures.append(f"Type 2 has {gap} gap(s) on Spark")
        got = spark.sql("SELECT phone, previous_phone FROM gold.dim_carrier "
                        "WHERE carrier_id = 10").collect()
        if [(r["phone"], r["previous_phone"]) for r in got] != [("614-555-0999", "614-555-0101")]:
            failures.append(f"Type 3 previous value on Spark wrong: {got}")
        loc = spark.sql("SELECT current_location_name FROM gold.dim_location "
                        "WHERE location_id = 100 ORDER BY effective_from").collect()
        if [r["current_location_name"] for r in loc] != ["Columbus Main", "Columbus Main"]:
            failures.append(f"Type 6 current column on Spark wrong: {loc}")
        print("Type 2 / 3 / 6 history on Spark:", "ok" if not failures else "see failures")

        # Composite natural key with hash keys (XXHASH64 path)
        cp = _composite_project(target="spark")
        cd = build_design(cp)
        cfiles = bundle_files(cp)
        for path in ("sql/00_schemas.sql", "sql/01_bronze_tables.sql", "sql/02_silver_views.sql",
                     "sql/03_gold_tables.sql", "sql/05_load_gold.sql"):
            if path in cfiles:
                run_stmts(spark, cfiles[path], "composite " + path, failures)
        csamples = {
            "src.dbo.tenant_codes": SampleTable(
                columns=["tenant_id", "code", "label"],
                rows=[[1, "A", "Alpha"], [1, "B", "Beta"]]),
            "src.dbo.events": SampleTable(
                columns=["event_id", "tenant_id", "code", "amount"],
                rows=[[1, 1, "A", "10.00"], [2, 1, "B", "20.00"], [3, 9, "Z", "30.00"]]),
        }
        load_bronze(spark, cd, csamples)
        run_stmts(spark, cfiles["sql/05_load_gold.sql"], "composite load", failures)
        rows = spark.sql(
            "SELECT f.event_id, d.tenant_id, d.code FROM gold.fact_event f "
            "JOIN gold.dim_tenant_code d ON d.tenant_code_key = f.tenant_code_key "
            "ORDER BY f.event_id").collect()
        got = [(r["event_id"], r["tenant_id"], r["code"]) for r in rows]
        if got != [(1, 1, "A"), (2, 1, "B"), (3, -1, "-1")]:
            failures.append(f"composite hash key facts on Spark wrong: {got}")
        print("composite natural key + XXHASH64 keys on Spark:",
              "ok" if not failures else "see failures")

        run_v05_scenarios(spark, failures)
    finally:
        spark.stop()
        shutil.rmtree(warehouse, ignore_errors=True)
    return report(failures)


def run_v05_scenarios(spark, failures: list[str]) -> None:
    """v0.5 Kimball features (tests/v05_scenarios.py): fact types, allocate, bridge weights,
    junk dimensions, mini-dimension / Type 5, Type 7, audit dimension. Each scenario gets
    fresh schemas, loads batch 1 then batch 2, and compares with the DuckDB-proven results."""
    from dwwizard.sqlgen import finalize
    from v05_scenarios import ALL, norm
    for sc in ALL:
        before = len(failures)
        for schema in ("gold", "silver", "bronze"):
            spark.sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        p = sc.project("spark")
        d = build_design(p)
        files = bundle_files(p)
        for path in ("sql/00_schemas.sql", "sql/01_bronze_tables.sql", "sql/02_silver_views.sql",
                     "sql/03_gold_tables.sql", "sql/04_dim_date.sql"):
            if path in files:
                run_stmts(spark, files[path], f"{sc.name} {path}", failures)
        if len(failures) > before:
            print(f"v0.5 {sc.name} on Spark: setup failed")
            continue
        for i, batch in enumerate((sc.batch1(), sc.batch2()), start=1):
            for s in d.silver:
                spark.sql(f"DELETE FROM bronze.{s.bronze_name}")
            load_bronze(spark, d, batch)
            run_stmts(spark, files["sql/05_load_gold.sql"], f"{sc.name} load {i}", failures)
        for label, query, want in sc.expect:
            try:
                got = norm([tuple(r) for r in
                            spark.sql(finalize(query, "spark", pretty=False)).collect()])
            except Exception as e:
                failures.append(f"{sc.name}: {label}: {type(e).__name__}: {str(e)[:300]}")
                continue
            if got != want:
                failures.append(f"{sc.name}: {label}: Spark has {got}, expected {want}")
        print(f"v0.5 {sc.name} on Spark:", "ok" if len(failures) == before else "see failures")


def report(failures: list[str]) -> int:
    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nSpark check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
