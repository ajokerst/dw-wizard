"""Runs generated dbt projects with real dbt (dbt-duckdb) and compares them with the SQL output.

    pip install dbt-duckdb
    python tests/live_dbt_check.py [--dbt path/to/dbt] [industry ...]

For each industry schema: three extracts with corrections, late members and deleted rows,
one `dbt run` after each. Facts must equal the ones the generated SQL loads produce from
the same extracts, with surrogate keys swapped for the natural keys behind them, and
dimensions must flag the same members is_deleted. The "filtered" cases also switch on filter
rules after the first load.
"""
import argparse
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
import duckdb  # noqa: E402

import industry as I  # noqa: E402
from dwwizard.output import bundle_files  # noqa: E402
from dwwizard.sample import load_bronze  # noqa: E402
from dwwizard.sqlgen import q, qt, schema_ddl  # noqa: E402
from test_deleted_rows import some_rules, step  # noqa: E402
from test_reload_matches_rebuild import fact_rows, type1  # noqa: E402


def check(name: str, grain: str, extract: str, dbt: str, filtered: bool = False) -> list[str]:
    tables = I.load(name)["tables"]
    sug = I.project(tables).suggestions
    rng = random.Random(f"dbt{name}{grain}{extract}")
    gone = {t.table for t in sug.tables
            if t.key not in {h.header for h in sug.header_lines}} if extract == "full" else set()
    kinds = {t.table: t.kind.value for t in sug.tables}
    rules = some_rules(tables, kinds, ("fact", "bridge", "dimension", "lookup"), rng) \
        if filtered else []
    rows = [I.random_rows(tables, rng)]
    for _ in range(2):
        rows.append(I.mutate(tables, rows[-1], rng, delete=gone))
    batches = [I.samples(tables, I.as_rows(r)) for r in rows]

    def make(on):
        p = type1(I.project(tables))
        p.rules = [r.model_copy(update={"enabled": on}) for r in rules]
        p.extracts = {"s": extract}
        p.grain_choices = {h.line: grain for h in sug.header_lines}
        p.output.output, p.output.project_name = "dbt", "wh"
        return p
    sql = duckdb.connect()
    out = Path(tempfile.mkdtemp(prefix="dww_dbt_"))
    proj, db = out / "dbt" / "wh", out / "wh.duckdb"
    proj.mkdir(parents=True)
    (proj / "profiles.yml").write_text(
        f"wh:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: {db}\n")
    bad = []
    for i, b in enumerate(batches, start=1):
        d = step(sql, make(i > 1), b)
        for path, text in bundle_files(make(i > 1)).items():
            f = out / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
        con = duckdb.connect(str(db))
        for s in schema_ddl("duckdb"):
            con.execute(s)
        if i == 1:
            load_bronze(con, d, {}, [], [])
        for s in d.silver:
            con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
        load_bronze(con, d, b, [], [])
        con.close()
        r = subprocess.run([dbt, "run", "--profiles-dir", str(proj), "--project-dir", str(proj)],
                           capture_output=True, text=True,
                           env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})
        if r.returncode:
            return [f"dbt run {i} failed: {r.stdout[-1500:]}"]
    con = duckdb.connect(str(db))
    for g in d.gold:
        if not g.is_dim and g.grain and fact_rows(d, con, g) != fact_rows(d, sql, g):
            bad.append(f"{g.name} differs from the SQL output")
        if g.is_dim and any(c.role == "deleted" for c in g.columns):
            query = (f"SELECT DISTINCT {', '.join(q(k) for k in g.natural_key)}, is_deleted "
                     f"FROM gold.{g.name}")
            if sorted(con.execute(query).fetchall(), key=str) != \
                    sorted(sql.execute(query).fetchall(), key=str):
                bad.append(f"{g.name} flags differ from the SQL output")
    return bad


def contracts(dbt: str) -> list[str]:
    """The data contracts, through warehouse.py and `dbt build`: a broken promise must stop the
    models behind it (or only be reported), and gold keeps what it had."""
    import test_contracts as C
    import test_warehouse_tool as W
    os.environ["PATH"] = f"{Path(dbt).resolve().parent}{os.pathsep}{os.environ['PATH']}"
    bad = []
    for on_break in ("stop", "warn"):
        folder = Path(tempfile.mkdtemp(prefix="dww_dbt_contract_"))
        p = C.project("duckdb", "dbt", on_break)
        p.checks = []
        code, said = C.deploy(folder, p)
        if code:
            return [said]
        (folder / "dbt" / "dw_wizard" / "profiles.yml").write_text(
            f"dw_wizard:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
            f"      path: {folder / 'dev.duckdb'}\n")
        W.fill(folder)
        code, said = W.tool(folder, "load", "--env", "dev")
        if code or len(W.ask(folder, "SELECT * FROM gold.fact_order")) != 3:
            return [f"good load ({on_break}): {said[-2500:]}"]
        W.fill(folder, W.ORDERS + [(4, 1, "2026-03-02", 5, "??", "2026-03-02")])
        code, said = W.tool(folder, "load", "--env", "dev")
        rows = len(W.ask(folder, "SELECT * FROM gold.fact_order"))
        if (bool(code), rows) != ((True, 3) if on_break == "stop" else (False, 4)):
            bad.append(f"{on_break}: code {code}, {rows} orders in gold: {said[-2500:]}")
        if on_break == "warn" and "WARNING contract_shop__dbo__orders" not in said:
            bad.append(f"the warning was not reported: {said[-1500:]}")
        code, said = W.tool(folder, "contract", "--env", "dev")
        if bool(code) != (on_break == "stop"):
            bad.append(f"contract command ({on_break}): code {code}: {said[-1500:]}")
    return bad


def shared(dbt: str) -> list[str]:
    """One customer dimension from two systems, two days, with warehouse.py and real dbt."""
    import duckdb

    import shared_scenarios as S
    import test_warehouse_tool as W
    from dwwizard.design import build_design
    os.environ["PATH"] = f"{Path(dbt).resolve().parent}{os.pathsep}{os.environ['PATH']}"
    folder = Path(tempfile.mkdtemp(prefix="dww_dbt_shared_"))
    p = S.project()
    p.output.output, p.extracts = "dbt", {"crm": "full", "erp": "full"}
    W.write(folder, p)
    (folder / "settings" / "dev.toml").write_text(W.SETTINGS)
    code, said = W.tool(folder, "deploy", "--env", "dev", "--yes")
    if code:
        return [said]
    (folder / "dbt" / "dw_wizard" / "profiles.yml").write_text(
        f"dw_wizard:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {folder / 'dev.duckdb'}\n")

    def fill(samples):
        with duckdb.connect(str(folder / "dev.duckdb")) as con:
            for s in build_design(p).silver:
                con.execute(f"DROP TABLE bronze.{s.bronze_name}")
            load_bronze(con, build_design(p), samples, [], [])
    return S.two_days(fill, lambda: W.tool(folder, "load", "--env", "dev"),
                      lambda sql: W.ask(folder, sql))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dbt", default="dbt")
    ap.add_argument("names", nargs="*", default=I.NAMES)
    a = ap.parse_args()
    problems = contracts(a.dbt)
    failed = int(bool(problems))
    print("data contracts", "ok" if not problems else "\n".join(problems), flush=True)
    problems = shared(a.dbt)
    failed += bool(problems)
    print("shared customers", "ok" if not problems else "\n".join(problems), flush=True)
    for n in a.names or I.NAMES:
        has_lines = bool(I.project(I.load(n)["tables"]).suggestions.header_lines)
        for gr, ex, fl in [("line", "full", False), ("line", "changes", False),
                           ("line", "full", True), ("line", "changes", True)] + (
                [("allocate", "full", False), ("header", "full", False),
                 ("allocate", "full", True), ("header", "changes", True)] if has_lines else []):
            problems = check(n, gr, ex, a.dbt, fl)
            failed += bool(problems)
            print(f"{n:14} {gr:9} {ex:8} {'filtered' if fl else '':8}",
                  "ok" if not problems else problems, flush=True)
    print("DBT CHECK", "FAILED" if failed else "PASSED")
    sys.exit(1 if failed else 0)
