"""Run a generated T-SQL bundle against a real SQL Server and compare with the DuckDB test.

Usage:
    python tests/live_sqlserver_check.py
    python tests/live_sqlserver_check.py --server localhost --database dw_wizard_check --keep

Authentication is Windows (Trusted_Connection). A scratch database is dropped at the end
unless --keep is given. Run only against a development SQL Server. Also runs the v0.5
scenarios in tests/v05_scenarios.py, each in its own scratch database (<database>_<scenario>),
and the v0.8 type scan, data file and compare (<database>_v08).
"""
from __future__ import annotations

import argparse
import datetime as dt
import decimal
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import pyodbc  # noqa: E402

from dwwizard.design import build_design  # noqa: E402
from dwwizard.output import bundle_files  # noqa: E402
from dwwizard.project import ScdChoice  # noqa: E402
from dwwizard.sample import run_test  # noqa: E402
from test_phase3 import (SampleTable, _composite_project, demo_samples,  # noqa: E402
                         make_project)

BATCH = re.compile(r"\r?\nGO\s*(?:\r?\n|$)", re.I)


def connect(server: str, database: str, autocommit: bool = False):
    cs = (f"Driver={{ODBC Driver 18 for SQL Server}};Server={server};Database={database};"
          "Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=yes;")
    return pyodbc.connect(cs, autocommit=autocommit, timeout=30)


def run_batches(con, text: str, label: str) -> list[str]:
    errors = []
    for i, batch in enumerate(BATCH.split(text)):
        body = "\n".join(l for l in batch.splitlines() if not l.strip().startswith("--")).strip()
        if not body:
            continue
        try:
            con.execute(body)
        except Exception as e:
            errors.append(f"{label} batch {i + 1}: {type(e).__name__}: {str(e)[:400]}")
    return errors


def convert(value, ctype):
    """Sample string to a typed value; None when it will not convert (bad source row)."""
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
        if ctype.base == "time":
            return dt.time.fromisoformat(v[:8])
        if ctype.base == "binary":
            return bytes.fromhex(v)
        if ctype.length:
            return v[: ctype.length]
        return v
    except Exception:
        return None


def load_bronze(con, d, samples) -> None:
    for s in d.silver:
        sample = samples.get(s.key)
        if sample is None:
            continue
        idx = {c.lower(): i for i, c in enumerate(sample.columns)}
        cols = [n for n, _, _ in s.bronze_columns]
        picks = []
        for name, ctype, _ in s.bronze_columns:
            i = idx.get(name.lower())
            picks.append((i, ctype))
        rows = []
        for r in sample.rows:
            rows.append([convert(r[i], ctype) if i is not None and i < len(r) else None
                         for i, ctype in picks])
        if not rows:
            continue
        collist = ", ".join(f"[{c}]" for c in cols)
        marks = ", ".join("?" for _ in cols)
        cur = con.cursor()
        cur.executemany(f"INSERT INTO [bronze].[{s.bronze_name}] ({collist}) VALUES ({marks})",
                        rows)
        con.commit()


def gold_counts(con, d) -> dict[str, int]:
    out = {}
    names = [g.name for g in d.gold] + [g.history for g in d.gold if g.history]
    for n in names:
        out[n] = con.execute(f"SELECT COUNT(*) FROM [gold].[{n}]").fetchone()[0]
    if d.date_dim:
        out["dim_date"] = con.execute("SELECT COUNT(*) FROM [gold].[dim_date]").fetchone()[0]
    return out


def run_v05_scenarios(args, master, failures: list[str]) -> None:
    """v0.5 Kimball features (tests/v05_scenarios.py): fact types, allocate, bridge weights,
    junk dimensions, mini-dimension / Type 5, Type 7, audit dimension. Each scenario gets its
    own scratch database ({database}_{scenario}), loads batch 1 then batch 2, and compares
    with the DuckDB-proven results."""
    from dwwizard.sqlgen import finalize
    from v05_scenarios import ALL, norm
    order = ["sql/00_schemas.sql", "sql/01_bronze_tables.sql", "sql/02_silver_views.sql",
             "sql/03_gold_tables.sql", "sql/04_dim_date.sql", "sql/05_load_procedures.sql",
             "sql/07_indexes.sql"]
    for sc in ALL:
        before = len(failures)
        db = f"{args.database}_{sc.name}"
        drop = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
                f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
        master.execute(drop)
        master.execute(f"CREATE DATABASE [{db}]")
        p = sc.project("tsql")
        d = build_design(p)
        files = bundle_files(p)
        con = connect(args.server, db)
        try:
            for path in order:
                if path in files:
                    failures += run_batches(con, files[path], f"{sc.name} {path}")
            if len(failures) > before:
                print(f"v0.5 {sc.name} on SQL Server: setup failed")
                continue
            for i, batch in enumerate((sc.batch1(), sc.batch2()), start=1):
                for s in d.silver:
                    con.execute(f"DELETE FROM [bronze].[{s.bronze_name}]")
                con.commit()
                load_bronze(con, d, batch)
                failures += run_batches(con, files["sql/06_run_load.sql"], f"{sc.name} load {i}")
            for label, query, want in sc.expect:
                try:
                    got = norm(con.execute(finalize(query, "tsql", pretty=False)).fetchall())
                except Exception as e:
                    failures.append(f"{sc.name}: {label}: {type(e).__name__}: {str(e)[:300]}")
                    continue
                if got != want:
                    failures.append(f"{sc.name}: {label}: SQL Server has {got}, expected {want}")
            print(f"v0.5 {sc.name} on SQL Server:",
                  "ok" if len(failures) == before else "see failures")
        finally:
            con.close()
            if not args.keep:
                master.execute(drop)


def run_v08(args, master, failures: list[str]) -> None:
    """v0.8 on the real engine: the full-row type scan, a data file whose text silver converts,
    and compare with an existing warehouse (then apply its script and compare again)."""
    from dwwizard import coltypes, compare
    from dwwizard.ingest import data_file
    from dwwizard.ingest.db_metadata import ConnectionRequest, read_schema
    from dwwizard.project import Project
    from dwwizard.suggest import suggest
    before = len(failures)
    db = f"{args.database}_v08"
    drop = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
            f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
    master.execute(drop)
    master.execute(f"CREATE DATABASE [{db}]")
    con = connect(args.server, db)
    req = ConnectionRequest(kind="sqlserver", source_name="src", server=args.server, database=db,
                            auth="windows", trust_server_certificate=True)
    try:
        # ---- the scan must agree with counting the same rows in Python
        cols = {"thing_id": ["1", "2", "3"], "code": ["007", "1", None],
                "day": ["2026-01-02", "", "2026-02-03"], "amt": ["1.25", "3", "-4.5"],
                "stamp": ["2026-01-02 10:00", "2026-01-02", None],
                "slash": ["1/2/2026", "3/4/2026", "5/6/2026"], "yes": ["true", "false", " "],
                "word": ["caf\u00e9", "b", "c"], "hour": ["10:30", "11:00", None],
                "bad_day": ["2026-02-30", "2026-01-01", None], "sci": ["1e5", "2", "3"]}
        con.execute("CREATE TABLE [dbo].[things] (" + ", ".join(
            f"[{c}] NVARCHAR(MAX) NULL" for c in cols) + ", [at] DATETIME2 NULL)")
        rows = [[*r, dt.datetime(2026, 1, 1)] for r in zip(*cols.values())]
        for r in rows:
            con.execute(f"INSERT INTO [dbo].[things] VALUES ({', '.join('?' * len(r))})", r)
        con.commit()
        schema = read_schema(req)
        scan = coltypes.scan(req, schema)
        want = coltypes.from_samples(schema, {"src.dbo.things": SampleTable(
            columns=[*cols, "at"], rows=[[*r[:-1], "2026-01-01 00:00:00"] for r in rows])},
            complete=True)
        a = {x.column: x.suggested for x in scan.suggestions}
        b = {x.column: x.suggested for x in want.suggestions}
        if a != b or any("Could not" in n for n in scan.notes):
            failures.append(f"type scan: SQL Server says {a}, expected {b}; {scan.notes}")
        print("type scan on SQL Server:", "ok" if a == b else "DIFFERENT")

        # ---- a data file: bronze text, converted in silver, bad values counted
        text = ("order_id,customer,order_date,amount,qty\n1,Ann,2026-01-05,10.50,2\n"
                "2,Bob,2026-01-06,20,1\n3,Cy,,5.25,4\n")
        fs, found, _, _ = data_file.load("orders.csv", text.encode(), "shop")
        key = "shop.files.orders"
        full = SampleTable(columns=found[key][0], rows=found[key][1])
        for x in coltypes.from_samples(fs, {key: full}, complete=True).suggestions:
            c = next(c for c in fs.tables[0].columns if c.name == x.column)
            c.source_type, c.data_type = c.data_type, x.suggested
        p = Project(schema=fs, suggestions=suggest(fs), target="tsql",
                    kind_overrides={key: "fact"})
        p.output.load_columns = True
        d, files = build_design(p), bundle_files(p)
        for path in sorted(k for k in files if k.startswith("sql/") and "06_" not in k):
            failures += run_batches(con, files[path], f"data file {path}")
        full.rows.append(["4", "Di", "soon", "", "12.7"])
        load_bronze(con, d, {key: full})
        failures += run_batches(con, files["sql/06_run_load.sql"], "data file load")
        fact = next(g for g in d.gold if g.kind == "fact")
        got = con.execute(f"SELECT [order_id], [order_date], [amount], [quantity] FROM "
                          f"[gold].[{fact.name}] ORDER BY [order_id]").fetchall()
        expect = [(1, dt.date(2026, 1, 5), decimal.Decimal("10.50"), 2),
                  (2, dt.date(2026, 1, 6), decimal.Decimal("20.00"), 1),
                  (3, None, decimal.Decimal("5.25"), 4), (4, None, None, None)]
        if [tuple(r) for r in got] != expect:
            failures.append(f"data file in gold: {got}, expected {expect}")
        failed = {}
        for stmt in files["dq/dq_checks.sql"].split(";"):
            body = "\n".join(x for x in stmt.splitlines() if not x.strip().startswith("--"))
            if "'converts_" in body:
                r = con.execute(body).fetchone()
                failed[r[0].rsplit("_", 1)[-1]] = r[2]
        if {k: v for k, v in failed.items() if v} != {"date": 1, "quantity": 1}:
            failures.append(f"convert checks on SQL Server: {failed}")
        print("data file with converted columns on SQL Server:",
              "ok" if len(failures) == before else "see failures")

        # ---- compare: same, then behind, then caught up
        con.commit()
        same = compare.compare(d, req)
        if same.differences:
            failures.append(f"compare: a fresh warehouse differs: {same.differences[:5]}")
        con.execute(f"ALTER TABLE [gold].[{fact.name}] DROP COLUMN [amount]")
        con.execute("ALTER TABLE [gold].[dim_date] ALTER COLUMN [month_name] VARCHAR(10) NULL")
        con.commit()
        behind = compare.compare(d, req)
        kinds = {(x.kind, x.column) for x in behind.differences}
        if kinds != {("new_column", "amount"), ("wider", "month_name")}:
            failures.append(f"compare: found {kinds}")
        failures += run_batches(con, behind.sql, "compare script")
        con.commit()
        left = compare.compare(d, req).differences
        if left:
            failures.append(f"compare: still different after its script: {left}")
        print("compare with an existing warehouse on SQL Server:",
              "ok" if not same.differences and not left else "see failures")
    except Exception as e:
        failures.append(f"v0.8: {type(e).__name__}: {str(e)[:400]}")
    finally:
        con.close()
        if not args.keep:
            master.execute(drop)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="localhost")
    ap.add_argument("--database", default="dw_wizard_check")
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9_]+", args.database):
        print("Database name must be letters, digits and underscores only")
        return 2
    db = args.database
    master = connect(args.server, "master", autocommit=True)
    master.execute(f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
                   f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
    master.execute(f"CREATE DATABASE [{db}]")
    print(f"created {db} on {args.server}")

    p = make_project("tsql")
    p.scd = {"tms.dbo.customers": ScdChoice(type=2, tracked=["CustName", "City"]),
             "tms.dbo.carriers": ScdChoice(type=3, tracked=["Phone"]),
             "tms.dbo.locations": ScdChoice(type=6, tracked=["LocName"]),
             "tms.dbo.tags": ScdChoice(type=4, tracked=["TagName"]),
             "tms.dbo.statuscodes": ScdChoice(type=0)}
    d = build_design(p)
    files = bundle_files(p)
    samples = demo_samples()
    checks = run_test(p, d, samples)             # the DuckDB reference result

    failures: list[str] = []
    con = connect(args.server, db)
    try:
        order = ["sql/00_schemas.sql", "sql/01_bronze_tables.sql", "sql/02_silver_views.sql",
                 "sql/03_gold_tables.sql", "sql/04_dim_date.sql", "sql/05_load_procedures.sql",
                 "sql/07_indexes.sql"]
        for path in order:
            errs = run_batches(con, files[path], path)
            failures += errs
            print(f"{path}: {'ok' if not errs else str(len(errs)) + ' error(s)'}")
            for e in errs:
                print("  ", e)
        if failures:
            return 1

        load_bronze(con, d, samples)
        errs = run_batches(con, files["sql/06_run_load.sql"], "sql/06_run_load.sql")
        failures += errs
        for e in errs:
            print("  ", e)
        first = gold_counts(con, d)
        errs = run_batches(con, files["sql/06_run_load.sql"], "sql/06_run_load.sql (re-run)")
        failures += errs
        second = gold_counts(con, d)
        print("gold counts after load:", first)
        if first != second:
            failures.append(f"re-run changed row counts: {first} -> {second}")
        expected = {t.name.split(".", 1)[1]: t.rows for t in checks.tables
                    if t.layer == "gold"}
        for name, want in expected.items():
            got = first.get(name)
            if got != want:
                failures.append(f"gold.{name}: SQL Server has {got}, DuckDB expected {want}")
        print("compared with DuckDB sample test:", "match" if not any(
            "DuckDB expected" in f for f in failures) else "MISMATCH")
        idx_count = con.execute(
            "SELECT COUNT(*) FROM sys.indexes WHERE name LIKE 'ix_%' AND object_id IN "
            "(OBJECT_ID(N'gold.fact_order'), OBJECT_ID(N'gold.dim_customer'))").fetchone()[0]
        if idx_count < 3:
            failures.append(f"expected at least 3 generated indexes, found {idx_count}")
        print(f"generated indexes on SQL Server: {idx_count}")

        # data quality file: every statement must run and return check_id, severity, failures
        dq_text = files["dq/dq_checks.sql"]
        dq_ok = 0
        for i, stmt in enumerate(dq_text.split(";")):
            if "SELECT" not in stmt:
                continue
            body = "\n".join(l for l in stmt.splitlines()
                             if not l.strip().startswith("--")).strip()
            if not body:
                continue
            try:
                row = con.execute(body).fetchone()
                if row is None or len(row) != 3:
                    failures.append(f"dq statement {i + 1}: unexpected result {row}")
                else:
                    dq_ok += 1
            except Exception as e:
                failures.append(f"dq statement {i + 1}: {type(e).__name__}: {str(e)[:300]}")
        print(f"dq checks ran on SQL Server: {dq_ok}")

        # SCD change test on the real engine: Type 2 customer and Type 3 carrier
        con.execute("UPDATE [bronze].[tms__dbo__customers] SET [CustName] = 'Contoso Foods Inc', "
                    "[Addr1] = '1 New St' WHERE [CustomerID] = 1")
        con.execute("UPDATE [bronze].[tms__dbo__carriers] SET [Phone] = '614-555-0999' "
                    "WHERE [CarrierID] = 10")
        con.commit()
        errs = run_batches(con, files["sql/06_run_load.sql"], "sql/06_run_load.sql (changed)")
        failures += errs
        for e in errs:
            print("  ", e)
        rows = con.execute("SELECT [customer_name], [address_1], [is_current] FROM "
                           "[gold].[dim_customer] WHERE [customer_id] = 1 ORDER BY "
                           "[effective_from]").fetchall()
        if [tuple(r) for r in rows] != [("Contoso Foods", "1 New St", False),
                                        ("Contoso Foods Inc", "1 New St", True)]:
            failures.append(f"Type 2 history on SQL Server wrong: {rows}")
        gap = con.execute(
            "SELECT COUNT(*) FROM (SELECT [customer_id], [effective_to], LEAD([effective_from]) "
            "OVER (PARTITION BY [customer_id] ORDER BY [effective_from]) AS [next_from] "
            "FROM [gold].[dim_customer] WHERE [customer_id] <> -1) x "
            "WHERE [next_from] IS NOT NULL AND [effective_to] <> [next_from]").fetchone()[0]
        if gap:
            failures.append(f"Type 2 has {gap} gap(s) between versions")
        got = con.execute("SELECT [phone], [previous_phone] FROM [gold].[dim_carrier] "
                          "WHERE [carrier_id] = 10").fetchall()
        if [tuple(r) for r in got] != [("614-555-0999", "614-555-0101")]:
            failures.append(f"Type 3 previous value on SQL Server wrong: {got}")
        # Case-only change on a default case-insensitive collation must still create a version
        con.execute("UPDATE [bronze].[tms__dbo__customers] SET [CustName] = UPPER([CustName]) "
                    "WHERE [CustomerID] = 2")
        con.commit()
        failures += run_batches(con, files["sql/06_run_load.sql"], "sql/06_run_load.sql (case)")
        rows = con.execute("SELECT [customer_name], [is_current] FROM [gold].[dim_customer] "
                           "WHERE [customer_id] = 2 ORDER BY [effective_from]").fetchall()
        if [tuple(r) for r in rows] != [("Litware Supply", False),
                                        ("LITWARE SUPPLY", True)]:
            failures.append(f"case-only Type 2 change missed on SQL Server: {rows}")
        print("Type 2 / Type 3 history on SQL Server:", "ok" if not failures else "see failures")

        # Hash key parts must not collide on the delimiter or on NULL
        from dwwizard.sqlgen import _sk_sql, lit

        def hash_of(a, b):
            expr = _sk_sql([lit(a) if a is not None else "NULL",
                            lit(b) if b is not None else "NULL"], "tsql")
            return con.execute("SELECT " + expr).fetchone()[0]

        hashes = [hash_of("x|y", "z"), hash_of("x", "y|z"), hash_of("a", None),
                  hash_of(None, "a"), hash_of("\\N", None), hash_of("\\N", "a")]
        if len(set(hashes)) != len(hashes):
            failures.append(f"hash key parts collide on SQL Server: {hashes}")
        print("hash key escaping on SQL Server:", "ok" if len(set(hashes)) == len(hashes)
              else "COLLISION")

        # Composite natural key with hash surrogate keys (HASHBYTES path)
        cp = _composite_project(target="tsql")
        cp.keys.strategy = "hash"
        cd = build_design(cp)
        cfiles = bundle_files(cp)
        for path in order:
            if path in cfiles:
                failures += run_batches(con, cfiles[path], "composite " + path)
        csamples = {
            "src.dbo.tenant_codes": SampleTable(
                columns=["tenant_id", "code", "label"],
                rows=[[1, "A", "Alpha"], [1, "B", "Beta"]]),
            "src.dbo.events": SampleTable(
                columns=["event_id", "tenant_id", "code", "amount"],
                rows=[[1, 1, "A", "10.00"], [2, 1, "B", "20.00"], [3, 9, "Z", "30.00"]]),
        }
        load_bronze(con, cd, csamples)
        errs = run_batches(con, cfiles["sql/06_run_load.sql"], "composite load")
        failures += errs
        for e in errs:
            print("  ", e)
        rows = con.execute(
            "SELECT f.[event_id], d.[tenant_id], d.[code] FROM [gold].[fact_event] f "
            "JOIN [gold].[dim_tenant_code] d ON d.[tenant_code_key] = f.[tenant_code_key] "
            "ORDER BY f.[event_id]").fetchall()
        if [tuple(r) for r in rows] != [(1, 1, "A"), (2, 1, "B"), (3, -1, "-1")]:
            failures.append(f"composite hash key facts on SQL Server wrong: {rows}")
        print("composite natural key + HASHBYTES keys on SQL Server:",
              "ok" if not failures else "see failures")

        run_v05_scenarios(args, master, failures)
        run_v08(args, master, failures)
    finally:
        con.close()
        if not args.keep:
            master.execute(f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] "
                           f"SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
            print(f"dropped {db}")
        master.close()

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("\nSQL Server check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
