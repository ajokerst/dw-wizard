"""Step 5: load sample rows and test the design in DuckDB.

Where sample rows come from depends on the source:
  live database  first N rows per table, read-only (N from config.toml)
  CSV schema     the user uploads one sample CSV per table
  API / JSON     the payload pasted in step 1 is flattened into rows

The test builds bronze, silver and gold in an in-memory DuckDB with the same
SQL the DuckDB target gets, runs the gold load twice (the second run must
change nothing), then reports row counts, type problems, duplicates, orphan
keys, unknown-member rows and data quality results.
"""
from __future__ import annotations

import csv
import dataclasses
import datetime as dt
import decimal
import io
import re
import time
from typing import Any, Optional

import duckdb
from pydantic import BaseModel, Field
from sqlglot import exp

from . import security
from . import dq, second_load
from .config import date_years, sample_rows
from .design import Design, render_type
from .ingest.db_metadata import ConnectionRequest, SourceKind, _connect
from .naming import standardize, standardize_table
from .project import Project
from .second_load import SecondExample, SecondTable
from .sqlgen import (create_table, dim_date_load, finalize,
                     gold_ddl, gold_loads, q, qt, schema_ddl, silver_select, silver_views)


class SampleTable(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    origin: str = "upload"          # live | upload | json | demo


Samples = dict[str, SampleTable]    # keyed by source.schema.table (lowercase)


# ---------------------------------------------------------------- loading samples
def _plain(v: Any) -> Any:
    if hasattr(v, "read"):          # Oracle CLOB / BLOB
        v = v.read()
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, decimal.Decimal):
        return str(v)
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat(sep=" ") if isinstance(v, dt.datetime) else v.isoformat()
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    return str(v)


def _select_top(kind: SourceKind, schema: str, table: str, n: int) -> str:
    dialect = {SourceKind.SQLSERVER: "tsql", SourceKind.FABRIC: "tsql",
               SourceKind.POSTGRES: "postgres", SourceKind.DUCKDB: "duckdb",
               SourceKind.ORACLE: "oracle", SourceKind.MYSQL: "mysql",
               SourceKind.MARIADB: "mysql", SourceKind.SNOWFLAKE: "snowflake"}[kind]
    tbl = exp.table_(table, db=schema, quoted=True)
    return exp.select("*").from_(tbl).limit(n).sql(dialect=dialect)


def pull_live(req: ConnectionRequest, tables: list[tuple[str, str]], n: Optional[int] = None,
              connection: Any = None) -> dict[str, SampleTable]:
    """First N rows of each (schema, table). Only SELECT statements are run.

    Postgres sessions are set read-only; DuckDB files open read-only; SQL Server
    and Fabric connections ask for ApplicationIntent=ReadOnly.
    """
    limit = sample_rows(n)
    if connection is None and req.kind in (SourceKind.SQLSERVER, SourceKind.FABRIC):
        import pyodbc
        from .ingest.db_metadata import odbc_connection_string
        connection = pyodbc.connect(odbc_connection_string(req) + "ApplicationIntent=ReadOnly;",
                                    timeout=30, readonly=True)
        own = True
    else:
        own = connection is None
        connection = connection or _connect(req)
    if req.kind == SourceKind.POSTGRES and hasattr(connection, "read_only"):
        connection.read_only = True
    out: dict[str, SampleTable] = {}
    try:
        for schema, table in tables:
            cur = connection.cursor()
            cur.execute(_select_top(req.kind, schema, table, limit))
            cols = [d[0] for d in cur.description]
            rows = [[_plain(v) for v in r] for r in cur.fetchall()]
            out[f"{req.source_name}.{schema}.{table}".lower()] = SampleTable(
                columns=cols, rows=rows, origin="live")
    finally:
        if own:
            connection.close()
    return out


def parse_sample_csv(text: str, max_rows: Optional[int] = None) -> SampleTable:
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
    header = next(reader, None)
    if not header:
        raise ValueError("Sample CSV has no header row")
    limit = max_rows or sample_rows(10 ** 9)
    rows = []
    for i, r in enumerate(reader):
        if i >= limit:
            break
        rows.append([None if v == "" else v for v in r] + [None] * (len(header) - len(r)))
    return SampleTable(columns=[h.strip() for h in header], rows=rows, origin="upload")


def json_rows(root_name: str, payload: Any, source: str = "api") -> dict[str, SampleTable]:
    """Flatten a JSON sample exactly the way ingest.json_source builds the tables."""
    if isinstance(payload, dict):
        lists = [v for v in payload.values() if isinstance(v, list) and v
                 and isinstance(v[0], dict)]
        records = lists[0] if len(payload) <= 3 and len(lists) == 1 else [payload]
    elif isinstance(payload, list):
        records = payload
    else:
        raise ValueError("JSON must be an object or a list of objects")
    tables: dict[str, list[dict]] = {}
    counters: dict[str, int] = {}
    natural_id: set[str] = set()        # tables whose records carry their own "id"
    parents: set[str] = set()           # tables that child tables point at

    def walk(name: str, obj: dict, prefix: str, row: dict, kids: list) -> None:
        for key, val in obj.items():
            if isinstance(val, dict):
                walk(name, val, prefix + key + "_", row, kids)
            elif isinstance(val, list):
                kids.append((f"{name}_{standardize_table(key)}", val))
            else:
                row[standardize(prefix + key)] = val

    def add(name: str, recs: list, parent: Optional[tuple[str, Any]]) -> None:
        for rec in recs:
            if not isinstance(rec, dict):
                rec = {"value": rec}
            row: dict = {}
            kids: list = []
            if parent:
                row[parent[0]] = parent[1]
            walk(name, rec, "", row, kids)
            if "id" in row:
                natural_id.add(name)
            else:
                counters[name] = counters.get(name, 0) + 1
                row["id"] = counters[name]
            tables.setdefault(name, []).append(row)
            for child, child_recs in kids:
                parents.add(name)
                add(child, child_recs, (f"{standardize_table(name)}_id", row["id"]))

    add(standardize(root_name), records, None)
    for name, rows in tables.items():   # surrogate ids only where the schema has them
        if name not in parents and name not in natural_id:
            for r in rows:
                r.pop("id", None)
    out = {}
    for name, rows in tables.items():
        cols = list(dict.fromkeys(k for r in rows for k in r))
        out[f"{source}.api.{name}".lower()] = SampleTable(
            columns=cols, rows=[[_plain(r.get(c)) for c in cols] for r in rows], origin="json")
    return out


# ---------------------------------------------------------------- the test
class StepResult(BaseModel):
    label: str
    ok: bool
    rows: Optional[int] = None
    seconds: float = 0
    error: Optional[str] = None


class TableReport(BaseModel):
    layer: str
    name: str
    rows: int = 0
    notes: list[str] = Field(default_factory=list)
    preview_columns: list[str] = Field(default_factory=list)
    preview: list[list[Any]] = Field(default_factory=list)


class CheckResult(BaseModel):
    id: str
    table: str
    kind: str
    severity: str
    description: str
    failures: Optional[int] = None
    passed: bool = False
    error: Optional[str] = None


class TestReport(BaseModel):
    ok: bool
    summary: list[str]
    steps: list[StepResult]
    tables: list[TableReport]
    checks: list[CheckResult] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    rerun_changes: dict[str, int] = Field(default_factory=dict)
    sample_values: dict[str, list[str]] = Field(default_factory=dict)
    date_min: Optional[str] = None       # earliest date seen in the samples (YYYY-MM-DD)
    date_max: Optional[str] = None
    batch2_changes: dict[str, int] = Field(default_factory=dict)
    second: list[SecondTable] = Field(default_factory=list)          # per gold table
    second_examples: list[SecondExample] = Field(default_factory=list)


_DATE_HEAD = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def sample_date_bounds(samples: Samples) -> tuple[Optional[str], Optional[str]]:
    """Earliest and latest calendar date found in sample values, for dim_date range."""
    lo: Optional[str] = None
    hi: Optional[str] = None
    for t in samples.values():
        for row in t.rows:
            for v in row:
                if not isinstance(v, str):
                    continue
                m = _DATE_HEAD.match(v.strip())
                if not m or not (1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31):
                    continue
                day = m.group(0)
                lo = day if lo is None or day < lo else lo
                hi = day if hi is None or day > hi else hi
    return lo, hi


def _run(con, label: str, sql: str, steps: list[StepResult]) -> bool:
    t0 = time.perf_counter()
    try:
        con.execute(sql)
        steps.append(StepResult(label=label, ok=True, seconds=round(time.perf_counter() - t0, 3)))
        return True
    except Exception as e:  # report every failing statement, keep going
        steps.append(StepResult(label=label, ok=False, error=f"{type(e).__name__}: {e}"[:600],
                                seconds=round(time.perf_counter() - t0, 3)))
        return False


def _count(con, table: str) -> int:
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except Exception:
        return 0


def _load_one(con, s, sample, issues: list[str], steps: list[StepResult],
              prefix: str = "") -> int:
    """Insert one sample table into its bronze table with TRY_CAST, counting bad values."""
    index = {c.lower(): i for i, c in enumerate(sample.columns)}
    std_index = {standardize(c): i for i, c in enumerate(sample.columns)}
    picks, missing = [], []
    for name, _, _ in s.bronze_columns:
        i = index.get(name.lower(), std_index.get(standardize(name)))
        picks.append(i)
        if i is None:
            missing.append(name)
    if missing:
        issues.append(f"{prefix}{s.key}: sample has no column {', '.join(missing)} "
                      "(loaded as empty)")
    extra = [c for c in sample.columns if c.lower() not in
             {n.lower() for n, _, _ in s.bronze_columns}
             and standardize(c) not in {standardize(n) for n, _, _ in s.bronze_columns}]
    if extra:
        issues.append(f"{prefix}{s.key}: sample columns not in the schema ignored: "
                      f"{', '.join(extra)}")
    raw = f'"raw_{s.bronze_name}"'
    con.execute(f"CREATE OR REPLACE TEMP TABLE {raw} "
                f"({', '.join(f'c{i} VARCHAR' for i in range(len(picks)))})")
    rows = [[None if i is None or i >= len(r) or r[i] is None else str(r[i]) for i in picks]
            for r in sample.rows]
    if rows:
        con.executemany(f"INSERT INTO {raw} VALUES ({', '.join('?' for _ in picks)})", rows)
    casts, bad = [], []
    for i, (name, ctype, _) in enumerate(s.bronze_columns):
        t = render_type(ctype, "duckdb")
        src = f"c{i}"
        if ctype.base == "boolean":
            src = (f"CASE UPPER(TRIM(c{i})) WHEN 'Y' THEN 'true' WHEN 'YES' THEN 'true' "
                   f"WHEN 'N' THEN 'false' WHEN 'NO' THEN 'false' ELSE c{i} END")
        casts.append(f"TRY_CAST({src} AS {t})")
        bad.append(f"SUM(CASE WHEN c{i} IS NOT NULL AND TRY_CAST({src} AS {t}) IS NULL "
                   f"THEN 1 ELSE 0 END)")
    counts = con.execute(f"SELECT {', '.join(bad)} FROM {raw}").fetchone() if bad else []
    for (name, ctype, _), n in zip(s.bronze_columns, counts):
        if n:
            issues.append(f"{prefix}bronze.{s.bronze_name}.{name}: {n} value(s) are not valid "
                          f"{ctype} and were loaded as empty")
    _run(con, f"{prefix}load bronze.{s.bronze_name}",
         f"INSERT INTO {qt('bronze', s.bronze_name)} SELECT {', '.join(casts)} FROM {raw}",
         steps)
    return len(rows)


def load_bronze(con, d: Design, samples: Samples, issues: list[str],
                steps: list[StepResult]) -> dict[str, int]:
    """Create bronze tables and load sample rows with TRY_CAST, counting bad values."""
    loaded: dict[str, int] = {}
    for s in d.silver:
        ddl = create_table("bronze", s.bronze_name, [(n, t, True) for n, t, _ in s.bronze_columns],
                           "duckdb")
        _run(con, f"create bronze.{s.bronze_name}", ddl, steps)
        sample = samples.get(s.key)
        if sample is None:
            issues.append(f"{s.key}: no sample rows; its silver and gold tables will be empty")
            loaded[s.key] = 0
            continue
        loaded[s.key] = _load_one(con, s, sample, issues, steps)
    return loaded


def _grain_check(con, d: Design, g, full: str, sil: str, rep, issues: list[str]) -> None:
    """Is the fact grain really one row per key on the sample? Folded headers: do all
    lines find their header?"""
    if g.grain and rep.rows:
        cols = ", ".join(q(k) for k in g.grain)
        dupes = con.execute(f"SELECT COUNT(*) FROM (SELECT {cols} FROM {full} GROUP BY {cols} "
                            "HAVING COUNT(*) > 1) AS x").fetchone()[0]
        label = f"grain ({', '.join(g.grain)})"
        if dupes:
            why = " (a header key repeats in the source, so its lines were copied)" \
                if any(j.alias == "h" for j in g.joins) else ""
            msg = f"{label} is not unique: {dupes} value(s) appear more than once{why}"
            rep.notes.append(msg)
            issues.append(f"gold.{g.name}: {msg}")
        else:
            rep.notes.append(f"{label} is unique in the sample")
    elif not g.grain and rep.rows:
        rep.notes.append("no grain set: pick one in step 2 (Edit model)")
    for j in g.joins:
        if j.alias != "h":
            continue
        on = " AND ".join(f'"h".{q(a)} = "s".{q(b)}' for a, b in j.on)
        filled = " AND ".join(f'"s".{q(b)} IS NOT NULL' for _, b in j.on)
        n = con.execute(f'SELECT COUNT(*) FROM {sil} AS "s" LEFT JOIN {qt("silver", j.silver)} '
                        f'AS "h" ON {on} WHERE {filled} AND "h".{q(j.on[0][0])} IS NULL'
                        ).fetchone()[0]
        if n:
            head = f"{n} line(s) have no {j.silver} header in the sample; "
            if not any(lk.src == "h" for lk in g.links):
                msg = head + "their header columns are empty"
            elif d.unknown_member:
                msg = head + "their header dimensions use the unknown member"
            else:
                msg = head + "they are left out of gold (no unknown member)"
            rep.notes.append(msg)
            issues.append(f"gold.{g.name}: {msg}")


def _allocation_check(con, g, full: str, sil: str, rep, issues: list[str]) -> None:
    """Allocated header amounts: headers with no lines have nowhere to go, and the shares
    of the others should add back up to the header amounts."""
    h = next((j for j in g.joins if j.alias == "h"), None)
    if not g.allocated or h is None:
        return
    pk, fk = h.on[0]
    hv = qt("silver", h.silver)
    has_lines = f'EXISTS (SELECT 1 FROM {sil} AS "s" WHERE "s".{q(fk)} = "h".{q(pk)})'
    n = con.execute(f'SELECT COUNT(*) FROM {hv} AS "h" WHERE NOT {has_lines}').fetchone()[0]
    if n:
        msg = (f"{n} {h.silver} row(s) have no lines, so their "
               f"{', '.join(g.allocated.values())} is not in the line fact")
        rep.notes.append(msg)
        issues.append(f"gold.{g.name}: {msg}")
    for col, hcol in g.allocated.items():
        want, got = con.execute(
            f'SELECT (SELECT SUM(CAST("h".{q(hcol)} AS DOUBLE)) FROM {hv} AS "h" WHERE '
            f'{has_lines}), (SELECT SUM(CAST({q(col)} AS DOUBLE)) FROM {full})').fetchone()
        if want is None:
            continue
        if got is not None and abs(want - got) <= _allocation_tolerance(0.000001, rep.rows):
            rep.notes.append(f"{col} adds back up to {h.silver} {hcol} ({got:,.2f})")
        else:
            msg = f"{col} totals {got or 0:,.2f} but {h.silver} {hcol} totals {want:,.2f}"
            rep.notes.append(msg)
            issues.append(f"gold.{g.name}: {msg}")


def _bridge_check(con, g, full: str, rep, issues: list[str]) -> None:
    """Bridge weighting factors must add up to 1 within each group."""
    w = next((c.name for c in g.columns if c.name.lower().startswith("weighting_factor")), None)
    if g.kind != "bridge" or not w or not g.bridge_group or not rep.rows:
        return
    grp = ", ".join(q(c) for c in g.bridge_group)
    bad = con.execute(f"SELECT COUNT(*) FROM (SELECT {grp} FROM {full} GROUP BY {grp} "
                      f"HAVING ABS(SUM(CAST({q(w)} AS DOUBLE)) - 1) > 0.0001 "
                      f"AND SUM(CAST({q(w)} AS DOUBLE)) <> 0) AS x").fetchone()[0]
    if bad:
        msg = f"{w} does not add up to 1 in {bad} group(s) of {', '.join(g.bridge_group)}"
        rep.notes.append(msg)
        issues.append(f"gold.{g.name}: {msg}")
    else:
        rep.notes.append(f"{w} adds up to 1 in every {', '.join(g.bridge_group)} group")
        most = con.execute(f"SELECT MAX(n) FROM (SELECT COUNT(*) AS n FROM {full} GROUP BY {grp}) "
                           "AS x").fetchone()[0]
        if most == 1 and rep.rows > 1:
            rep.notes.append(f"every {', '.join(g.bridge_group)} has one row in the sample, so "
                             "all weights are 1: check the group column if that is not expected")


def _allocation_tolerance(cents: float, rows: int) -> float:
    """Shares are kept to 6 decimals, so the drift is at most half a millionth per row."""
    return max(0.005, cents * rows)


def gold_snapshot(con, d: Design) -> dict[str, int]:
    out = {g.name: _count(con, qt("gold", g.name)) for g in d.gold}
    for g in d.gold:
        if g.history:
            out[g.history] = _count(con, qt("gold", g.history))
    return out


def _load_second(con, s, sample, issues: list[str], steps: list[StepResult]) -> None:
    """Put one table of the second load in bronze, the way its source loads.

    Full copy: bronze is replaced. Changes only: rows that differ are added to what bronze
    holds, as an incremental copy does, and silver keeps the newest copy of each key. With no
    last-changed value to tell copies apart, the row in the second load replaces the old one.
    """
    bronze = qt("bronze", s.bronze_name)
    changes = s.extract == "changes"
    keys = [c.bronze for c in s.columns if c.name in s.natural_key and c.bronze]
    latest = next((c.bronze for c in s.columns if c.name == s.order_by and c.bronze), None)
    if latest and not con.execute(f"SELECT COUNT({q(latest)}) FROM {bronze}").fetchone()[0]:
        latest = None
    if changes:
        con.execute(f"CREATE OR REPLACE TEMP TABLE kept AS SELECT * FROM {bronze}")
    _run(con, f"second load: clear bronze.{s.bronze_name}", f"DELETE FROM {bronze}", steps)
    _load_one(con, s, sample, issues, steps, prefix="second load: ")
    if not changes:
        return
    if keys and not latest:
        on = " AND ".join(f'n.{q(k)} = kept.{q(k)}' for k in keys)
        _run(con, f"second load: keep unchanged rows of bronze.{s.bronze_name}",
             f"INSERT INTO {bronze} SELECT * FROM kept WHERE NOT EXISTS "
             f"(SELECT 1 FROM {bronze} AS n WHERE {on})", steps)
        return
    con.execute(f"CREATE OR REPLACE TEMP TABLE batch AS SELECT * FROM {bronze} "
                "EXCEPT SELECT * FROM kept")
    con.execute(f"DELETE FROM {bronze}")
    _run(con, f"second load: add changed rows to bronze.{s.bronze_name}",
         f"INSERT INTO {bronze} SELECT * FROM kept UNION ALL SELECT * FROM batch", steps)
    if keys and s.dedupe:
        on = " AND ".join(f'n.{q(k)} = o.{q(k)}' for k in keys)
        stale = con.execute(f"SELECT COUNT(*) FROM batch AS n WHERE EXISTS (SELECT 1 FROM kept "
                            f"AS o WHERE {on} AND (n.{q(latest)} IS NULL OR "
                            f"o.{q(latest)} >= n.{q(latest)}))").fetchone()[0]
        if stale:
            issues.append(f"second load: {stale} changed row(s) of {s.table} have a {latest} no "
                          "newer than the copy already loaded, so silver may keep the old copy")


def run_test(p: Project, d: Design, samples: Samples, checks=None,
             samples2: Optional[Samples] = None) -> TestReport:
    """The design is tested on DuckDB whatever the target: same logic, DuckDB syntax.

    samples2 is a second load of the tables it names (see _load_second), so SCD history and
    changed rows show up in the report.
    """
    d = dataclasses.replace(d, target="duckdb", warnings=list(d.warnings))
    samples = security.strip_samples(d.removed, samples)
    samples2 = security.strip_samples(d.removed, samples2) if samples2 else samples2
    # No file or network access: a project file cannot make the test read this computer.
    con = duckdb.connect(":memory:", config={"enable_external_access": False})
    steps: list[StepResult] = []
    issues: list[str] = list(d.warnings)
    tables: list[TableReport] = []
    date_min, date_max = sample_date_bounds(samples)
    if samples2:
        date_min, date_max = sample_date_bounds({**samples, **{f"2 {k}": v for k, v in samples2.items()}})

    for stmt in schema_ddl("duckdb"):
        _run(con, "create schema", stmt.rstrip(";"), steps)
    loaded = load_bronze(con, d, samples, issues, steps)

    views, problems = silver_views(d, p)
    issues += problems
    for v in views:
        _run(con, f"create {v.label}", f"CREATE OR REPLACE VIEW {qt('silver', v.label[7:])} AS "
             f"{finalize(v.sql, 'duckdb', pretty=False)}", steps)
    for name, ddl in gold_ddl(d):
        _run(con, f"create gold.{name}", ddl, steps)
    if d.date_dim:
        dy0, dy1 = date_years(date_min, date_max)
        _run(con, "load gold.dim_date", dim_date_load("duckdb", dy0, dy1), steps)

    def load_all(tag: str) -> None:
        for g, stmts in gold_loads(d):
            for s in stmts:
                _run(con, f"{tag}{s.label}", finalize(s.sql, "duckdb", pretty=False), steps)

    load_all("")
    first = gold_snapshot(con, d)
    load_all("re-run: ")
    second = gold_snapshot(con, d)
    rerun = {k: second[k] - first[k] for k in first if second[k] != first[k]}
    if rerun:
        issues.append("Re-running the load added rows (it should change nothing): " +
                      ", ".join(f"{k} +{v}" for k, v in rerun.items()))

    # ---- optional second batch of changed rows
    batch2: dict[str, int] = {}
    updated2: dict[str, int] = {}
    changed2: list[SecondTable] = []
    examples: list[SecondExample] = []
    if samples2:
        for key, sample in samples2.items():
            s = next((x for x in d.silver if x.key == key), None)
            if s is None:
                issues.append(f"second load: {key} is not in the schema; ignored")
                continue
            _load_second(con, s, sample, issues, steps)
        second_load.keep(con, d)
        before2 = gold_snapshot(con, d)
        load_all("second load: ")
        after2 = gold_snapshot(con, d)
        batch2 = {k: after2[k] - before2[k] for k in after2 if after2[k] != before2[k]}
        changed2, examples = second_load.compare(con, d)
        facts = {g.name for g in d.gold if not g.is_dim and g.grain}
        updated2 = {t.table: t.updated for t in changed2 if t.table in facts and t.updated}

    # ---- per-table numbers
    for s in d.silver:
        n_bronze = _count(con, qt("bronze", s.bronze_name))
        rep = TableReport(layer="bronze", name=f"bronze.{s.bronze_name}", rows=n_bronze)
        tables.append(rep)
        n_silver = _count(con, qt("silver", s.name))
        srep = TableReport(layer="silver", name=f"silver.{s.name}", rows=n_silver)
        undeduped = dataclasses.replace(s, dedupe=False)
        raw_sql, _ = silver_select(undeduped, p.rules)
        try:
            raw_sql = finalize(raw_sql, "duckdb", pretty=False)
            after_rules = con.execute(f"SELECT COUNT(*) FROM ({raw_sql}) AS x").fetchone()[0]
            if after_rules < n_bronze:
                srep.notes.append(f"{n_bronze - after_rules} row(s) removed by filter rules")
            if s.natural_key:
                keys = ", ".join(q(k) for k in s.natural_key)
                dupes = con.execute(
                    f"SELECT COALESCE(SUM(n - 1), 0) FROM (SELECT COUNT(*) AS n FROM ({raw_sql}) "
                    f"AS x GROUP BY {keys} HAVING COUNT(*) > 1) AS y").fetchone()[0]
                if dupes:
                    srep.notes.append(f"{dupes} duplicate row(s) on {', '.join(s.natural_key)}"
                                      + (" dropped (one kept per key)" if s.dedupe else
                                         " (grain violation)"))
                    issues.append(f"silver.{s.name}: {dupes} duplicate natural key row(s)")
        except Exception as e:
            srep.notes.append(f"could not inspect: {e}")
        tables.append(srep)

    sample_values: dict[str, list[str]] = {}
    for g in d.gold:
        full = qt("gold", g.name)
        rep = TableReport(layer="gold", name=f"gold.{g.name}", rows=_count(con, full))
        try:
            res = con.execute(f"SELECT * FROM {full} LIMIT 8")
            rep.preview_columns = [c[0] for c in res.description]
            rep.preview = [[_plain(v) for v in r] for r in res.fetchall()]
        except Exception:
            pass
        sil = qt("silver", g.silver)
        if g.is_dim:
            if g.natural_key:
                src_nk = [lbl for _, lbl in g.junk_cols] or g.natural_key   # junk: labels
                cond = " OR ".join(f"{q(k)} IS NULL" for k in src_nk)
                n_null = con.execute(f"SELECT COUNT(*) FROM {sil} WHERE {cond}").fetchone()[0]
                if n_null:
                    msg = f"{n_null} row(s) with an empty natural key are skipped in gold loads"
                    rep.notes.append(msg)
                    issues.append(f"gold.{g.name}: {msg}")
            if d.unknown_member:
                rep.notes.append("includes 1 unknown-member row")
            if g.scd_type in (2, 6) and rep.rows:
                hist = con.execute(f"SELECT COUNT(*) FROM {full} WHERE \"is_current\" = FALSE")\
                    .fetchone()[0]
                if hist:
                    rep.notes.append(f"{hist} closed history version(s)")
            if g.kind == "lookup" and g.natural_key and rep.rows:
                vals = con.execute(f"SELECT DISTINCT CAST({q(g.natural_key[0])} AS VARCHAR) "
                                   f"FROM {full} WHERE {q(g.natural_key[0])} IS NOT NULL "
                                   "LIMIT 501").fetchall()
                vals = [v[0] for v in vals if v[0] not in ("-1",)]
                if 0 < len(vals) <= 500:
                    sample_values[f"gold.{g.name}.{g.natural_key[0]}"] = vals
        else:
            for lk in g.links:
                if not d.unknown_member or not rep.rows:
                    continue
                n = con.execute(
                    f"SELECT COUNT(*) FROM {full} AS f INNER JOIN {qt('gold', lk.dim)} AS d "
                    f"ON d.{q(lk.dim_sk)} = f.{q(lk.key_col)} WHERE d.{q(lk.dim_nk)} = "
                    f"{lk.unknown_value}").fetchone()[0]
                if n:
                    rep.notes.append(f"{n} row(s) have no match in {lk.dim} "
                                     f"({lk.key_col} -> unknown member)")
                    issues.append(f"gold.{g.name}: {n} orphan {lk.own_col or lk.silver_col} value(s) "
                                  f"mapped to the unknown {lk.dim}")
            for col, key in g.date_keys if rep.rows else []:
                n = con.execute(f"SELECT COUNT(*) FROM {full} WHERE {q(key)} = -1").fetchone()[0]
                if n:
                    rep.notes.append(f"{n} row(s) with empty {col} ({key} = -1)")
            src_grain = [k for k in g.grain if k not in g.grain_expr]
            if src_grain:
                cond = " OR ".join(f"{q(k)} IS NULL" for k in src_grain)
                n_null = con.execute(f"SELECT COUNT(*) FROM {sil} WHERE {cond}").fetchone()[0]
                if n_null:
                    msg = f"{n_null} row(s) with an empty grain are skipped in gold loads"
                    rep.notes.append(msg)
                    issues.append(f"gold.{g.name}: {msg}")
            _grain_check(con, d, g, full, sil, rep, issues)
            _allocation_check(con, g, full, sil, rep, issues)
            _bridge_check(con, g, full, rep, issues)
            if not d.unknown_member:
                scope = (" WHERE " + " AND ".join(f"{q(k)} IS NOT NULL" for k in src_grain)
                         if src_grain else "")
                eligible = con.execute(f"SELECT COUNT(*) FROM {sil}{scope}").fetchone()[0]
                dropped = eligible - rep.rows
                if dropped > 0:
                    msg = (f"{dropped} row(s) with no matching dimension were dropped "
                           "(unknown member is off)")
                    rep.notes.append(msg)
                    issues.append(f"gold.{g.name}: {msg}")
        tables.append(rep)
        if g.history:
            tables.append(TableReport(layer="gold", name=f"gold.{g.history}",
                                      rows=_count(con, qt("gold", g.history))))
    if d.date_dim:
        tables.append(TableReport(layer="gold", name="gold.dim_date",
                                  rows=_count(con, qt("gold", "dim_date"))))

    # ---- data quality
    check_list = checks if checks is not None else (p.checks or dq.suggest_checks(
        d, sample_values, dq.ages(p)))
    check_list, problems = dq.validate_checks(check_list, d)
    issues += problems
    results: list[CheckResult] = []
    for c in check_list:
        if not c.enabled:
            continue
        r = CheckResult(id=c.id, table=c.table, kind=c.kind, severity=c.severity,
                        description=dq.describe(c))
        try:
            sql = finalize(f"SELECT COUNT(*) FROM ({dq.failing_rows_sql(c, d)}) AS f", "duckdb",
                           pretty=False)
            r.failures = con.execute(sql).fetchone()[0]
            r.passed = r.failures == 0
        except Exception as e:
            r.error = f"{type(e).__name__}: {e}"[:400]
        results.append(r)

    if any(t.origin == "live" for t in samples.values()) and \
            any("orphan" in i for i in issues):
        issues.append("Samples are the first N rows of each table, pulled separately, so some "
                      "orphans can simply be rows outside the sample. Check them in the source "
                      "before treating them as data problems.")
    failed_steps = [s for s in steps if not s.ok]
    errors = [r for r in results if not r.passed and r.severity == "error"]
    summary = [
        f"{len(d.silver)} source table(s), {sum(loaded.values())} sample row(s) loaded",
        f"{len([s for s in steps if s.ok])} of {len(steps)} SQL steps ran"
        + (f"; {len(failed_steps)} failed" if failed_steps else ""),
        "Re-run changed nothing" if not rerun else "Re-run changed data",
        f"{len([r for r in results if r.passed])} of {len(results)} checks passed"
        + (f"; {len(errors)} error-level failure(s)" if errors else ""),
    ]
    if samples2:
        changed = ", ".join(f"{k} {v:+d}" for k, v in batch2.items())
        summary.append(f"Second load: {len(samples2)} table(s) loaded; " +
                       (f"gold rows changed: {changed}" if batch2 else
                        "no gold rows added or removed"))
        if updated2:
            summary.append("Second load corrected rows already loaded: " +
                           ", ".join(f"{k} {v}" for k, v in updated2.items()))
    con.close()
    return TestReport(ok=not failed_steps and not rerun and not errors, summary=summary,
                      steps=steps, tables=tables, checks=results, issues=issues,
                      rerun_changes=rerun, sample_values=sample_values,
                      date_min=date_min, date_max=date_max, batch2_changes=batch2,
                      second=changed2, second_examples=examples)
