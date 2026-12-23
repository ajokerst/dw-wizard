"""Runs generated dbt projects with real dbt (dbt-duckdb) and compares them with the SQL output.

    pip install dbt-duckdb
    python tests/live_dbt_check.py [--dbt path/to/dbt] [industry ...]

For each industry schema: three extracts with corrections, late members and deleted rows,
one `dbt build` after each. Facts must equal the ones the generated SQL loads produce from
the same extracts, with surrogate keys swapped for the natural keys behind them.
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
from dwwizard.sqlgen import qt, schema_ddl  # noqa: E402
from test_reload_matches_rebuild import fact_rows, type1, warehouse  # noqa: E402


def check(name: str, grain: str, extract: str, dbt: str) -> list[str]:
    tables = I.load(name)["tables"]
    sug = I.project(tables).suggestions
    rng = random.Random(f"dbt{name}{grain}{extract}")
    gone = {t.table for t in sug.tables if t.kind.value in ("fact", "bridge")
            and t.key not in {h.header for h in sug.header_lines}} if extract == "full" else set()
    rows = [I.random_rows(tables, rng)]
    for _ in range(2):
        rows.append(I.mutate(tables, rows[-1], rng, delete=gone))
    batches = [I.samples(tables, I.as_rows(r)) for r in rows]

    def make():
        p = type1(I.project(tables))
        p.extracts = {"s": extract}
        p.grain_choices = {h.line: grain for h in sug.header_lines}
        p.output.output, p.output.project_name = "dbt", "wh"
        return p
    d, sql = warehouse(make(), *batches)
    out = Path(tempfile.mkdtemp(prefix="dww_dbt_"))
    for path, text in bundle_files(make()).items():
        f = out / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    proj, db = out / "dbt" / "wh", out / "wh.duckdb"
    (proj / "profiles.yml").write_text(
        f"wh:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: {db}\n")
    bad = []
    for i, b in enumerate(batches, start=1):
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
    return bad


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dbt", default="dbt")
    ap.add_argument("names", nargs="*", default=I.NAMES)
    a = ap.parse_args()
    failed = 0
    for n in a.names or I.NAMES:
        has_lines = bool(I.project(I.load(n)["tables"]).suggestions.header_lines)
        for gr, ex in [("line", "full"), ("line", "changes")] + (
                [("allocate", "full"), ("header", "full")] if has_lines else []):
            problems = check(n, gr, ex, a.dbt)
            failed += bool(problems)
            print(f"{n:14} {gr:9} {ex:8}", "ok" if not problems else problems, flush=True)
    print("DBT CHECK", "FAILED" if failed else "PASSED")
    sys.exit(1 if failed else 0)
