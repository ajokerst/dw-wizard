"""Data contracts: what each source promises the warehouse, and what the warehouse promises the
people who use it. Written in the Open Data Contract Standard (ODCS, bitol.io), so other tools
can read them.

- Source contracts are checked on bronze before gold is loaded. A broken promise stops the load
  or is only reported, as chosen per source. Bronze holds real rows, so nothing here ever leaves
  the warehouse except column names and counts.
- The warehouse contract is compared with the one people were last given. warehouse.py deploy
  does the same against the warehouse itself and stops before a promise is broken.
"""
from __future__ import annotations

import ast
import datetime as dt
import re
from typing import Any

import yaml

from .design import CType, Design, STable, render_type
from .dq import describe as describe_check
from .dq import failing_rows_sql
from .project import Check, Project, SourcePromise, TablePromise
from .sqlgen import DATE_COLUMNS, bronze_value, create_table, finalize, lit, q, qt, qtable

ODCS = "v3.1.0"             # 3.2.0 is out; 3.1.0 is what most tools read, and it is valid in both
SCRIPT = "sql/04a_source_contracts.sql"
LOG = [("run_id", CType("varchar", length=200), False),
       ("contract", CType("varchar", length=200), False),
       ("table_name", CType("varchar", length=300), False),
       ("promise", CType("varchar", length=500), False), ("broken", CType("bigint"), False),
       ("on_break", CType("varchar", length=10), False), ("checked_at", CType("datetime"), False)]
PROMISED = [("item_kind", CType("varchar", length=20), False),
            ("item", CType("varchar", length=400), False),
            ("definition", CType("varchar", length=2000), True),
            ("contract_version", CType("varchar", length=20), False),
            ("deployed_at", CType("datetime"), False)]
LOGICAL = {"varchar": "string", "int": "integer", "bigint": "integer", "smallint": "integer",
           "decimal": "number", "float": "number", "boolean": "boolean", "date": "date",
           "datetime": "timestamp", "time": "time", "binary": "string"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "source"


def source_slugs(d: Design) -> dict[str, str]:
    """{source: name that is safe in SQL and in a file name}, never the same twice."""
    out: dict[str, str] = {}
    for name in sorted({s.source for s in d.silver}):
        slug, n = _slug(name)[:60], 2
        while slug in out.values():
            slug, n = f"{_slug(name)[:60]}_{n}", n + 1
        out[name] = slug
    return out


# ---------------------------------------------------------------- what a source promises
def _bronze_key(s: STable) -> list[str]:
    cols = [s.col(k) for k in s.natural_key]
    return [c.bronze for c in cols] if cols and all(c and c.bronze for c in cols) else []


def _newest(s: STable):
    """The last-changed column, when it is a date or time."""
    c = s.col(s.order_by) if s.order_by else None
    return c if c and c.bronze and c.ctype.base in ("date", "datetime") else None


def suggested_never_empty(s: STable, d: Design) -> list[str]:
    """The key, and the links to other tables that the source itself declares required."""
    needed = {n for n, _, nullable in s.bronze_columns if not nullable}
    links = {lk.silver_col for g in d.gold if g.silver == s.name for lk in g.links}
    linked = {c.bronze for c in s.columns if c.name in links and c.bronze}
    key = _bronze_key(s)
    return [n for n, _, _ in s.bronze_columns if n in key or (n in linked and n in needed)
            or (n in needed and len(needed) < len(s.bronze_columns))]


def never_empty(s: STable, d: Design, t: TablePromise) -> list[str]:
    have = [n for n, _, _ in s.bronze_columns]
    if t.never_empty is None:
        return suggested_never_empty(s, d)
    return [n for n in have if n in t.never_empty]


def _rows(s: STable, p: Project) -> str:
    """The rows a promise is about: the newest copy of each row. An old bad copy that the source
    has corrected since must not stop the load for ever."""
    table = qt("bronze", s.bronze_name)
    key = _bronze_key(s)
    if not (s.extract == "changes" and s.dedupe and key):
        return table
    newest = _newest(s)
    at = s.col(s.order_by) if s.order_by else None
    first = [f'CASE WHEN "b".{q(at.bronze)} IS NULL THEN 1 ELSE 0 END',
             f'"b".{q(at.bronze)} DESC'] if at and at.bronze else []
    rest = [f'"b".{q(c.bronze)} DESC' for c in s.columns
            if c.bronze and c.bronze not in key and c is not at]
    order = ", ".join(first + rest) or ", ".join(f'"b".{q(k)}' for k in key)
    where = ""
    days = getattr(p.facts.get(s.key), "compare_days", None)
    if days and newest:         # a table too big to read whole on every load
        # Counted back from the newest row, not from today: a source that is behind still counts.
        col = q(newest.bronze)
        where = (f' WHERE "b".{col} >= (SELECT __ADDDAYS(MAX("m".{col}), -{int(days)}) FROM '
                 f'{table} AS "m") OR "b".{col} IS NULL')
    return (f'(SELECT * FROM (SELECT "b".*, ROW_NUMBER() OVER (PARTITION BY '
            f'{", ".join(f"""{chr(34)}b{chr(34)}.{q(k)}""" for k in key)} ORDER BY {order}) '
            f'AS "dw_row_num" FROM {table} AS "b"{where}) AS "n" WHERE "n"."dw_row_num" = 1)')


def _fits(value: str, ct: CType) -> bool:
    """Could the column hold this value? One that cannot would fail the load with a conversion
    error instead of a broken promise."""
    v = value.strip()
    try:
        if ct.base in ("int", "bigint", "smallint"):
            int(v)
        elif ct.is_numeric:
            float(v)
        elif ct.base in ("date", "datetime"):
            dt.datetime.fromisoformat(v)
        elif ct.base == "time":
            dt.time.fromisoformat(v)
        elif ct.base == "boolean":
            return v.lower() in ("true", "false", "1", "0")
        return ct.base != "binary"
    except ValueError:
        return False


def misfits(s: STable, t: TablePromise) -> list[str]:
    """Allowed values that are left out because the column cannot hold them, as sentences."""
    types = {n: s.casts.get(n, ct) for n, ct, _ in s.bronze_columns}
    return [f"{n} holds {LOGICAL.get(types[n].base, 'text')} values, so this is left out: "
            f"{', '.join(bad)}" for n, values in t.allowed.items() if n in types
            and (bad := [v for v in values if not _fits(v, types[n])])]


def table_promises(s: STable, d: Design, p: Project) -> list[dict]:
    """[{promise, kind, column(s), sql}] where sql is one number: 0 means kept. `sql` is an
    aggregate over the table's rows ("r"): the newest copy of each, or every row in bronze when
    `whole` is true. With `query` it is a query of its own."""
    c = p.contracts
    t = c.promises.get(s.key) or TablePromise()
    src = c.sources.get(s.source) or SourcePromise()
    types = {n: ct for n, ct, _ in s.bronze_columns}
    text_blank = (p.sources[s.source].kind if s.source in p.sources else "csv") != "db"
    out: list[dict] = []

    def add(kind: str, promise: str, sql: str, columns: list[str] = [], query=False, **more):
        out.append({"kind": kind, "promise": promise, "columns": list(columns), "sql": sql,
                    "query": query, **more})
    if t.min_rows:
        add("rows", f"has at least {t.min_rows:,} row{'s' if t.min_rows != 1 else ''}",
            f"CASE WHEN COUNT(*) < {int(t.min_rows)} THEN 1 ELSE 0 END", min=t.min_rows,
            whole=True)
    for n in never_empty(s, d, t):
        empty = f'"r".{q(n)} IS NULL'
        if text_blank and types[n].base == "varchar":
            empty = f"({empty} OR TRIM(\"r\".{q(n)}) = '')"
        add("never_empty", f"{n} is never empty",
            f"COALESCE(SUM(CASE WHEN {empty} THEN 1 ELSE 0 END), 0)", [n])
    key = _bronze_key(s)
    if t.unique and key and s.extract == "full":
        cols = ", ".join(q(k) for k in key)
        filled = " AND ".join(f"{q(k)} IS NOT NULL" for k in key)
        add("unique", f"{' + '.join(key)} appears once",
            f"SELECT COUNT(*) AS \"n\" FROM (SELECT {cols} FROM {qt('bronze', s.bronze_name)} "
            f"WHERE {filled} GROUP BY {cols} HAVING COUNT(*) > 1) AS \"u\"", key, query=True)
    for n in s.casts:
        if n not in types:
            continue
        ref = f'"r".{q(n)}'
        filled = f"TRIM({ref}) <> ''" if types[n].base == "varchar" else f"{ref} IS NOT NULL"
        add("type", f"{n} always fits {s.casts[n]}",
            f"COALESCE(SUM(CASE WHEN {filled} AND {bronze_value(s, n, 'r')} IS NULL THEN 1 "
            f"ELSE 0 END), 0)", [n])
    for n, values in t.allowed.items():
        if n not in types or not values:
            continue
        ct = s.casts.get(n, types[n])
        values = [v for v in values if _fits(v, ct)]
        if not values:
            continue
        shown = ", ".join(values[:8]) + (", ..." if len(values) > 8 else "")
        blank = f" AND TRIM(\"r\".{q(n)}) <> ''" if text_blank and types[n].base == "varchar" \
            else ""
        add("allowed", f"{n} is one of: {shown}",
            f"COALESCE(SUM(CASE WHEN \"r\".{q(n)} IS NOT NULL{blank} AND {bronze_value(s, n, 'r')} "
            f"NOT IN ({', '.join(lit(v, ct) for v in values)}) THEN 1 ELSE 0 END), 0)", [n],
            values=values)
    newest = _newest(s)
    # Only tables facts are made from: a list of status codes may stay the same for years.
    feeds = {v for g in d.gold if not g.is_dim for v in [g.silver, *(j.silver for j in g.joins)]}
    if src.max_age_days and newest and (s.name in feeds or not any(
            x.name in feeds for x in d.silver if x.source == s.source)):
        value = f"MAX({bronze_value(s, newest.bronze, 'r')})"
        days = src.max_age_days
        add("fresh", f"the newest {newest.bronze} is at most {days} day{'s' * (days != 1)} old",
            f"CASE WHEN {value} < __DAYSAGO({days}) THEN 1 ELSE 0 END", [newest.bronze], days=days,
            whole=True)
    return out


def table_check(s: STable, d: Design, p: Project) -> str:
    """One query over one bronze table (DuckDB syntax): table_name, promise, broken, one row per
    broken promise. No row: every promise was kept."""
    promises = table_promises(s, d, p)
    if not promises:
        return ""
    parts = []
    name = f"{s.schema_name}.{s.table}"[:300]
    for whole in (True, False):
        inner = [(i, x) for i, x in enumerate(promises)
                 if not x["query"] and bool(x.get("whole")) is whole]
        if not inner:
            continue
        numbers = ", ".join(f'{x["sql"]} AS "p{i}"' for i, x in inner)
        which = " UNION ALL ".join(f'SELECT {i} AS "no"' for i, _ in inner)
        text = " ".join(f"WHEN {i} THEN {lit(x['promise'][:500])}" for i, x in inner)
        value = " ".join(f'WHEN {i} THEN "c"."p{i}"' for i, _ in inner)
        rows = qt("bronze", s.bronze_name) if whole else _rows(s, p)
        parts.append(f'SELECT CASE "k"."no" {text} END AS "promise", CASE "k"."no" {value} END '
                     f'AS "broken" FROM (SELECT {numbers} FROM {rows} AS "r") AS "c" '
                     f'CROSS JOIN ({which}) AS "k"')
    for x in promises:
        if x["query"]:
            parts.append(f'SELECT {lit(x["promise"][:500])} AS "promise", "one"."n" AS "broken" '
                         f'FROM ({x["sql"]}) AS "one"')
    return (f'SELECT {lit(name)} AS "table_name", "a"."promise", "a"."broken" FROM '
            f'({" UNION ALL ".join(parts)}) AS "a" WHERE "a"."broken" > 0')


def who(p: Project, source: str) -> str:
    c = p.contracts.sources.get(source) or SourcePromise()
    return " ".join(x for x in (c.owner, f"({c.contact})" if c.contact and c.owner else c.contact)
                    if x)


def source_checks(d: Design, p: Project) -> list[dict]:
    """One entry per source that promises something: the queries, in DuckDB syntax."""
    if not p.contracts.on:
        return []
    out = []
    for source, slug in source_slugs(d).items():
        found = [(s, x) for s in d.silver if s.source == source and (x := table_check(s, d, p))]
        if found:
            c = p.contracts.sources.get(source) or SourcePromise()
            out.append({"source": source, "slug": slug, "on_break": c.on_break,
                        "who": who(p, source), "queries": found})
    return out


# ---------------------------------------------------------------- running the source contracts
def sql_script(d: Design, p: Project) -> str:
    """The log table and one procedure per source (SQL Server and Fabric)."""
    t, found = d.target, source_checks(d, p)
    if not found:
        return ""
    parts = [create_table("ops", "contract_log", LOG, t).rstrip().rstrip(";") + ";"]
    if t in ("tsql", "fabric"):
        for c in found:
            name = lit(c["source"][:200])
            body = []
            for s, sql in c["queries"]:
                query = finalize(
                    f'SELECT "w"."table_name", "w"."promise", "w"."broken" FROM ({sql}) AS "w"', t)
                query = query.replace("SELECT\n", f"SELECT\n  @run_id, {name}, "
                                      f"{lit(c['on_break'])}, SYSUTCDATETIME(),\n", 1)
                body.append(f"-- {s.schema_name}.{s.table}\nINSERT INTO ops.contract_log (run_id, "
                            f"contract, on_break, checked_at, table_name, promise, broken)\n"
                            f"{query};")
            inner = "\n\n".join(body).replace("\n", "\n    ")
            parts.append(
                f"CREATE OR ALTER PROCEDURE {qtable('ops', 'check_contract_' + c['slug'], t)}\n"
                f"    @run_id VARCHAR(200) = 'by hand',\n"
                f"    @quiet INT = 0                      -- 1: only fill ops.contract_log\nAS\nBEGIN\n    SET NOCOUNT ON;\n"
                f"    DELETE FROM ops.contract_log WHERE run_id = @run_id AND contract = {name};\n\n"
                f"    {inner}\n\n"
                f"    -- Nothing below: every promise was kept.\n"
                f"    IF @quiet = 0\n"
                f"    SELECT table_name, promise, broken, on_break FROM ops.contract_log\n"
                f"    WHERE run_id = @run_id AND contract = {name} ORDER BY table_name, promise;"
                f"\nEND;")
    return ("\nGO\n\n" if t in ("tsql", "fabric") else "\n\n").join(parts)


def load_steps(d: Design, p: Project) -> list[dict]:
    """What gold.load_all runs first: {label, name, call, on_break, who} per source."""
    return [{"label": f"contract {c['source']}"[:200], "source": c["source"][:200],
             "call": f"EXEC {qtable('ops', 'check_contract_' + c['slug'], d.target)} "
                     f"@run_id = @run_id;", "on_break": c["on_break"], "who": c["who"]}
            for c in source_checks(d, p)]


def duckdb_steps(d: Design, p: Project) -> list[dict]:
    return [{"name": f"contract {c['source']}", "contract": c["source"], "table": None,
             "reload": False, "on_break": c["on_break"], "who": c["who"],
             "sql": [finalize(sql, "duckdb") for _, sql in c["queries"]]}
            for c in source_checks(d, p)]


SPARK = '''

def check_contracts():
    """Broken promises go to ops.contract_log and ops.run_log. "stop" fails the run here, so
    gold keeps what it had."""
    spark.sql(CONTRACT_LOG)
    stop = []
    for no, c in enumerate(CONTRACTS, 9002):
        sql("DELETE FROM `ops`.`contract_log` WHERE run_id = :run_id AND contract = :contract",
            run_id=RUN_ID, contract=c["source"])
        found = [row for query in c["checks"] for row in spark.sql(query).collect()]
        for row in found:
            sql("INSERT INTO `ops`.`contract_log` (run_id, contract, table_name, promise, broken, "
                "on_break, checked_at) VALUES (:run_id, :contract, :table_name, :promise, :broken, "
                ":on_break, CURRENT_TIMESTAMP())", run_id=RUN_ID, contract=c["source"],
                table_name=row["table_name"], promise=row["promise"], broken=int(row["broken"]),
                on_break=c["on_break"])
        text = "Broken promises: " + "; ".join(
            f"{r['table_name']}: {r['promise']} ({r['broken']} broken)" for r in found)[:1500] + (
            f". Ask {c['who']}." if c["who"] else ".") if found else None
        failed = bool(found) and c["on_break"] == "stop"
        log_row(no, "contract " + c["source"], "failed" if failed else "warning" if found
                else "ok", message=text)
        print("broken" if found else "kept", "contract", c["source"], text or "")
        if failed:
            stop.append(f"{c['source']}. {text}")
        elif found:
            alert(f"{c['source']}. {text}", "Data contract broken, load went on", always=True)
    if stop:
        raise ValueError(" ".join(stop))


guard("source contracts", check_contracts)
'''


def spark_cell(d: Design, p: Project) -> str:
    """The notebook cell that checks the source contracts, "" without contracts."""
    from .spark_run import py_sql
    found = source_checks(d, p)
    if not found:
        return ""
    rows = "".join(
        f"    {{'source': {c['source']!r}, 'on_break': {c['on_break']!r}, 'who': {c['who']!r}, "
        "'checks': [\n" + "".join(f"{py_sql(finalize(sql, 'spark'))},\n" for _, sql in
                                  c["queries"]) + "    ]},\n" for c in found)
    return ("# Source contracts: is bronze what each source promised?\n"
            f"CONTRACT_LOG = {py_sql(create_table('ops', 'contract_log', LOG, 'spark'))}\n"
            f"CONTRACTS = [\n{rows}]\n" + SPARK)


def dbt_tests(d: Design, p: Project, table) -> dict[str, tuple[str, str]]:
    """{file name: (severity, DuckDB-syntax SQL)}: singular tests on the bronze sources."""
    out = {}
    for c in source_checks(d, p):
        for s, sql in c["queries"]:
            name = re.sub(r"\W", "_", s.bronze_name.lower())
            out[f"contract_{name}.sql"] = (
                "error" if c["on_break"] == "stop" else "warn",
                sql.replace(qt("bronze", s.bronze_name), table("bronze", s.bronze_name)))
    return out


# ---------------------------------------------------------------- what the warehouse promises
def _tool_function(name: str):
    """A function out of warehouse.py. The zip gets that file as it is and it must not import
    this package, so the one copy of the comparison lives there."""
    from .ops import TOOL
    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    space: dict[str, Any] = {"re": re}
    body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in
            ("wider_type", "contract_changes", "next_version")]
    exec(compile(ast.Module(body=body, type_ignores=[]), str(TOOL), "exec"), space)
    return space[name]


def changes(old: list, new: list) -> tuple[list[str], list[str]]:
    """(changes that break what people were promised, changes that do not)."""
    return _tool_function("contract_changes")(old, new)


def promised_tables(d: Design, p: Project) -> list:
    """Gold tables in the contract, facts first."""
    pick = p.contracts.tables
    every = [g for g in d.gold if pick is None or f"gold.{g.name}" in pick]
    return sorted(every, key=lambda g: (g.is_dim, g.kind == "bridge"))


def _promised_columns(g) -> list:
    return [c for c in g.columns if c.role not in ("audit", "deleted", "outrigger")]


def grain_text(g) -> str:
    if g.is_dim:
        key = ", ".join(g.natural_key)
        return f"One row per {key}" + (" and version" if g.scd_type in (2, 6) else "")
    return f"One row per {', '.join(g.grain)}" if g.grain else "One row per source row"


def items(d: Design, p: Project) -> list[list[str]]:
    """The warehouse contract as flat rows [kind, item, definition], easy to store and compare."""
    out = []
    for g in promised_tables(d, p):
        out.append(["table", f"gold.{g.name}", grain_text(g)])
        for c in _promised_columns(g):
            out.append(["column", f"gold.{g.name}.{c.name}", render_type(c.ctype, d.target)
                        + ("" if c.nullable else ", never empty")])
    if d.date_dim and p.contracts.tables is None or "gold.dim_date" in (p.contracts.tables or []):
        out.append(["table", "gold.dim_date", "One row per day"])
        out += [["column", f"gold.dim_date.{n}", render_type(ct, d.target)
                 + ("" if nullable else ", never empty")] for n, ct, nullable in DATE_COLUMNS]
    from . import metrics
    names = {t[1].split(".")[1] for t in out if t[0] == "table"}
    for m in p.metrics:
        if not m.enabled:
            continue
        got = metrics.resolve(m, d, p)
        if got.problems or not {x.table for x in got.leaves()} <= names:
            continue
        out.append(["metric", m.name, metrics.sentence(m, d, p)[:2000]])
    if p.contracts.refresh_hours:
        out.append(["refresh", "gold", f"every {p.contracts.refresh_hours} hours"])
    return out


def version(d: Design, p: Project, now: list | None = None) -> dict:
    """The version this contract should carry, and what changed since the published one."""
    now = items(d, p) if now is None else now
    last = p.contracts.published
    if last is None:
        return {"version": "1.0.0", "published": None, "breaking": [], "safe": []}
    breaking, safe = changes(last.items, now)
    return {"version": _tool_function("next_version")(last.version, breaking, safe),
            "published": last.version, "breaking": breaking, "safe": safe}


# ---------------------------------------------------------------- ODCS files
def _id(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-").lower() or "contract"


def _prop(name: str, ct: CType, target: str | None, physical: str = "") -> dict:
    out: dict[str, Any] = {"name": name, "logicalType": LOGICAL.get(ct.base, "string"),
                           "physicalType": physical or render_type(ct, target or "tsql")}
    if ct.base == "varchar" and ct.length:
        out["logicalTypeOptions"] = {"maxLength": ct.length}
    return out


def _team(owner: str, contact: str) -> dict:
    team: dict[str, Any] = {}
    if owner:
        team["team"] = {"name": owner}
    if contact:
        kind = "email" if "@" in contact else "other"
        team["support"] = [{"channel": contact, "tool": kind, "scope": "issues",
                            **({"url": f"mailto:{contact}"} if kind == "email" else {})}]
    return team


class _Yaml(yaml.SafeDumper):
    """SQL stays readable: text of more than one line is written as a block."""


_Yaml.add_representer(str, lambda dumper, x: dumper.represent_scalar(
    "tag:yaml.org,2002:str", x, style="|" if "\n" in x else None))


def _dump(doc: dict, head: str) -> str:
    text = yaml.dump(doc, sort_keys=False, allow_unicode=True, width=100,
                     default_flow_style=False, Dumper=_Yaml)
    return "".join(f"# {line}\n" for line in head.splitlines()) + text


def source_contract(d: Design, p: Project, source: str) -> dict:
    c = p.contracts.sources.get(source) or SourcePromise()
    raw = {f"{t.source}.{t.schema_name}.{t.name}".lower(): t for t in p.schema_.tables}
    schema, sla = [], []
    for s in d.silver:
        if s.source != source:
            continue
        promises = table_promises(s, d, p)
        required = {n for x in promises if x["kind"] == "never_empty" for n in x["columns"]}
        key = _bronze_key(s)
        table = raw.get(s.key)
        source_types = {x.name: x.source_type or x.data_type for x in table.columns} \
            if table else {}
        props = []
        for n, ct, _ in s.bronze_columns:
            x = _prop(n, s.casts.get(n, ct), None, source_types.get(n, ""))
            if n in key:
                x |= {"primaryKey": True, "primaryKeyPosition": key.index(n) + 1}
            if n in required:
                x["required"] = True
            quality = []
            for pr in promises:
                if pr["columns"] != [n]:
                    continue
                if pr["kind"] == "never_empty":
                    quality.append({"metric": "nullValues", "mustBe": 0,
                                    "description": pr["promise"]})
                elif pr["kind"] == "allowed":
                    quality.append({"metric": "invalidValues", "mustBe": 0, "arguments": {
                        "validValues": list(pr["values"])}, "description": pr["promise"]})
                elif pr["kind"] == "unique":
                    quality.append({"metric": "duplicateValues", "mustBe": 0,
                                    "description": pr["promise"]})
            if quality:
                x["quality"] = quality
            props.append(x)
        obj: dict[str, Any] = {"name": s.table, "physicalName": f"{s.schema_name}.{s.table}",
                               "physicalType": "table", "properties": props}
        quality = []
        for pr in promises:
            if pr["kind"] == "rows":
                quality.append({"metric": "rowCount", "mustBeGreaterOrEqualTo": pr["min"],
                                "description": pr["promise"]})
            elif pr["kind"] == "unique" and len(pr["columns"]) > 1:
                quality.append({"metric": "duplicateValues", "mustBe": 0, "arguments": {
                    "properties": pr["columns"]}, "description": pr["promise"]})
            elif pr["kind"] == "fresh":
                sla.append({"property": "latency", "value": pr["days"], "unit": "d",
                            "element": f"{s.table}.{pr['columns'][0]}",
                            "description": pr["promise"]})
        if quality:
            obj["quality"] = quality
        schema.append(obj)
    doc = {"apiVersion": ODCS, "kind": "DataContract", "id": _id(f"{p.name}-source-{source}"),
           "name": f"{source} for {p.name}", "version": "1.0.0", "status": "active",
           "description": {"purpose": f"What {source} promises the {p.name} warehouse. Checked on "
                                      "every load, before the gold tables are touched."},
           **_team(c.owner, c.contact), "schema": schema}
    if sla:
        doc["slaProperties"] = sla
    doc["customProperties"] = [{"property": "onBreak", "value": c.on_break, "description":
                                "stop: gold is not loaded. warn: the load goes on and says so."}]
    return doc


def _check_quality(c: Check, d: Design) -> tuple[str | None, dict]:
    """(column or None for the table, ODCS quality rule)."""
    base = {"description": describe_check(c), "severity": c.severity}
    one = c.columns[0] if len(c.columns) == 1 else None
    if c.kind == "not_null" and one:
        return one, {"metric": "nullValues", "mustBe": 0, **base}
    if c.kind == "unique":
        return one, {"metric": "duplicateValues", "mustBe": 0, **(
            {} if one else {"arguments": {"properties": list(c.columns)}}), **base}
    if c.kind == "accepted_values" and one:
        return one, {"metric": "invalidValues", "mustBe": 0,
                     "arguments": {"validValues": list(c.values)}, **base}
    sql = finalize(f'SELECT COUNT(*) AS "failures" FROM ({failing_rows_sql(c, d)}) AS "f"',
                   d.target)
    return one, {"type": "sql", "query": sql, "mustBe": 0, **base}


def warehouse_contract(d: Design, p: Project, checks: list[Check]) -> dict:
    c = p.contracts
    tables = promised_tables(d, p)
    names = {g.name for g in tables}
    personal = {(x.table.lower(), x.column) for x in p.security.columns if x.action == "keep"}
    by_silver = {s.name: s for s in d.views}
    rules: dict[str, dict[str | None, list[dict]]] = {}
    for k in checks:
        if k.enabled and k.table.startswith("gold."):
            column, rule = _check_quality(k, d)
            rules.setdefault(k.table[5:], {}).setdefault(column, []).append(rule)
    schema = []
    for g in tables:
        s = by_silver.get(g.silver)
        links = {lk.key_col: lk for lk in g.links}
        props = []
        mine = rules.get(g.name, {})
        for col in _promised_columns(g):
            x = _prop(col.name, col.ctype, d.target)
            if col.name == g.sk:
                x |= {"primaryKey": True, "primaryKeyPosition": 1}
            if not col.nullable:
                x["required"] = True
            lk = links.get(col.name)
            if lk and lk.dim in names:
                dim = next(t for t in tables if t.name == lk.dim)
                if dim.sk:
                    x["relationships"] = [{"to": f"{lk.dim}.{dim.sk}"}]
            origin = s.col(col.silver) if s and col.silver else None
            if origin and origin.bronze and (s.key, origin.bronze) in personal:
                x["classification"] = "personal"
            if mine.get(col.name):
                x["quality"] = mine[col.name]
            props.append(x)
        obj = {"name": g.name, "physicalName": f"gold.{g.name}", "physicalType": "table",
               "dataGranularityDescription": grain_text(g), "properties": props}
        if mine.get(None):
            obj["quality"] = mine[None]
        schema.append(obj)
    listed = items(d, p)
    if ["table", "gold.dim_date", "One row per day"] in listed:
        schema.append({"name": "dim_date", "physicalName": "gold.dim_date",
                       "physicalType": "table", "dataGranularityDescription": "One row per day",
                       "properties": [_prop(n, ct, d.target) | (
                           {"primaryKey": True, "primaryKeyPosition": 1} if n == "date_key" else {})
                           | ({} if nullable else {"required": True})
                           for n, ct, nullable in DATE_COLUMNS]})
    doc: dict[str, Any] = {
        "apiVersion": ODCS, "kind": "DataContract", "id": _id(f"{p.name}-warehouse"),
        "name": f"{p.name} warehouse", "version": version(d, p, listed)["version"],
        "status": "active", "description": {
            "purpose": c.purpose or f"Reporting tables of the {p.name} warehouse (schema gold).",
            "usage": "Read the gold tables only. Bronze and silver can change without notice."},
        **_team(c.owner, c.contact)}
    if p.security.roles:
        doc["roles"] = [{"role": r.name, "access": "read"} for r in p.security.roles]
    doc["schema"] = schema
    if c.refresh_hours:
        doc["slaProperties"] = [{"property": "frequency", "value": c.refresh_hours, "unit": "h",
                                 "description": f"A good load at least every {c.refresh_hours} "
                                                "hours"}]
    found = [x for x in listed if x[0] == "metric"]
    if found:
        doc["customProperties"] = [{"property": "metrics", "value": [
            {"name": n, "definition": text} for _, n, text in found],
            "description": "Changing what one of these means is a breaking change."}]
    return doc


def doc_lines(d: Design, p: Project) -> list[str]:
    """The contracts section of docs/design.md."""
    if not p.contracts.on:
        return []
    out = ["", "## Data contracts", "", "What each source promises. Checked on every load, before "
           "gold is touched.", "", "| Source | Ask | If a promise breaks | Promises |",
           "|---|---|---|---|"]
    for c in source_checks(d, p):
        n = sum(len(table_promises(s, d, p)) for s, _ in c["queries"])
        out.append(f"| {c['source']} | {c['who'] or '-'} | "
                   f"{'the load stops' if c['on_break'] == 'stop' else 'it is reported'} | {n} |")
    v = version(d, p)
    out += ["", f"What the warehouse promises: version {v['version']}, "
                f"{len(promised_tables(d, p))} tables, in contracts/warehouse.odcs.yaml."]
    return out


README = """# Data contracts

A contract says what the data will look like, who answers for it, and what happens when it does
not. The files follow the Open Data Contract Standard (ODCS {odcs}, https://bitol.io), so data
catalogs and contract tools can read them.

## What the sources promise you

{sources}

They are checked on every load, after bronze is filled and before gold is touched.{how}

## What the warehouse promises others

`warehouse.odcs.yaml`: the tables, columns, rules and metrics people can build on. Give this file
to anyone who builds reports.

{deploy}
## Versions

- Something people use goes away or changes meaning: the first number goes up (1.4.0 to 2.0.0).
- Something is added: the second number goes up (1.4.0 to 1.5.0).

The wizard works the number out for you in step 6c. Press **Publish** there when you give people
a new version.
"""


def files(d: Design, p: Project, checks: list[Check]) -> dict[str, str]:
    if not p.contracts.on:
        return {}
    from .pipelines import run_log
    out, lines = {}, []
    slugs = source_slugs(d)
    for source, slug in slugs.items():
        c = p.contracts.sources.get(source) or SourcePromise()
        path = f"contracts/sources/{slug}.odcs.yaml"
        out[path] = _dump(source_contract(d, p, source),
                          f"What {source} promises. Made by DW Wizard on "
                          f"{dt.date.today().isoformat()}; change it in step 6c.")
        ask = who(p, source)
        lines.append(f"- `sources/{slug}.odcs.yaml`: {source}. If a promise breaks, "
                     + ("the load stops and gold keeps yesterday's data."
                        if c.on_break == "stop" else "the load goes on and it is reported.")
                     + (f" Ask: {ask}." if ask else ""))
    out["contracts/warehouse.odcs.yaml"] = _dump(
        warehouse_contract(d, p, checks), "What this warehouse promises the people who use it. "
        f"Made by DW Wizard on {dt.date.today().isoformat()}; change it in step 6c.")
    on, dbt = run_log(d.target), p.output.output == "dbt"
    how = ("\ndbt runs them as tests on the bronze sources; `dbt build` skips the models behind a "
           "failed one." if dbt else "\nThe results are in `ops.contract_log`, and a broken promise "
           "shows in the run log.\n\nCheck them at any time without loading:\n\n```\n"
           "python warehouse.py contract --env dev\n```" if on else
           "\nThe load notebook does it in its first step.")
    deploy = ("`python warehouse.py deploy` compares it with what this warehouse promised before. "
              "If something people use would go away, it stops and lists it first.\n"
              if on else "")
    out["contracts/README.md"] = README.format(odcs=ODCS, sources="\n".join(lines), how=how,
                                               deploy=deploy)
    return out


def plan(d: Design, p: Project) -> dict | None:
    """The part of deploy/plan.json that warehouse.py compares and stores."""
    if not p.contracts.on:
        return None
    now = items(d, p)
    return {"version": version(d, p, now)["version"], "refresh_hours": p.contracts.refresh_hours,
            "items": now, "dbt_tests": [n[:-4] for n in dbt_tests(d, p, qt)] if p.output.output == "dbt"
            else [], "sources": [{"source": x["source"], "slug": x["slug"]} for x in
                                 source_checks(d, p)]}


# ---------------------------------------------------------------- the screen
def try_samples(d: Design, p: Project, samples: dict) -> dict[str, dict[str, int]]:
    """{table key: {promise: rows that break it}} on the sample rows, in a scratch DuckDB. Only
    tables that have sample rows."""
    import dataclasses

    import duckdb

    from .sample import load_bronze
    from .sqlgen import schema_ddl
    keys = {k.lower() for k, t in samples.items() if t.rows}
    if not keys:
        return {}
    d = dataclasses.replace(d, target="duckdb")
    con = duckdb.connect(":memory:")
    try:
        for stmt in schema_ddl("duckdb"):
            con.execute(stmt.rstrip(";"))
        load_bronze(con, d, samples, [], [])
        return {s.key: {promise: int(n) for _, promise, n in
                        con.execute(finalize(sql, "duckdb")).fetchall()}
                for s in d.silver if s.key in keys and (sql := table_check(s, d, p))}
    finally:
        con.close()


def describe(d: Design, p: Project, samples: dict | None = None) -> dict:
    """Everything step 6c shows."""
    on = p.model_copy(update={"contracts": p.contracts.model_copy(update={"on": True})})
    tried = try_samples(d, on, samples or {})
    sources = []
    for source in source_slugs(d):
        tables = []
        for s in d.silver:
            if s.source != source:
                continue
            t = on.contracts.promises.get(s.key) or TablePromise()
            tables.append({"key": s.key, "name": f"{s.schema_name}.{s.table}",
                           "columns": [n for n, _, _ in s.bronze_columns],
                           "suggested": suggested_never_empty(s, d),
                           "never_empty": never_empty(s, d, t),
                           "key_columns": _bronze_key(s), "full": s.extract == "full",
                           "notes": misfits(s, t),
                           "newest": n.bronze if (n := _newest(s)) else None,
                           "promises": [{"text": x["promise"], "broken": tried[s.key].get(
                               x["promise"], 0) if s.key in tried else None}
                               for x in table_promises(s, d, on)]})
        sources.append({"name": source, "tables": tables})
    now = items(d, on)
    return {"sources": sources, "version": version(d, on, now), "items": now,
            "tables": [f"gold.{g.name}" for g in sorted(d.gold, key=lambda g: g.is_dim)]
            + (["gold.dim_date"] if d.date_dim else [])}
