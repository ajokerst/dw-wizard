"""Run a generated T-SQL bundle against a real SQL Server and compare with the DuckDB test.

Usage:
    python tests/live_sqlserver_check.py
    python tests/live_sqlserver_check.py --server localhost --database dw_wizard_check --keep

Authentication is Windows (Trusted_Connection). A scratch database is dropped at the end
unless --keep is given. Run only against a development SQL Server. Also runs the v0.5
scenarios in tests/v05_scenarios.py, each in its own scratch database (<database>_<scenario>),
the v0.8 type scan, data file and compare (<database>_v08), and four days of v0.9 daily
loads (<database>_v09), and the warehouse.py tool of v0.10 (<database>_v10), and
privacy and access of v0.11 with real database users (<database>_security). The data contracts
of v0.12 run in the v0.10 part. One dimension from two systems and the row counts of v0.13 run
in their own database (<database>_shared).
"""
from __future__ import annotations

import argparse
import datetime as dt
import decimal
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

try:
    import pyodbc  # noqa: E402
    __import__("yaml")
except ImportError as e:
    sys.exit(f"{e.name} is not installed here yet. Double-click \"Start DW Wizard.bat\" once: it "
             "installs everything. Then run this check again.")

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
    order = ["sql/00_schemas.sql", "sql/01_bronze_tables.sql",
                 "sql/01a_run_log.sql", "sql/02_silver_views.sql",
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


class Live:
    """tests/v09_scenarios.py on a real SQL Server (one scratch database, autocommit)."""
    target = "tsql"

    def __init__(self, con, failures: list[str]):
        self.con, self.failures = con, failures

    def batches(self, files: dict, paths: list[str]) -> None:
        for path in paths:
            if path in files:
                self.failures += run_batches(self.con, files[path], f"v0.9 {path}")

    def setup(self, files):
        self.batches(files, sorted(k for k in files if k.startswith("sql/") and "06_" not in k))

    def native(self, sql):
        cur = self.con.execute(sql)
        return cur.fetchall() if cur.description else []

    def ask(self, sql):
        from dwwizard.sqlgen import finalize
        return self.native(finalize(sql, "tsql", pretty=False))

    def insert(self, schema, table, rows):
        for r in rows:
            self.con.execute(f"INSERT INTO [{schema}].[{table}] VALUES "
                             f"({', '.join('?' * len(r))})", r)

    def load(self, files):
        self.batches(files, ["sql/06_run_load.sql"])

    def gate(self, files):
        """The whole gate script as one batch, like the pipeline sends it. Returns its error."""
        try:
            cur = self.con.execute(files["dq/dq_gate.sql"])
            while cur.nextset():        # the error comes after the result rows
                pass
        except pyodbc.Error as e:
            return str(e)
        return ""

    def clean_up(self, files):
        self.con.execute("EXEC [bronze].[clean_up]")


def run_v09(args, master, failures: list[str]) -> None:
    """v0.9: the pipeline's incremental copy, deleted and filtered rows, a compare window,
    bronze clean-up and the checks gate, played over four days."""
    import v09_scenarios
    before = len(failures)
    db = f"{args.database}_v09"
    drop = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
            f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
    master.execute(drop)
    master.execute(f"CREATE DATABASE [{db}]")
    con = connect(args.server, db, autocommit=True)
    try:
        failures += [f"v0.9: {x}" for x in v09_scenarios.run(Live(con, failures))]
    except Exception as e:
        failures.append(f"v0.9: {type(e).__name__}: {str(e)[:400]}")
    finally:
        con.close()
        if not args.keep:
            master.execute(drop)
    print("v0.9 daily loads on SQL Server:",
          "ok" if len(failures) == before else "see failures")


def statements(text: str) -> list[str]:
    """The queries of a file, without comments."""
    text = "\n".join(x for x in text.splitlines() if not x.lstrip().startswith("--"))
    return [q for q in re.split(r";\s*$", text, flags=re.M) if q.strip()]


def run_v10(args, master, failures: list[str]) -> None:
    """v0.10: warehouse.py itself, on a scratch database: deploy, load, a failed step, restart,
    a date reload, a failed check and an upgrade that keeps the rows."""
    import os
    import subprocess
    import tempfile

    import v09_scenarios as V
    from dwwizard.project import KeySettings
    before = len(failures)
    db = f"{args.database}_v10"
    drop = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
            f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
    master.execute(drop)
    master.execute(f"CREATE DATABASE [{db}]")

    def check(label, ok, said="") -> None:
        if not ok:
            failures.append(f"v0.10 {label}: {str(said)[-700:]}")

    with tempfile.TemporaryDirectory() as folder:
        root = pathlib.Path(folder)

        def write(p) -> None:
            for path, text in bundle_files(p).items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text, encoding="utf-8")

        def tool(*words) -> tuple[int, str]:
            done = subprocess.run([sys.executable, "warehouse.py", *words, "--env", "dev"],
                                  cwd=root, capture_output=True, text=True, encoding="utf-8",
                                  env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            return done.returncode, done.stdout + done.stderr

        old = V.project("tsql")
        old.keys = KeySettings(mark_deleted=False)
        write(old)
        (root / "settings" / "dev.toml").write_text(
            f'[warehouse]\nserver = {json.dumps(args.server)}\ndatabase = "{db}"\nlogin = "windows"\n'
            "trust_server_certificate = true\n", encoding="utf-8")
        con = None
        try:
            code, said = tool("deploy", "--yes")
            check("deploy", code == 0, said)
            code, said = tool("check")
            check("second look finds nothing", "Nothing to change" in said, said)
            con = connect(args.server, db, autocommit=True)

            def rows(sql):
                return [tuple(r) for r in con.execute(sql).fetchall()]

            def orders(first: int, last: int) -> None:
                con.execute("DELETE FROM bronze.shop__dbo__orders")
                con.execute("INSERT INTO bronze.shop__dbo__orders VALUES "
                            f"(1, 1, '20250601', {first}, 'ok', '2026-01-01'), "
                            "(2, 2, '20260228', 20, 'ok', '2026-02-28'), "
                            f"(3, 1, '20260301', {last}, 'ok', '2026-03-01')")

            con.execute("INSERT INTO bronze.crm__dbo__customers VALUES (1, 'Ann'), (2, 'Bob')")
            orders(10, 30)
            amount = "SELECT CAST(amount AS INT) FROM gold.fact_order WHERE order_id = 1"
            code, said = tool("load")
            check("load", code == 0 and "gold.fact_order: 3 rows  (+3)" in said, said)

            view = rows("SELECT definition FROM sys.sql_modules WHERE object_id = "
                        "OBJECT_ID(N'silver.[order]')")[0][0]
            con.execute("DROP VIEW silver.[order]")
            code, said = tool("load")
            check("a broken step fails the load", code == 1 and "gold.fact_order" in said, said)
            last = ("SELECT step, status FROM ops.run_log WHERE run_id = (SELECT TOP 1 run_id "
                    "FROM ops.run_log WHERE step_no = 0 ORDER BY started_at DESC) AND "
                    "(step_no = 0 OR step LIKE 'gold.%') ORDER BY step_no")
            check("the failure is logged", rows(last) == [
                ("run", "failed"), ("gold.dim_customer", "ok"), ("gold.fact_order", "failed")],
                rows(last))
            con.execute(view)
            code, said = tool("load", "--restart")
            check("restart", code == 0 and rows(last) == [("run", "ok"), ("gold.fact_order", "ok")],
                  said + str(rows(last)))

            orders(11, 30)
            code, said = tool("load")
            check("an old fix waits", code == 0 and rows(amount) == [(10,)], said)
            code, said = tool("reload", "--from", "2025-06-01", "--to", "2025-06-01")
            check("date reload", code == 0 and rows(amount) == [(11,)], said)

            orders(11, -5)
            code, said = tool("load")
            check("a failed check fails the load", code == 1 and "amount_ok (1)" in said, said)
            orders(11, 30)

            write(V.project("tsql"))            # the same warehouse, now with is_deleted
            code, said = tool("deploy", "--yes")
            check("upgrade", code == 0 and "add column is_deleted" in said, said)
            code, said = tool("load")
            check("load after the upgrade", code == 0 and rows(
                "SELECT customer_id, CAST(is_deleted AS INT) FROM gold.dim_customer WHERE "
                "customer_id > 0 ORDER BY customer_id") == [(1, 0), (2, 0)], said)
            asked = V.project("tsql")
            asked.metrics, asked.questions = V.METRICS, V.QUESTIONS
            sheets = bundle_files(asked)
            got = [[float(x) for x in rows(q)[0]] for q in statements(sheets["metrics/metrics.sql"])]
            check("metrics", got == [[61.0], [3.0], [61 / 3], [2.0]], got)
            got = [(r[0], float(r[1]), float(r[2])) for q in
                   statements(sheets["metrics/questions.sql"]) for r in rows(q)]
            check("questions", got == [("Ann", 41.0, 20.5), ("Bob", 20.0, 20.0)], got)
            code, said = tool("status")
            check("status", code == 0 and "gold.fact_order" in said, said)

            # v0.12: data contracts
            from dwwizard.project import ContractSettings, SourcePromise, TablePromise

            def promised(on_break: str):
                p = V.project("tsql")
                p.contracts = ContractSettings(
                    on=True, refresh_hours=24, sources={"shop": SourcePromise(
                        owner="Shop team", on_break=on_break)},
                    promises={"shop.dbo.orders": TablePromise(allowed={"Status": ["ok"]})})
                return p
            write(promised("stop"))
            code, said = tool("deploy", "--yes")
            check("contract deploy", code == 0 and "contract version 1.0.0" in said, said)
            code, said = tool("load")
            check("contracts kept", code == 0 and "ok       contract shop" in said, said)
            con.execute("INSERT INTO bronze.shop__dbo__orders VALUES (4, 1, '20260302', 5, '?', "
                        "'2026-03-02')")
            code, said = tool("load")
            check("a broken promise stops the load", code == 1 and "Status is one of: ok (1 broken)"
                  in said and "Ask Shop team" in said and rows(
                      "SELECT COUNT(*) FROM gold.fact_order") == [(3,)], said)
            code, said = tool("contract")
            check("contract command", code == 1 and "BROKEN   shop" in said and "kept     crm" in
                  said, said)
            write(promised("warn"))
            tool("deploy", "--yes")
            code, said = tool("load")
            check("a warning lets the load go on", code == 0 and "WARNING contract shop" in said
                  and rows("SELECT COUNT(*) FROM gold.fact_order") == [(4,)], said)
            fewer = promised("warn")
            fewer.contracts.tables = ["gold.fact_order"]
            write(fewer)
            code, said = tool("deploy", "--yes")
            stopped = code == 1 and "table gold.dim_customer is gone" in said

            # v0.12: warehouse.py copies the sources itself, from a second database
            src = f"{db}_src"
            master.execute(drop.replace(db, src))
            master.execute(f"CREATE DATABASE [{src}]")
            other = connect(args.server, src, autocommit=True)
            other.execute("CREATE TABLE dbo.Customers (CustomerID INT, FullName VARCHAR(40)); "
                          "CREATE TABLE dbo.Orders (OrderID INT, CustomerID INT, OrderDate DATE, "
                          "Amount DECIMAL(10,2), Status VARCHAR(10), UpdatedAt DATETIME2); "
                          "INSERT INTO dbo.Customers VALUES (1, 'Ann'), (2, 'Bob'), (3, 'Cy'); "
                          "INSERT INTO dbo.Orders VALUES (7, 3, '20260304', 9.5, 'ok', "
                          "'2026-03-04'), (8, 3, NULL, NULL, NULL, '2026-03-05')")
            copied = V.project("tsql")
            copied.output.output, copied.checks = "sql", []
            write(copied)
            settings = root / "settings" / "dev.toml"
            text = settings.read_text(encoding="utf-8")
            settings.write_text(text + "".join(
                f'\n[source.{n}]\nserver = {json.dumps(args.server)}\ndatabase = "{src}"\n'
                'login = "windows"\ntrust_server_certificate = true\n' for n in ("shop", "crm")),
                encoding="utf-8")
            code, said_ = tool("deploy", "--yes")
            code, said_ = tool("check")
            check("the sources can be read", code == 0 and "ok       shop.Orders" in said_, said_)
            code, said_ = tool("load")
            check("the sources are copied", code == 0 and "crm.Customers: 3 rows" in said_ and rows(
                "SELECT order_id, CAST(amount AS FLOAT) FROM gold.fact_order WHERE order_id > 6 "
                "ORDER BY order_id") == [(7, 9.5), (8, None)], said_)
            other.execute("DELETE FROM dbo.Customers")
            code, said_ = tool("load")
            check("rows are counted in the source", rows(
                "SELECT source_rows FROM ops.source_rows WHERE bronze_table = "
                "'shop__dbo__orders'") == [(2,)], said_)
            check("an empty source never empties bronze", code == 1 and
                  "Bronze was left as it was" in said_, said_)
            other.close()
            if not args.keep:
                master.execute(drop.replace(db, src))
            check("deploy stops before it breaks the contract", stopped, said)
        except Exception as e:
            failures.append(f"v0.10: {type(e).__name__}: {str(e)[:400]}")
        finally:
            if con is not None:
                con.close()
            if not args.keep:
                master.execute(drop.replace(db, f"{db}_src"))
                master.execute(drop)
    print("v0.10 warehouse.py and v0.12 contracts on SQL Server:",
          "ok" if len(failures) == before else "see failures")


def run_shared(args, master, failures: list[str]) -> None:
    """v0.13: the customers of two systems as one dimension, from the start and in a warehouse
    that already runs, and the row counts of each load."""
    import os
    import subprocess
    import tempfile

    import shared_scenarios as S
    before = len(failures)
    db = f"{args.database}_shared"
    drop = (f"IF DB_ID(N'{db}') IS NOT NULL BEGIN ALTER DATABASE [{db}] SET SINGLE_USER "
            f"WITH ROLLBACK IMMEDIATE; DROP DATABASE [{db}]; END")
    for later in (False, True):
        master.execute(drop)
        master.execute(f"CREATE DATABASE [{db}]")
        con = None
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)

            def write(p) -> None:
                for path, text in bundle_files(p).items():
                    (root / path).parent.mkdir(parents=True, exist_ok=True)
                    (root / path).write_text(text, encoding="utf-8")
                (root / "settings" / "dev.toml").write_text(
                    f'[warehouse]\nserver = {json.dumps(args.server)}\ndatabase = "{db}"\n'
                    'login = "windows"\ntrust_server_certificate = true\n', encoding="utf-8")

            def tool(*words) -> tuple[int, str]:
                done = subprocess.run([sys.executable, "warehouse.py", *words, "--env", "dev"],
                                      cwd=root, capture_output=True, text=True, encoding="utf-8",
                                      env={**os.environ, "PYTHONIOENCODING": "utf-8"})
                return done.returncode, done.stdout + done.stderr

            def fill(p, samples) -> None:
                for s in build_design(p).silver:
                    con.execute(f"DELETE FROM bronze.[{s.bronze_name}]")
                load_bronze(con, build_design(p), samples)

            def ask(sql):
                return con.execute(sql).fetchall()
            try:
                con = connect(args.server, db, autocommit=True)
                if later:
                    failures += [f"v0.13 joined later: {x}" for x in S.join_later(
                        "tsql", write, tool, fill, ask)]
                    continue
                p = S.project("tsql")
                p.extracts = {"crm": "full", "erp": "full"}
                write(p)
                code, said = tool("deploy", "--yes")
                if code:
                    failures.append(f"v0.13 deploy: {said[-900:]}")
                    continue
                failures += [f"v0.13 {x}" for x in S.two_days(
                    lambda samples: fill(p, samples), lambda: tool("load"), ask)]
                code, said = tool("counts")
                if code or "erp.dbo.Clients" not in said:
                    failures.append(f"v0.13 counts: {said[-500:]}")
            except Exception as e:
                failures.append(f"v0.13: {type(e).__name__}: {str(e)[:400]}")
            finally:
                if con is not None:
                    con.close()
                if not args.keep:
                    master.execute(drop)
    print("v0.13 shared customers and row counts on SQL Server:",
          "ok" if len(failures) == before else "see failures")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="localhost")
    ap.add_argument("--database", default="dw_wizard_check")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--security", action="store_true", help="only privacy and access")
    args = ap.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9_]+", args.database):
        print("Database name must be letters, digits and underscores only")
        return 2
    db = args.database
    master = connect(args.server, "master", autocommit=True)
    if args.security:
        from live_security import run_security
        found: list[str] = []
        run_security(args, master, found)
        master.close()
        print("\n".join(["", "FAILURES:", *(f" - {f}" for f in found)]) if found
              else "\nSecurity check passed")
        return 1 if found else 0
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
        order = ["sql/00_schemas.sql", "sql/01_bronze_tables.sql",
                 "sql/01a_run_log.sql", "sql/02_silver_views.sql",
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
        run_v09(args, master, failures)
        run_v10(args, master, failures)
        run_shared(args, master, failures)
        from live_security import run_security
        run_security(args, master, failures)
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
