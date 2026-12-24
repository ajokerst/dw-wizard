"""SQL for every layer and every target.

Statements are written once in DuckDB syntax, then translated with sqlglot.
Target-specific pieces are written as placeholder functions and swapped in
during translation:

  __SK(a, b, ...)     64-bit hash surrogate key
  __DATEKEY(x)        yyyymmdd integer
  __CAST(x, 'type')   cast to a canonical type (see design.CType)
  __CONVERT(x, 'type') text to a type: blank or bad text becomes NULL
  __LOWDATE()         1900-01-01, start of the first SCD version
  __HIGHDATE()        9999-12-31, end of the open SCD version

The DuckDB output is what the sample test runs, so the logic every target
gets has been executed at least once on DuckDB.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from functools import lru_cache

from sqlglot import exp, parse_one

from .config import settings
from .design import (CType, Design, GTable, STable, TIME_ZONES, canonical,
                     render_type)
from .naming import standardize
from .project import Project, Rule

LAYERS = ("bronze", "silver", "gold")


# ---------------------------------------------------------------- basics
def q(name: str) -> str:
    """Quoted identifier in DuckDB syntax."""
    return exp.to_identifier(name, quoted=True).sql("duckdb")


def qt(schema: str, name: str) -> str:
    return f"{q(schema)}.{q(name)}"


def qtarget(name: str, target: str) -> str:
    dialect = "tsql" if target == "fabric" else target
    return exp.to_identifier(name, quoted=True).sql(dialect)


def qtable(schema: str, name: str, target: str) -> str:
    return f"{qtarget(schema, target)}.{qtarget(name, target)}"


def lit(value: str | None, ctype: CType | None = None) -> str:
    if value is None:
        return "NULL"
    v = value.strip()
    if ctype is not None and ctype.is_numeric:
        try:
            float(v)
            return exp.Literal.number(v).sql("duckdb")
        except ValueError:
            pass
    if ctype is not None and ctype.base == "boolean" and v.lower() in ("true", "false", "1", "0"):
        return "TRUE" if v.lower() in ("true", "1") else "FALSE"
    return exp.Literal.string(value).sql("duckdb")


def _sk_part(a: str, target: str) -> str:
    """One hash key part: cast to text, escape backslash and '|', mark NULL as \\N.

    So ('x|y', 'z'), ('x', 'y|z'), ('a', NULL) and (NULL, 'a') cannot collide.
    """
    if target in ("tsql", "fabric"):
        return ("COALESCE(REPLACE(REPLACE(CAST(" + a + " AS NVARCHAR(4000)), "
                r"N'\', N'\\'), N'|', N'\|'), N'\N')")
    if target == "spark":
        return ("COALESCE(REPLACE(REPLACE(CAST(" + a + " AS STRING), "
                r"'\\', '\\\\'), '|', '\\|'), '\\N')")
    return ("COALESCE(REPLACE(REPLACE(CAST(" + a + " AS VARCHAR), "
            r"'\', '\\'), '|', '\|'), '\N')")


def _sk_sql(args: list[str], target: str) -> str:
    parts = [_sk_part(a, target) for a in args]
    if target in ("tsql", "fabric"):
        joined = parts[0] if len(args) == 1 else f"CONCAT_WS('|', {', '.join(parts)})"
        return f"CAST(HASHBYTES('SHA2_256', {joined}) AS BIGINT)"
    if target == "spark":
        return f"XXHASH64(CONCAT_WS('|', {', '.join(parts)}))"
    return (f"CAST(HASH(CONCAT_WS('|', {', '.join(parts)})) >> 1 AS BIGINT)")


def _datekey_sql(a: str, target: str) -> str:
    if target in ("tsql", "fabric"):
        return f"CAST(CONVERT(CHAR(8), {a}, 112) AS INT)"
    if target == "spark":
        return f"CAST(DATE_FORMAT({a}, 'yyyyMMdd') AS INT)"
    return f"CAST(STRFTIME({a}, '%Y%m%d') AS INTEGER)"


def _read(target: str) -> str:
    return "tsql" if target == "fabric" else target


def _transform(node: exp.Expression, target: str) -> exp.Expression:
    if isinstance(node, exp.Boolean) and target in ("tsql", "fabric") and \
            isinstance(node.parent, (exp.Tuple, exp.Coalesce, exp.If, exp.Case)) and \
            node.arg_key != "this":
        # T-SQL has no TRUE/FALSE. sqlglot writes (1 = 0), which is a condition, not a value.
        return exp.Literal.number(int(node.this))
    if not isinstance(node, exp.Anonymous) or not str(node.name).startswith("__"):
        return node
    name = str(node.name).upper()
    dialect = _read(target)
    # translate nested placeholders first, e.g. __SK(id, __LOWDATE())
    inner = [a.transform(lambda n: _transform(n, target)) for a in node.expressions]
    args = [a.sql(dialect=dialect, identify=True) for a in inner]
    if name == "__HIDE":        # an encrypted column: a stable code instead of the value
        if target == "tsql":
            return exp.Var(this=f"[ops].[hide](CONVERT(NVARCHAR(4000), {args[0]}, "
                                f"{node.expressions[1].name}))")
        return parse_one(f"SHA256(CAST({args[0]} AS VARCHAR))", read=dialect)
    if name == "__SK":
        return parse_one(_sk_sql(args, target), read=dialect)
    if name == "__DATEKEY":
        return parse_one(_datekey_sql(args[0], target), read=dialect)
    if name == "__CAST":
        ctype = canonical(node.expressions[1].name)
        return parse_one(f"CAST({args[0]} AS {render_type(ctype, target)})", read=dialect)
    if name == "__CONVERT":
        # TRY_CAST('' AS INT) is 0 in SQL Server and '' as a date is 1900-01-01, so blanks go
        # first. DuckDB and Spark round '12.7' to a whole number where SQL Server says NULL.
        ctype = canonical(node.expressions[1].name)
        text = f"NULLIF(TRIM({args[0]}), '')"
        out = f"TRY_CAST({text} AS {render_type(ctype, target)})"
        if target not in ("tsql", "fabric") and ctype.base in ("int", "bigint", "smallint"):
            out = f"CASE WHEN {args[0]} LIKE '%.%' THEN NULL ELSE {out} END"
        return parse_one(out, read=dialect)
    if name == "__DAYSAGO":
        n = int(node.expressions[0].name)
        if target in ("tsql", "fabric"):
            return parse_one(f"DATEADD(DAY, -{n}, SYSUTCDATETIME())", read=dialect)
        if target == "spark":
            return parse_one(f"CURRENT_TIMESTAMP() - INTERVAL {n} DAYS", read=dialect)
        return parse_one(f"CURRENT_TIMESTAMP - INTERVAL ({n}) DAY", read=dialect)
    if name == "__ADDDAYS":
        x, n = args[0], int(node.expressions[1].sql())
        if target in ("tsql", "fabric"):
            return parse_one(f"DATEADD(DAY, {n}, {x})", read=dialect)
        if target == "spark":
            return parse_one(f"DATE_ADD({x}, {n})", read=dialect)
        return parse_one(f"{x} + INTERVAL ({n}) DAY", read=dialect)
    if name == "__DAYS":
        # Whole days from a to b (milestone lags). Spark gets the two-argument form, which
        # every Spark version has.
        a, b = args[0], args[1]
        if target in ("tsql", "fabric"):
            return parse_one(f"DATEDIFF(DAY, {a}, {b})", read=dialect)
        if target == "spark":
            return parse_one(f"DATEDIFF(CAST({b} AS DATE), CAST({a} AS DATE))", read=dialect)
        return parse_one(f"DATE_DIFF('day', CAST({a} AS DATE), CAST({b} AS DATE))", read=dialect)
    if name == "__TODAY":
        # The business day in the chosen zone: a 9 pm load in New York is still today, not UTC's
        # tomorrow.
        zone = node.expressions[0].name if node.expressions else "UTC"
        if zone != "UTC":
            if target in ("tsql", "fabric"):
                return parse_one("CAST(SYSUTCDATETIME() AT TIME ZONE 'UTC' AT TIME ZONE "
                                 f"'{TIME_ZONES[zone]}' AS DATE)", read=dialect)
            if target == "spark":
                return parse_one("CAST(FROM_UTC_TIMESTAMP(TO_UTC_TIMESTAMP(CURRENT_TIMESTAMP(), "
                                 f"CURRENT_TIMEZONE()), '{zone}') AS DATE)", read=dialect)
            return parse_one(f"CAST(CURRENT_TIMESTAMP AT TIME ZONE '{zone}' AS DATE)",
                             read=dialect)
        if target in ("tsql", "fabric"):
            return parse_one("CAST(SYSUTCDATETIME() AS DATE)", read=dialect)
        return parse_one("CAST(CURRENT_TIMESTAMP AS DATE)", read=dialect)
    if name == "__NOW":
        # One time policy everywhere: UTC, so SCD versions do not depend on server locale.
        if target in ("tsql", "fabric"):
            return parse_one("SYSUTCDATETIME()", read=dialect)
        return parse_one("CURRENT_TIMESTAMP", read=dialect)
    if name == "__DIFF_TEXT":
        a, b = args[0], args[1]
        if target in ("tsql", "fabric"):
            return parse_one(f"CAST({a} AS VARBINARY(MAX)) <> CAST({b} AS VARBINARY(MAX))",
                             read=dialect)
        return parse_one(f"{a} <> {b}", read=dialect)
    if name in ("__LOWDATE", "__HIGHDATE"):
        day = "1900-01-01" if name == "__LOWDATE" else "9999-12-31"
        return parse_one(f"CAST('{day}' AS {render_type(CType('datetime'), target)})",
                         read=dialect)
    raise ValueError(f"Unknown placeholder {name}")


@lru_cache(maxsize=4096)        # same text in, same text out; the sample test repeats loads
def finalize(sql: str, target: str, pretty: bool = True) -> str:
    """DuckDB-syntax SQL with placeholders -> target SQL."""
    tree = parse_one(sql, read="duckdb")
    tree = tree.transform(lambda n: _transform(n, target))
    return tree.sql(dialect=target, pretty=pretty, identify=True)


def changed(a: str, b: str, text: bool = False) -> str:
    """Null-safe 'values differ' that every target understands.

    For text columns on T-SQL and Fabric, ``__DIFF_TEXT`` compares the bytes, so a
    case-only or trailing-space change still counts under a case-insensitive collation.
    """
    null_diff = f"(({a} IS NULL AND {b} IS NOT NULL) OR ({a} IS NOT NULL AND {b} IS NULL))"
    if text:
        return (f"(({a} IS NOT NULL AND {b} IS NOT NULL AND __DIFF_TEXT({a}, {b})) "
                f"OR {null_diff})")
    return f"({a} <> {b} OR {null_diff})"


def sc(c: str) -> str:
    """Column of the source alias "s"."""
    return '"s".' + q(c)


def tc(c: str) -> str:
    """Column of the target alias "t"."""
    return '"t".' + q(c)


def same(a: str, b: str, text: bool = False) -> str:
    if text:
        return f"(NOT {changed(a, b, True)})"
    return f"({a} = {b} OR ({a} IS NULL AND {b} IS NULL))"


# ---------------------------------------------------------------- DDL
@dataclass
class Stmt:
    """One generated statement with a short label for logs and test reports."""
    label: str
    sql: str          # DuckDB syntax with placeholders (run by the sample test)
    kind: str = "dml"  # ddl | view | dml


def schema_ddl(target: str) -> list[str]:
    out = []
    for s in LAYERS:
        if target in ("tsql", "fabric"):
            out.append(f"IF SCHEMA_ID(N'{s}') IS NULL EXEC(N'CREATE SCHEMA {qtarget(s, target)}');")
        else:
            out.append(f"CREATE SCHEMA IF NOT EXISTS {qtarget(s, target)};")
    return out


def _col_def(name: str, ctype: CType, nullable: bool, target: str) -> str:
    return f"{qtarget(name, target)} {render_type(ctype, target)}" + \
        ("" if nullable else " NOT NULL")


def create_table(schema: str, name: str, cols: list[tuple[str, CType, bool]], target: str,
                 sk: str | None = None, identity: bool = False,
                 primary_key: list[str] | None = None) -> str:
    """Idempotent CREATE TABLE for one target. Never drops anything."""
    full = qtable(schema, name, target)
    lines = []
    for cname, ctype, nullable in cols:
        if cname == sk and identity:
            if target == "tsql":
                lines.append(f"{qtarget(cname, target)} BIGINT IDENTITY(1,1) NOT NULL")
            elif target == "fabric":
                lines.append(f"{qtarget(cname, target)} BIGINT IDENTITY NOT NULL")
            elif target == "duckdb":
                lines.append(f"{qtarget(cname, target)} BIGINT DEFAULT nextval("
                             f"'{schema}.seq_{name}') NOT NULL")
            else:
                lines.append(_col_def(cname, ctype, nullable, target))
        else:
            lines.append(_col_def(cname, ctype, nullable, target))
    pk = primary_key or []
    if pk and target == "tsql":
        lines.append(f"CONSTRAINT {qtarget('pk_' + name, target)} PRIMARY KEY ("
                     f"{', '.join(qtarget(c, target) for c in pk)})")
    body = ",\n    ".join(lines)
    if target in ("tsql", "fabric"):
        sql = (f"IF OBJECT_ID(N'{schema}.{name}', N'U') IS NULL\nBEGIN\n"
               f"    CREATE TABLE {full} (\n    {body}\n    );\n")
        if pk and target == "fabric":
            sql += (f"    ALTER TABLE {full} ADD CONSTRAINT {qtarget('pk_' + name, target)} "
                    f"PRIMARY KEY NONCLUSTERED ({', '.join(qtarget(c, target) for c in pk)}) "
                    "NOT ENFORCED;\n")
        return sql + "END;"
    pre = ""
    if target == "duckdb" and identity and sk:
        pre = f"CREATE SEQUENCE IF NOT EXISTS {qtable(schema, 'seq_' + name, target)} START 1;\n"
    pk_sql = (f",\n    PRIMARY KEY ({', '.join(qtarget(c, target) for c in pk)})"
              if pk and target == "duckdb" else "")
    using = " USING DELTA" if target == "spark" else ""
    return f"{pre}CREATE TABLE IF NOT EXISTS {full} (\n    {body}{pk_sql}\n){using};"


def bronze_ddl(d: Design) -> list[tuple[str, str]]:
    """Landing tables: every column nullable so a bad batch is still landed and reported."""
    return [(s.bronze_name, create_table("bronze", s.bronze_name,
                                         bronze_table_columns(d, s), d.target))
            for s in d.silver]


# Where a bronze row came from. Filled by the pipeline; silver does not read them.
LOAD_COLUMNS = [("dw_run_id", CType("varchar", length=100)),
                ("dw_source_file", CType("varchar", length=1000)),
                ("dw_loaded_at", CType("datetime"))]


def bronze_table_columns(d: Design, s: STable) -> list[tuple[str, CType, bool]]:
    return [(n, t, True) for n, t, _ in s.bronze_columns] + \
        ([(n, t, True) for n, t in LOAD_COLUMNS] if d.load_columns else [])


def gold_ddl(d: Design) -> list[tuple[str, str]]:
    identity = d.key_strategy == "identity"
    out = []
    for g in d.gold:
        cols = [(c.name, c.ctype, c.nullable) for c in g.columns]
        if g.is_dim:
            out.append((g.name, create_table("gold", g.name, cols, d.target, sk=g.sk,
                                             identity=identity, primary_key=[g.sk])))
            if g.history:
                out.append((g.history, create_table("gold", g.history, history_columns(d, g),
                                                    d.target)))
        else:
            out.append((g.name, create_table("gold", g.name, cols, d.target)))
    if d.date_dim:
        out.append(("dim_date", create_table("gold", "dim_date", DATE_COLUMNS, d.target,
                                             primary_key=["date_key"])))
    if d.audit_dim:
        out.append(("dim_audit", create_table("gold", "dim_audit", AUDIT_COLUMNS_DDL, d.target,
                                              primary_key=["audit_key"])))
    for g in d.gold:
        if g.durable_key:
            out.append((f"{g.name}_current",
                        create_view("gold", f"{g.name}_current", current_view_sql(g), d.target)))
    return out


AUDIT_COLUMNS_DDL = [("audit_key", CType("bigint"), False),
                     ("loaded_at", CType("datetime"), False),
                     ("load_label", CType("varchar", length=100), True)]


def current_view_sql(g: GTable, table=qt) -> str:
    """Type 7: today's row of each member, keyed by the durable key."""
    cols = [g.durable_key] + [c.name for c in g.columns
                              if c.role in ("nk", "attribute", "current", "deleted")]
    return (f"SELECT {', '.join(q(c) for c in cols)} FROM {table('gold', g.name)} "
            f"WHERE \"is_current\" = TRUE")


def audit_insert() -> Stmt:
    """One gold.dim_audit row per load; facts loaded in the same run take its key."""
    return Stmt("gold.dim_audit new load",
                'INSERT INTO "gold"."dim_audit" ("audit_key", "loaded_at", "load_label") '
                'SELECT COALESCE(MAX("audit_key"), 0) + 1, __NOW(), \'DW Wizard load\' '
                'FROM "gold"."dim_audit"')


def history_columns(d: Design, g: GTable) -> list[tuple[str, CType, bool]]:
    s = d.view(g.silver)
    return ([(g.sk, CType("bigint"), False)] +
            [(n, s.col(n).ctype, False) for n in g.natural_key] +
            [(t, s.col(t).ctype, True) for t in g.tracked] +
            [("effective_from", CType("datetime"), False),
             ("effective_to", CType("datetime"), False),
             ("is_current", CType("boolean"), False)])


DATE_COLUMNS = [
    ("date_key", CType("int"), False), ("full_date", CType("date"), True),
    ("year", CType("int"), True), ("quarter", CType("int"), True),
    ("month", CType("int"), True), ("month_name", CType("varchar", length=20), True),
    ("day_of_month", CType("int"), True), ("day_of_week", CType("int"), True),
    ("day_name", CType("varchar", length=20), True), ("is_weekend", CType("boolean"), True),
]


# ---------------------------------------------------------------- silver
def _rule_operand(v, exprs: dict[str, str], ctype: CType | None) -> str:
    if v is None:
        raise ValueError("missing operand")
    if v.column:
        low = {k.lower(): x for k, x in exprs.items()}
        e = exprs.get(v.column) or low.get(v.column.lower()) or low.get(
            standardize(v.column, {})) or low.get(standardize(v.column))
        if e is None:
            raise ValueError(f"column '{v.column}' not found")
        return e
    return lit(v.value, ctype or CType("decimal", precision=18, scale=4))


FILTER_OPS = {"=": "=", "<>": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<="}


def rule_condition(r: Rule, expr: str, ctype: CType) -> str:
    op = r.op or "="
    if op in FILTER_OPS:
        return f"{expr} {FILTER_OPS[op]} {lit(r.value, ctype)}"
    if op in ("in", "not_in"):
        vals = ", ".join(lit(v, ctype) for v in r.values) or "NULL"
        return f"{expr} {'NOT ' if op == 'not_in' else ''}IN ({vals})"
    if op == "is_null":
        return f"{expr} IS NULL"
    if op == "not_null":
        return f"{expr} IS NOT NULL"
    esc = (r.value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if op == "contains":
        return f"{expr} LIKE {lit('%' + esc + '%')} ESCAPE '\\'"
    if op == "starts_with":
        return f"{expr} LIKE {lit(esc + '%')} ESCAPE '\\'"
    raise ValueError(f"Unknown filter operator '{op}'")


def describe_rule(r: Rule) -> str:
    """Plain-language sentence for the UI and the design doc."""
    if r.kind == "filter":
        val = ", ".join(r.values) if r.op in ("in", "not_in") else (r.value or "")
        words = {"=": "equals", "<>": "does not equal", ">": "is greater than",
                 ">=": "is at least", "<": "is less than", "<=": "is at most",
                 "is_null": "is empty", "not_null": "is not empty", "not_in": "is not one of",
                 "in": "is one of", "contains": "contains", "starts_with": "starts with"}
        return f"Keep rows where {r.column} {words.get(r.op or '=', r.op)} {val}".strip()
    if r.kind == "default":
        return f"If {r.column} is empty, use {r.value}"
    if r.kind == "clean_text":
        return f"Clean {r.column}: {', '.join(r.actions) or 'no action'}"
    if r.kind == "map_values":
        pairs = "; ".join(f"{m.get('from')} -> {m.get('to')}" for m in r.mappings)
        tail = f", anything else -> {r.else_value}" if r.else_value is not None else \
            ", anything else unchanged"
        return f"Map {r.column}{' into ' + r.output if r.output else ''}: {pairs}{tail}"
    if r.kind == "derive":
        side = lambda v: (v.column if v and v.column else (v.value if v else "?"))  # noqa: E731
        return f"{r.output} = {side(r.left)} {r.op} {side(r.right)}"
    if r.kind == "combine":
        return f"{r.output} = {' + '.join(r.columns)} joined with '{r.separator}'"
    return r.kind


def bronze_value(s: STable, column: str, alias: str = "b") -> str:
    """A bronze column as silver reads it: converted when step 1 gave it a better type."""
    ref = f'"{alias}".{q(column)}'
    if column not in s.casts:
        return ref
    text = next(t.base for n, t, _ in s.bronze_columns if n == column) == "varchar"
    return f"{'__CONVERT' if text else '__CAST'}({ref}, '{s.casts[column]}')"


def silver_select(s: STable, rules: list[Rule], table=qt) -> tuple[str, list[str]]:
    """SELECT for a silver view (DuckDB syntax). Returns (sql, problems)."""
    problems: list[str] = []
    # Rules compare against the source values, so they use the source types (a flag shown
    # as Yes / No in a dimension is still a boolean to a rule).
    types = {n: t for n, t, _ in s.bronze_columns} | s.casts
    exprs: dict[str, str] = {c.bronze: bronze_value(s, c.bronze) for c in s.columns if c.bronze}
    by_out = {c.rule_id: c for c in s.columns if c.rule_id}
    silver_of = {c.bronze: c.name for c in s.columns if c.bronze}
    filters: list[str] = []
    for r in rules:
        if not r.enabled or r.table != s.key:
            continue
        try:
            if r.kind in ("filter", "default", "clean_text", "map_values") and \
                    r.column not in exprs:
                raise ValueError(f"column '{r.column}' not found")
            if r.kind == "filter":
                filters.append(rule_condition(r, exprs[r.column], types.get(r.column,
                                                                            CType("varchar"))))
            elif r.kind == "default":
                exprs[r.column] = f"COALESCE({exprs[r.column]}, " \
                                  f"{lit(r.value, types.get(r.column))})"
            elif r.kind == "clean_text":
                e = exprs[r.column]
                for a in r.actions:
                    e = {"trim": "TRIM({})", "upper": "UPPER({})", "lower": "LOWER({})"}[a]\
                        .format(e)
                exprs[r.column] = e
            elif r.kind == "map_values":
                src, ct = exprs[r.column], types.get(r.column)
                whens = " ".join(f"WHEN {src} = {lit(m.get('from'), ct)} THEN "
                                 f"{lit(m.get('to'))}" for m in r.mappings if m.get("from")
                                 is not None)
                if not whens:
                    raise ValueError("no value mappings")
                if r.id in by_out:                 # new column
                    target_key = by_out[r.id].name
                else:                              # replace the column (or the one named)
                    target_out = standardize(r.output, s.rule_abbr) if r.output else None
                    named = next((b for b, n in silver_of.items() if n.lower() == target_out), None)
                    target_key = named or r.column
                # "anything else unchanged" keeps the target column's own value
                # (the source value when replacing the same column or adding a column).
                keep = exprs.get(target_key, src)
                other = lit(r.else_value) if r.else_value is not None else \
                    f"__CAST({keep}, 'varchar(255)')"
                exprs[target_key] = f"CASE {whens} ELSE {other} END"
                types[target_key] = CType("varchar")    # later rules see text
            elif r.kind == "derive":
                if r.id not in by_out:
                    continue
                op = r.op if r.op in ("+", "-", "*", "/") else None
                if op is None:
                    raise ValueError(f"operator '{r.op}' not allowed")
                left = _rule_operand(r.left, exprs, None)
                right = _rule_operand(r.right, exprs, None)
                if op == "/":
                    right = f"NULLIF({right}, 0)"
                e = f"__CAST(({left} {op} {right}), " \
                    f"'{by_out[r.id].ctype}')"
                exprs[by_out[r.id].name] = e
            elif r.kind == "combine":
                if r.id not in by_out:
                    continue
                parts = [f"__CAST({exprs[c]}, 'varchar(255)')" for c in r.columns if c in exprs]
                if len(parts) < 2:
                    raise ValueError("pick at least two columns")
                e = f"CONCAT_WS({lit(r.separator)}, {', '.join(parts)})"
                exprs[by_out[r.id].name] = e
        except (ValueError, KeyError) as e:
            problems.append(f"Rule '{describe_rule(r)}' on {s.name} skipped: {e}")

    own = [c for c in s.columns if not c.fold]
    select = []
    for c in own:
        e = exprs.get(c.bronze) if c.bronze else exprs.get(c.name)
        if c.match:
            from .conform import match_sql      # conform imports this module
            e = match_sql(c.match, lambda n: exprs[n], lambda n: "nvarchar(200)" if types.get(
                n, CType("varchar")).unicode else "varchar(200)")
        if c.expr and c.expr_of in exprs:
            e = c.expr.replace("{b}", exprs[c.expr_of])
        if c.secret:
            float_ = types.get(c.bronze or "", CType("varchar")).base == "float"
            e = f"__HIDE({e}, {3 if float_ else 121})"
        select.append(f"{e or 'NULL'} AS {q(c.name)}")
    keep = " AND ".join(f"({f})" for f in filters)
    source = f"{table('bronze', s.bronze_name)} AS \"b\""
    if s.dedupe and s.natural_key:
        # Newest copy per key first, then the filter rules: a cancelled order must not come
        # back as its older, still-open copy. The other columns break ties, so the same
        # rows always give the same answer.
        keys = ", ".join(q(k) for k in s.natural_key)
        cols = ", ".join(f'"d".{q(c.name)}' for c in own)
        # (is empty, value) pairs: engines disagree on where NULLs sort.
        first = [f"CASE WHEN {q(s.order_by)} IS NULL THEN 1 ELSE 0 END",
                 f"{q(s.order_by)} DESC"] if s.order_by else []
        rest = [f"{q(c.name)} DESC" for c in own
                if c.name not in s.natural_key and c.name != s.order_by]
        order = ", ".join(first + rest) or keys
        flag = f", CASE WHEN {keep} THEN 1 ELSE 0 END AS \"dw_keep\"" if keep else ""
        base = f"SELECT {', '.join(select)}{flag} FROM {source}"
        base = (f"SELECT {cols} FROM (SELECT \"x\".*, ROW_NUMBER() OVER (PARTITION BY {keys} "
                f"ORDER BY {order}) AS \"dw_row_num\" FROM ({base}) AS \"x\") AS \"d\" "
                f"WHERE \"d\".\"dw_row_num\" = 1" + (' AND "d"."dw_keep" = 1' if keep else ""))
    else:
        base = f"SELECT {', '.join(select)} FROM {source}" + (f" WHERE {keep}" if keep else "")
    if s.folds:
        # Lookups folded into this table: join their silver views (built first) and copy
        # their descriptive columns, so the dimension carries them without a snowflake.
        outer = [f'"p".{q(c.name)}' for c in own]
        outer += [f'{_folded(c)} AS {q(c.name)}' for c in s.columns if c.fold]
        joins = " ".join(f'LEFT JOIN {table("silver", view)} AS "{alias}" '
                         f'ON "{alias}".{q(pk)} = "p".{q(fk)}' for alias, view, fk, pk in s.folds)
        base = f"SELECT {', '.join(outer)} FROM ({base}) AS \"p\" {joins}"
    return base, problems


def bronze_cleanup(d: Design, s: STable, rules: list[Rule], days: int,
                   rebuild: bool | None = None) -> list[str]:
    """Statements that remove old, superseded copies of rows from one bronze table, in the
    target's SQL. Empty when the table has nothing to go by.

    A copy goes only if silver would not pick it (silver's own ranking is reused, without
    the filter rules, so the newest copy of every key stays) and its last-changed value is
    older than `days`. Rows with an empty key or no last-changed value stay.

    SQL Server and Fabric (rebuild): bronze rows have no id and Fabric is not documented to
    delete through a CTE, so the rows to keep of each affected key go to a work table, the
    key is deleted and they are put back.
    """
    newest = s.col(s.order_by) if s.order_by else None
    if not (s.extract == "changes" and s.dedupe and s.natural_key and newest and newest.bronze
            and newest.ctype.base in ("date", "datetime")):
        return []
    t = d.target
    rebuild = t in ("tsql", "fabric") if rebuild is None else rebuild
    view, _ = silver_select(replace(s, folds=[]), [r for r in rules if r.kind != "filter"])
    ranked = parse_one(view, read="duckdb").find(exp.Subquery).this
    base = ranked.find(exp.Subquery).this
    of_key = {e.alias: e.this.copy() for e in base.expressions if e.alias in s.natural_key}
    cols = bronze_table_columns(d, s)
    names = ", ".join(q(n) for n, _, _ in cols)
    base.select(*[f'"b".{q(n)} AS "dw_raw_{i}"' for i, (n, _, _) in enumerate(cols)],
                dialect="duckdb", copy=False)
    if t == "duckdb" and not rebuild:
        base.select('"b".rowid AS "dw_rowid"', dialect="duckdb", copy=False)
    filled = [f'"r".{q(k)} IS NOT NULL' for k in s.natural_key]
    at = next(i for i, (n, _, _) in enumerate(cols) if n == newest.bronze)
    old = " AND ".join(['"r"."dw_row_num" > 1', *filled, f'"r"."dw_raw_{at}" IS NOT NULL',
                        f'"r".{q(s.order_by)} < __DAYSAGO({int(days)})'])
    flagged = (f'SELECT "r".*, CASE WHEN {old} THEN 1 ELSE 0 END AS "dw_gone" '
               f'FROM ({ranked.sql("duckdb")}) AS "r"')
    raw = ", ".join(f'"g"."dw_raw_{i}" AS {q(n)}' for i, (n, _, _) in enumerate(cols))
    table = qt("bronze", s.bronze_name)
    if not rebuild:
        if t == "spark":        # Delta has no delete by row; it can overwrite what it reads
            keep = f'SELECT {raw} FROM ({flagged}) AS "g" WHERE "g"."dw_gone" = 0'
            return [f"INSERT OVERWRITE TABLE {qtable('bronze', s.bronze_name, t)}\n"
                    f"{finalize(keep, t)}"]
        return [finalize(f'DELETE FROM {table} WHERE rowid IN (SELECT "g"."dw_rowid" FROM '
                         f'({flagged}) AS "g" WHERE "g"."dw_gone" = 1)', t)]

    work_name = f"{s.bronze_name[:110]}__dw_clean"
    work = qt("bronze", work_name)
    keys = ", ".join(q(k) for k in s.natural_key)
    survivors = (f'INSERT INTO {work} ({names}) SELECT {raw} FROM (SELECT "f".*, '
                 f'MAX("f"."dw_gone") OVER (PARTITION BY {keys}) AS "dw_any" FROM ({flagged}) '
                 f'AS "f") AS "g" WHERE "g"."dw_any" = 1 AND "g"."dw_gone" = 0')

    def on_table(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column) and node.table == "b":
            return exp.column(node.name, table=s.bronze_name, quoted=True)
        return node

    kept = ", ".join(f"{of_key[k].sql('duckdb')} AS {q(k)}" for k in s.natural_key)
    match = " AND ".join(f'"k".{q(k)} = {of_key[k].transform(on_table).sql("duckdb")}'
                         for k in s.natural_key)
    delete = (f'DELETE FROM {table} WHERE EXISTS (SELECT 1 FROM (SELECT {kept} FROM {work} '
              f'AS "b") AS "k" WHERE {match})')
    drop = f"DROP TABLE IF EXISTS {qtable('bronze', work_name, t)}"
    return [drop, create_table("bronze", work_name, cols, t).rstrip(";"), "BEGIN TRANSACTION",
            finalize(survivors, t), finalize(delete, t),
            finalize(f"INSERT INTO {table} ({names}) SELECT {names} FROM {work}", t),
            "COMMIT TRANSACTION", drop]


def _folded(c) -> str:
    src = f'"{c.fold[0]}".{q(c.fold[1])}'
    return c.expr.replace("{b}", src) if c.expr else src


def unfiltered_select(s: STable, rules: list[Rule]) -> str:
    """The silver SELECT with no filter rules, no de-duplication and no folded lookups."""
    rest = [r for r in rules if r.kind != "filter"]
    return silver_select(replace(s, dedupe=False, folds=[]), rest)[0]


def filtered_keys(s: STable, keys: list[str], table=qt) -> str | None:
    """Keys bronze still has rows for, but silver does not: a filter rule removed them. Silver
    keeps the newest copy and then filters, so asking the view itself keeps that order."""
    if not s.unfiltered:
        return None
    rows = s.unfiltered.replace(qt("bronze", s.bronze_name), table("bronze", s.bronze_name))
    cols = ", ".join(f'"a".{q(k)}' for k in keys)
    on = " AND ".join(f'"x".{q(k)} = "a".{q(k)}' for k in keys)
    return (f'SELECT DISTINCT {cols} FROM ({rows}) AS "a" WHERE NOT EXISTS '
            f'(SELECT 1 FROM {table("silver", s.name)} AS "x" WHERE {on})')


def silver_views(d: Design, p: Project) -> tuple[list[Stmt], list[str]]:
    out, problems = [], []
    for s in d.silver:
        sql, probs = silver_select(s, p.rules)
        problems += probs
        out.append(Stmt(f"silver.{s.name}", sql, "view"))
    return out + [Stmt(f"silver.{s.name}", sql, "view") for s, sql in shared_views(d)], problems


def shared_views(d: Design, table=qt) -> list[tuple[STable, str]]:
    """The views that join one thing from several sources. They read the other silver views."""
    if not d.shared:
        return []
    from .conform import shared_select
    return [(s, shared_select(d, s, table)) for s in d.shared]


def create_view(schema: str, name: str, select_sql: str, target: str) -> str:
    body = finalize(select_sql, target)
    full = qtable(schema, name, target)
    if target in ("tsql", "fabric"):
        return f"CREATE OR ALTER VIEW {full} AS\n{body};"
    return f"CREATE OR REPLACE VIEW {full} AS\n{body};"


# ---------------------------------------------------------------- gold loads
def _unknown_text(ct: CType) -> str:
    if ct.base == "varchar" and (ct.length is None or ct.length >= 7):
        return "'Unknown'"
    return "NULL"


def _effective_case(g: GTable) -> str:
    """Effective_from for a new SCD version. The first version starts at LOWDATE; later
    versions take the source effective column when it moves forward, else load time UTC."""
    if g.effective_col:
        src = f"__CAST(\"s\".{q(g.effective_col)}, 'datetime')"
        return (f"CASE WHEN \"h\".\"seen\" IS NULL THEN __LOWDATE() "
                f"WHEN {src} IS NOT NULL AND (\"h\".\"cur_from\" IS NULL OR {src} > \"h\".\"cur_from\") "
                f"THEN {src} ELSE __NOW() END")
    return 'CASE WHEN "h"."seen" IS NULL THEN __LOWDATE() ELSE __NOW() END'


def junk_source(g: GTable, table=qt) -> str:
    """A junk dimension's rows: each combination of the fact's flag labels, once."""
    cols = ", ".join(f"{q(lbl)} AS {q(n)}" for n, lbl in g.junk_cols)
    return f"(SELECT DISTINCT {cols} FROM {table('silver', g.silver)})"


def dim_loads(d: Design, g: GTable) -> list[Stmt]:
    """Statements that load one dimension from its silver view (DuckDB syntax)."""
    stmts = _dim_loads(d, g) + dim_deleted(d, g)
    base = d.gold_by_name(g.mini_of) if g.mini_of else None
    if base is not None and base.outrigger:
        stmts.append(outrigger_refresh(base, g))
    return stmts


def deleted_column(g: GTable) -> str | None:
    return next((c.name for c in g.columns if c.role == "deleted"), None)


def not_unknown(d: Design, g: GTable, alias: str) -> str | None:
    """Condition: the row is not the unknown member."""
    if not d.unknown_member:
        return None
    types = {c.name: c.ctype for c in g.columns}
    return "NOT (" + " AND ".join(f'"{alias}".{q(k)} = {_unknown_nk(types[k])}'
                                  for k in g.natural_key) + ")"


def member_gone(d: Design, g: GTable, alias: str, table=qt) -> list[str]:
    """Ways the member of row `alias` can have left: missing from a full copy, or removed by
    a filter rule. A changes-only source that just does not mention a key says nothing."""
    s = d.view(g.silver)
    out = []
    if s.extract == "full":
        out.append(f"({gone_rows_where(replace(g, grain=g.natural_key), alias, table)})")
    keys = filtered_keys(s, g.natural_key, table)
    if keys:
        on = " AND ".join(f'"z".{q(k)} = "{alias}".{q(k)}' for k in g.natural_key)
        out.append(f'EXISTS (SELECT 1 FROM ({keys}) AS "z" WHERE {on})')
    return out


def dim_deleted(d: Design, g: GTable) -> list[Stmt]:
    """is_deleted on every version of a member: TRUE once it has left, FALSE when it is back."""
    col = deleted_column(g)
    if not col:
        return []
    tgt = qt("gold", g.name)
    nk = g.natural_key
    on = " AND ".join(f'"t".{q(k)} = "s".{q(k)}' for k in nk)

    def flag(label: str, source: str, value: str, was: str) -> Stmt:
        return Stmt(f"gold.{g.name} {label}",
                    f'MERGE INTO {tgt} AS "t" USING ({source}) AS "s" ON {on} WHEN MATCHED AND '
                    # empty: rows loaded before the column was added to an existing warehouse
                    f"({tc(col)} = {was} OR {tc(col)} IS NULL) "
                    f"THEN UPDATE SET {q(col)} = {value}")
    out = []
    gone = member_gone(d, g, "f")
    if gone:
        where = [f'("f".{q(col)} = FALSE OR "f".{q(col)} IS NULL)', f"({' OR '.join(gone)})",
                 not_unknown(d, g, "f")]
        keys = ", ".join(f'"f".{q(k)}' for k in nk)
        out.append(flag("mark deleted members",
                        f'SELECT DISTINCT {keys} FROM {tgt} AS "f" WHERE '
                        f"{' AND '.join(w for w in where if w)}", "TRUE", "FALSE"))
    keys = ", ".join(q(k) for k in nk)
    out.append(flag("unmark returned members",
                    f"SELECT DISTINCT {keys} FROM {qt('silver', g.silver)}", "FALSE", "TRUE"))
    return out


def _profile_rows(base: GTable, mini: GTable, table=qt) -> str:
    """Base natural key -> current mini-dimension key, from the base silver view."""
    nk = base.natural_key[0]
    labels = ", ".join(f"MAX({q(lbl)}) AS {q(lbl)}" for _, lbl in mini.junk_cols)
    on = " AND ".join(f'"m".{q(n)} = "p".{q(lbl)}' for n, lbl in mini.junk_cols)
    return (f"SELECT \"p\".{q(nk)}, \"m\".{q(mini.sk)} FROM (SELECT {q(nk)}, {labels} FROM "
            f"{table('silver', base.silver)} GROUP BY {q(nk)}) AS \"p\" JOIN "
            f"{table('gold', mini.name)} AS \"m\" ON {on}")


def outrigger_refresh(base: GTable, mini: GTable) -> Stmt:
    """Type 5: overwrite the base dimension's current profile key on every version."""
    nk, col = base.natural_key[0], base.outrigger
    return Stmt(f"gold.{base.name} current profile key (Type 5)",
                f"MERGE INTO {qt('gold', base.name)} AS \"t\" USING ({_profile_rows(base, mini)}) "
                f"AS \"s\" ON \"t\".{q(nk)} = \"s\".{q(nk)} WHEN MATCHED AND "
                f"({changed(tc(col), sc(mini.sk))}) THEN UPDATE SET {q(col)} = {sc(mini.sk)}")


def _dim_loads(d: Design, g: GTable) -> list[Stmt]:
    tgt = qt("gold", g.name)
    nk = g.natural_key
    nk_plain = " AND ".join(f"{q(k)} IS NOT NULL" for k in nk)
    nk_aliased = " AND ".join(f'"s".{q(k)} IS NOT NULL' for k in nk)
    # Rows with an empty natural key cannot be stored (the key columns are NOT NULL)
    # and cannot be joined; leave them in silver so the data quality check reports them.
    src = f"(SELECT * FROM {qt('silver', g.silver)} WHERE {nk_plain}) AS \"s\""
    if g.junk_cols:
        src = f"{junk_source(g)} AS \"s\""
    on = " AND ".join(f'"t".{q(k)} = "s".{q(k)}' for k in nk)
    attrs = [c for c in g.columns if c.role == "attribute"]
    base_cols = [c.name for c in g.columns if c.role in ("nk", "attribute")]
    hashed = d.key_strategy == "hash"
    stmts: list[Stmt] = []
    lbl = f"gold.{g.name}"
    flags = [deleted_column(g)] if deleted_column(g) else []

    def insert_cols(extra: list[str]) -> list[str]:
        return ([g.sk] if hashed else []) + base_cols + extra

    def sk_expr(prefix: str, with_from: str | None = None) -> list[str]:
        if not hashed:
            return []
        args = [f'{prefix}{q(k)}' for k in nk] + ([with_from] if with_from else [])
        return [f"__SK({', '.join(args)})"]

    if d.unknown_member:
        ucols = insert_cols([])
        nk_types = {c.name: c.ctype for c in g.columns if c.role == "nk"}
        uvals = []
        if hashed:
            uvals.append(f"__SK({', '.join(_unknown_nk(nk_types[k]) for k in nk)})")
        uvals += [_unknown_nk(nk_types[c]) if c in nk else
                  _unknown_text(next(x.ctype for x in g.columns if x.name == c))
                  for c in base_cols]
        extra_cols, extra_vals = [], []
        if g.scd_type in (2, 6):
            extra_cols = ["effective_from", "effective_to", "is_current"]
            extra_vals = ["__LOWDATE()", "__HIGHDATE()", "TRUE"]
        if g.durable_key:
            extra_cols.append(g.durable_key)
            extra_vals.append(f"__SK({', '.join(_unknown_nk(nk_types[k]) for k in nk)})")
        for c in g.columns:
            if c.role in ("previous", "current"):
                extra_cols.append(c.name)
                extra_vals.append(_unknown_text(c.ctype))
        extra_cols += flags
        extra_vals += ["FALSE"] * len(flags)
        cols = ucols + extra_cols
        sel = ", ".join(f"{v} AS {q(c)}" for c, v in zip(cols, uvals + extra_vals))
        stmts.append(Stmt(f"{lbl} unknown member",
                          f"MERGE INTO {tgt} AS \"t\" USING (SELECT {sel}) AS \"s\" ON {on} "
                          f"WHEN NOT MATCHED THEN INSERT ({', '.join(q(c) for c in cols)}) "
                          f"VALUES ({', '.join(sc(c) for c in cols)})"))

    if g.scd_type in (0, 1, 3, 4):
        cols = insert_cols([])
        vals = sk_expr('"s".') + [f'"s".{q(c)}' for c in base_cols]
        if g.scd_type == 3:
            prev = [c for c in g.columns if c.role == "previous"]
            cols += [c.name for c in prev]
            vals += ["NULL"] * len(prev)
        cols += flags
        vals += ["FALSE"] * len(flags)
        when_matched = ""
        if g.scd_type != 0 and attrs:
            diff = " OR ".join(changed(f'"t".{q(c.name)}', f'"s".{q(c.name)}',
                                       text=c.ctype.base == "varchar") for c in attrs)
            sets = []
            if g.scd_type == 3:
                for c in g.columns:
                    if c.role == "previous":
                        sets.append(f"{q(c.name)} = CASE WHEN "
                                    f"{changed(tc(c.silver), sc(c.silver), text=c.ctype.base == 'varchar')} "
                                    f"THEN {tc(c.silver)} ELSE {tc(c.name)} END")
            sets += [f"{q(c.name)} = \"s\".{q(c.name)}" for c in attrs]
            when_matched = f" WHEN MATCHED AND ({diff}) THEN UPDATE SET {', '.join(sets)}"
        stmts.append(Stmt(f"{lbl} upsert (Type {g.scd_type})",
                          f"MERGE INTO {tgt} AS \"t\" USING {src} ON {on}{when_matched} "
                          f"WHEN NOT MATCHED THEN INSERT ({', '.join(q(c) for c in cols)}) "
                          f"VALUES ({', '.join(vals)})"))
        if g.scd_type == 4:
            stmts += _history_loads(d, g)
        return stmts

    # ---- Type 2 and 6: insert new versions, close old ones, overwrite the rest
    tracked = g.tracked
    current_cols = [c for c in g.columns if c.role == "current"]
    cols = insert_cols(["effective_from", "effective_to", "is_current"] +
                       [c.name for c in current_cols] +
                       ([g.durable_key] if g.durable_key else []))
    eff = _effective_case(g)
    vals = sk_expr('"s".', eff) + [f'"s".{q(c)}' for c in base_cols] + \
        [eff, "__HIGHDATE()", "TRUE"] + [f'"s".{q(c.silver)}' for c in current_cols] + \
        ([f"__SK({', '.join(chr(34) + 's' + chr(34) + '.' + q(k) for k in nk)})"]
         if g.durable_key else [])
    cols += flags
    vals += ["FALSE"] * len(flags)
    ctype_of = {c.name: c.ctype for c in g.columns}
    same_tracked = " AND ".join(same(f'"c".{q(t)}', f'"s".{q(t)}',
                                     text=ctype_of[t].base == "varchar") for t in tracked)
    on_h = " AND ".join(f'"h".{q(k)} = "s".{q(k)}' for k in nk)
    on_c = " AND ".join(f'"c".{q(k)} = "s".{q(k)}' for k in nk)
    keys = ", ".join(q(k) for k in nk)
    stmts.append(Stmt(
        f"{lbl} new versions (Type {g.scd_type})",
        f"INSERT INTO {tgt} ({', '.join(q(c) for c in cols)}) "
        f"SELECT {', '.join(vals)} FROM {qt('silver', g.silver)} AS \"s\" "
        f"LEFT JOIN (SELECT {keys}, 1 AS \"seen\", MAX(CASE WHEN \"is_current\" = TRUE "
        f"THEN \"effective_from\" END) AS \"cur_from\" FROM {tgt} GROUP BY {keys}) AS \"h\" "
        f"ON {on_h} WHERE {nk_aliased} AND NOT EXISTS (SELECT 1 FROM {tgt} AS \"c\" WHERE {on_c} "
        f"AND \"c\".\"is_current\" = TRUE AND {same_tracked})"))
    on_n = " AND ".join(f'"t".{q(k)} = "n".{q(k)}' for k in nk)
    stmts.append(Stmt(
        f"{lbl} close old versions",
        f"MERGE INTO {tgt} AS \"t\" USING (SELECT {keys}, MAX(\"effective_from\") AS \"new_from\" "
        f"FROM {tgt} WHERE \"is_current\" = TRUE GROUP BY {keys} HAVING COUNT(*) > 1) AS \"n\" "
        f"ON {on_n} AND \"t\".\"is_current\" = TRUE AND \"t\".\"effective_from\" < \"n\".\"new_from\" "
        f"WHEN MATCHED THEN UPDATE SET \"effective_to\" = \"n\".\"new_from\", "
        f"\"is_current\" = FALSE"))
    type1 = [c for c in attrs if c.name not in tracked]
    if type1:
        diff = " OR ".join(changed(f'"t".{q(c.name)}', f'"s".{q(c.name)}',
                                   text=c.ctype.base == "varchar") for c in type1)
        stmts.append(Stmt(
            f"{lbl} overwrite untracked columns (all versions)",
            f"MERGE INTO {tgt} AS \"t\" USING {src} ON {on} "
            f"WHEN MATCHED AND ({diff}) THEN UPDATE SET "
            f"{', '.join(q(c.name) + ' = ' + sc(c.name) for c in type1)}"))
    if current_cols:
        diff = " OR ".join(changed(f'"t".{q(c.name)}', f'"s".{q(c.silver)}',
                                   text=c.ctype.base == "varchar") for c in current_cols)
        stmts.append(Stmt(
            f"{lbl} refresh current_ columns (Type 6)",
            f"MERGE INTO {tgt} AS \"t\" USING {src} ON {on} "
            f"WHEN MATCHED AND ({diff}) THEN UPDATE SET "
            f"{', '.join(q(c.name) + ' = ' + sc(c.silver) for c in current_cols)}"))
    return stmts


def _unknown_nk(ct: CType) -> str:
    if ct.is_numeric:
        return "-1"
    if ct.is_temporal:
        return "__LOWDATE()"
    if ct.base == "boolean":
        return "FALSE"
    return "'-1'"


def _history_loads(d: Design, g: GTable) -> list[Stmt]:
    """Type 4: tracked columns keep their history in <dim>_history."""
    hist = qt("gold", g.history)
    dim = qt("gold", g.name)
    nk, tracked = g.natural_key, g.tracked
    keys = ", ".join(q(k) for k in nk)
    on_s = " AND ".join(f'"k".{q(k)} = "s".{q(k)}' for k in nk)
    on_h = " AND ".join(f'"h".{q(k)} = "s".{q(k)}' for k in nk)
    on_c = " AND ".join(f'"c".{q(k)} = "s".{q(k)}' for k in nk)
    ctype_of = {c.name: c.ctype for c in g.columns}
    same_tracked = " AND ".join(same(f'"c".{q(t)}', f'"s".{q(t)}',
                                     text=ctype_of[t].base == "varchar") for t in tracked)
    eff = _effective_case(g)
    cols = [g.sk] + nk + tracked + ["effective_from", "effective_to", "is_current"]
    vals = [f'"k".{q(g.sk)}'] + [f'"s".{q(c)}' for c in nk + tracked] + \
        [eff, "__HIGHDATE()", "TRUE"]
    on_n = " AND ".join(f'"t".{q(k)} = "n".{q(k)}' for k in nk)
    return [
        Stmt(f"gold.{g.history} new versions",
             f"INSERT INTO {hist} ({', '.join(q(c) for c in cols)}) SELECT {', '.join(vals)} "
             f"FROM {qt('silver', g.silver)} AS \"s\" INNER JOIN {dim} AS \"k\" ON {on_s} "
             f"LEFT JOIN (SELECT {keys}, 1 AS \"seen\", MAX(CASE WHEN \"is_current\" = TRUE "
             f"THEN \"effective_from\" END) AS \"cur_from\" FROM {hist} GROUP BY {keys}) AS \"h\" "
             f"ON {on_h} WHERE "
             + " AND ".join(f'"s".{q(k)} IS NOT NULL' for k in nk)
             + f" AND NOT EXISTS (SELECT 1 FROM {hist} AS \"c\" WHERE {on_c} AND "
             f"\"c\".\"is_current\" = TRUE AND {same_tracked})"),
        Stmt(f"gold.{g.history} close old versions",
             f"MERGE INTO {hist} AS \"t\" USING (SELECT {keys}, MAX(\"effective_from\") AS "
             f"\"new_from\" FROM {hist} WHERE \"is_current\" = TRUE GROUP BY {keys} HAVING "
             f"COUNT(*) > 1) AS \"n\" ON {on_n} AND \"t\".\"is_current\" = TRUE AND "
             f"\"t\".\"effective_from\" < \"n\".\"new_from\" WHEN MATCHED THEN UPDATE SET "
             f"\"effective_to\" = \"n\".\"new_from\", \"is_current\" = FALSE"),
    ]


def fact_base_where(d: Design, g: GTable) -> list[str]:
    """Rows a fact load must leave out: empty grain keys, and orphans when there is no
    unknown member. They stay in silver so the source checks report them."""
    conds: list[str] = []
    if g.grain:
        conds += [f'"s".{q(k)} IS NOT NULL' for k in g.grain if k not in g.grain_expr]
    if not d.unknown_member:
        conds += [f'"{f"d{i}"}".{q(lk.dim_sk)} IS NOT NULL'
                  for i, lk in enumerate(g.links, start=1)]
    return conds


def _sum_arg(col: str, j) -> str:
    """Integers are summed as BIGINT: SUM(int) is an int on SQL Server and can overflow."""
    return f"CAST({q(col)} AS BIGINT)" if col in j.widen else q(col)


def _window_source(d: Design, g: GTable, table, existing: str, carry: list[str]) -> str:
    """The silver rows worth comparing when a fact only compares its last N days.

    Kept: rows not loaded yet; rows with an empty own date (first of window_dates) or any
    date inside the window, in the source or as loaded; rows loaded on the unknown member
    that name a member (it may have arrived); zeroed rows that have amounts again. The
    window is counted back from the newest loaded date (never past today), so a source
    that stopped growing still gets its latest rows compared. `carry` names loaded columns
    handed on as "dw_o_<name>", so the fact is not joined a second time."""
    own = q(g.window_dates[0])
    start = (f'(SELECT __ADDDAYS(CAST(COALESCE(MAX("m".{own}), {g.window_today}) AS DATE), '
             f'-{g.window_days}) AS "dw_from" FROM {existing} AS "m" '
             f'WHERE "m".{own} < __ADDDAYS({g.window_today}, 1))')
    by_name = {c.name: c for c in g.columns}
    keep = [f'"w".{q(g.grain[0])} IS NULL', f'"w".{own} IS NULL',
            f'"{by_name[g.window_dates[0]].src}".{q(by_name[g.window_dates[0]].silver)} IS NULL']
    for n in g.window_dates:
        c = by_name[n]
        keep += [f'"{c.src}".{q(c.silver)} >= "c"."dw_from"', f'"w".{q(n)} >= "c"."dw_from"']
    joins = [f'LEFT JOIN {table("silver", j.silver)} AS "h" ON '
             + " AND ".join(f'"h".{q(a)} = "{j.src}".{q(b)}' for a, b in j.on)
             for j in g.joins if j.alias == "h"]
    joins.append(f'LEFT JOIN {existing} AS "w" ON '
                 + " AND ".join(f'"w".{q(k)} = {_grain_src(g, k)}' for k in g.grain))
    joins.append(f'CROSS JOIN {start} AS "c"')
    for i, lk in enumerate(g.links, start=1):
        if not d.unknown_member:
            break
        pairs = lk.pairs or [(lk.silver_col, lk.dim_nk)]
        unknowns = lk.unknown_values or [lk.unknown_value] * len(pairs)
        where = " AND ".join(f"{q(nk)} = {u}" for (_, nk), u in zip(pairs, unknowns))
        joins.append(f'CROSS JOIN (SELECT MIN({q(lk.dim_sk)}) AS "dw_unknown" FROM '
                     f'{table("gold", lk.dim)} WHERE {where}) AS "w{i}"')
        named = " AND ".join(f'"{lk.src}".{q(col)} IS NOT NULL' for col, _ in pairs)
        # empty: loaded before the fact had this key
        keep.append(f'(("w".{q(lk.key_col)} = "w{i}"."dw_unknown" OR "w".{q(lk.key_col)} IS NULL) '
                    f'AND {named})')
    for n in g.zero_missing:
        c = by_name[n]
        keep.append(f'("w".{q(n)} = 0 AND "{c.src}".{q(c.silver)} <> 0)')
    cols = ", ".join(['"s".*'] + [f'"w".{q(n)} AS {q("dw_o_" + n)}' for n in carry])
    return (f'(SELECT {cols} FROM {table("silver", g.silver)} AS "s" {" ".join(joins)} '
            f'WHERE {" OR ".join(keep)})')


def fact_select(d: Design, g: GTable, table=qt, extra_where: list[str] | None = None,
                existing: str | None = None, source: str | None = None
                ) -> tuple[list[str], str]:
    """Column list and SELECT that resolves dimension keys for a fact or bridge.

    `table(schema, name)` renders table references (dbt swaps in ref()). A line fact
    with its header folded in joins the header's silver view as "h"; a header fact with
    its lines summed joins a grouped subquery of the lines as "l".

    `existing` is the fact table itself when rows already loaded are being updated. "As of
    load" keys (Link.sticky) then keep their value while the row points at the same
    member, and an append-only fact keeps every column, except keys that pointed at the
    unknown member. A fact with a compare window then reads only the rows worth comparing
    (and rows not loaded yet). `source` replaces the silver view read as "s".
    """
    hold = existing is not None and bool(g.grain) and \
        (g.append_only or any(lk.sticky for lk in g.links))
    windowed = existing is not None and bool(g.window_days)
    if windowed:
        carry = [g.grain[0]] + _fact_value_columns(g) if hold else []
        source = _window_source(d, g, table, existing, carry)

    def loaded(name: str) -> str:       # a column of the row as it is in the fact now
        return f'"s".{q("dw_o_" + name)}' if windowed else f'"o".{q(name)}'
    links_by_key = {lk.key_col: lk for lk in g.links}
    held: dict[str, str] = {}           # key column -> condition to keep the loaded key
    joins, sel = [], []
    for j in g.joins:
        on = " AND ".join(f'"{j.alias}".{q(a)} = "{j.src}".{q(b)}' for a, b in j.on)
        if j.sums or j.count_as or j.maxes:
            keys = [a for a, _ in j.on]
            parts = [q(k) for k in keys] + [f"SUM({_sum_arg(c, j)}) AS {q(o)}" for c, o in j.sums]
            parts += [f"MAX({q(c)}) AS {q(c)}" for c in j.maxes]
            if j.count_as:
                parts.append(f"COUNT(*) AS {q(j.count_as)}")
            src = (f"(SELECT {', '.join(parts)} FROM {table('silver', j.silver)} "
                   f"GROUP BY {', '.join(q(k) for k in keys)})")
        else:
            src = table("silver", j.silver)
        joins.append(f'LEFT JOIN {src} AS "{j.alias}" ON {on}')
    if hold:
        if not windowed:
            on = " AND ".join(f'"o".{q(k)} = {_grain_src(g, k)}' for k in g.grain)
            joins.append(f'LEFT JOIN {existing} AS "o" ON {on}')
        for i, lk in enumerate(g.links, start=1):
            if not lk.sticky:
                continue
            via = links_by_key[lk.sticky]
            joins.append(f"LEFT JOIN {table('gold', via.dim)} AS \"od{i}\" ON "
                         f'"od{i}".{q(via.dim_sk)} = {loaded(via.key_col)}')
            vpairs = via.pairs or [(via.silver_col, via.dim_nk)]
            if g.append_only:
                vunk = via.unknown_values or [via.unknown_value] * len(vpairs)
                is_unknown = " AND ".join(f'"od{i}".{q(nk)} = {u}'
                                          for (_, nk), u in zip(vpairs, vunk))
                held[lk.key_col] = (f'"od{i}".{q(via.dim_sk)} IS NOT NULL '
                                    f'AND NOT ({is_unknown})')
            else:
                held[lk.key_col] = " AND ".join(f'"od{i}".{q(nk)} = "{via.src}".{q(col)}'
                                                for col, nk in vpairs)
                if lk.dim_history and g.asof:
                    # The date picks the version; only a row without one holds what it had.
                    held[lk.key_col] += f' AND "{g.asof_src}".{q(g.asof)} IS NULL'
    frozen = f'{loaded(g.grain[0])} IS NOT NULL' if hold and g.append_only else None

    def keep(name: str, expr: str) -> str:
        cond = held.get(name) or frozen
        return f'CASE WHEN {cond} THEN {loaded(name)} ELSE {expr} END' if cond else expr
    for i, lk in enumerate(g.links, start=1):
        dk, uk = f"d{i}", f"u{i}"
        pairs = lk.pairs or [(lk.silver_col, lk.dim_nk)]
        unknowns = lk.unknown_values or [lk.unknown_value] * len(pairs)
        on = " AND ".join(f'"{dk}".{q(nk)} = "{lk.src}".{q(col)}' for col, nk in pairs)
        if lk.dim_history:
            if g.asof:      # version valid on the as-of date; current one if the date is empty
                a = f'"{g.asof_src}".{q(g.asof)}'
                on += (f' AND (({a} >= "{dk}"."effective_from" AND {a} < "{dk}"."effective_to")'
                       f' OR ({a} IS NULL AND "{dk}"."is_current" = TRUE))')
            else:
                on += f' AND "{dk}"."is_current" = TRUE'
        joins.append(f"LEFT JOIN {table('gold', lk.dim)} AS \"{dk}\" ON {on}")
        if d.unknown_member:
            u_where = " AND ".join(f"{q(nk)} = {val}"
                                   for (_, nk), val in zip(pairs, unknowns))
            dim_g = d.gold_by_name(lk.dim)
            u_cols = q(lk.dim_sk) + (f", {q(dim_g.durable_key)}" if dim_g is not None and
                                     dim_g.durable_key else "")
            joins.append(f"LEFT JOIN (SELECT {u_cols} FROM {table('gold', lk.dim)} WHERE "
                         f"{u_where}) AS \"{uk}\" ON 1 = 1")
            found = f'COALESCE("{dk}".{q(lk.dim_sk)}, "{uk}".{q(lk.dim_sk)})'
        else:
            found = f'"{dk}".{q(lk.dim_sk)}'
        sel.append(f"{keep(lk.key_col, found)} AS {q(lk.key_col)}")
    for c in g.columns:
        if c.role == "key":
            continue
        if c.role == "date_key":
            alias, col = g.date_src[c.name]
            src = col if alias == "=" else f'"{alias}".{q(col)}'
            expr = f"COALESCE(__DATEKEY({src}), -1)"
        elif c.role == "durable":
            i = next(n for n, lk in enumerate(g.links, start=1) if lk.key_col == c.silver)
            dur = d.gold_by_name(g.links[i - 1].dim).durable_key
            expr = f'COALESCE("d{i}".{q(dur)}, "u{i}".{q(dur)})' if d.unknown_member \
                else f'"d{i}".{q(dur)}'
            if held.get(c.silver):          # moves together with its version key
                expr = f'CASE WHEN {held[c.silver]} THEN {loaded(c.name)} ELSE {expr} END'
                sel.append(f"{expr} AS {q(c.name)}")
                continue
        elif c.role == "audit":
            expr = f'(SELECT MAX("audit_key") FROM {table("gold", "dim_audit")})'
        elif c.expr:
            expr = c.expr
        else:
            expr = f'"{c.src}".{q(c.silver)}'
        if c.name not in g.grain:
            expr = keep(c.name, expr)
        sel.append(f"{expr} AS {q(c.name)}")
    cols = [lk.key_col for lk in g.links] + [c.name for c in g.columns if c.role != "key"]
    where = fact_base_where(d, g) + list(extra_where or [])
    tail = f" WHERE {' AND '.join(where)}" if where else ""
    source = source or table("silver", g.silver)
    return cols, (f"SELECT {', '.join(sel)} FROM {source} AS \"s\" "
                  f"{' '.join(joins)}{tail}")


def fact_load(d: Design, g: GTable) -> Stmt:
    """Append new fact (or bridge) rows, resolving dimension keys."""
    tgt = qt("gold", g.name)
    if g.grain:
        on = " AND ".join(f'"f".{q(k)} = {_grain_src(g, k)}' for k in g.grain)
    else:           # no declared grain: a row counts as loaded when every column matches
        on = " AND ".join(same(f'"f".{q(c.name)}', f'"{c.src}".{q(c.silver)}',
                               text=c.ctype.base == "varchar")
                          for c in g.columns if c.silver and not c.expr
                          and c.role not in ("date_key", "durable"))
    new = f"NOT EXISTS (SELECT 1 FROM {tgt} AS \"f\" WHERE {on})" if on else None
    extra, source = ([new] if new else []), None
    if new and g.grain:
        # The grain is all on "s", so loaded rows drop out before any dimension is joined.
        extra, source = [], f'(SELECT "s".* FROM {qt("silver", g.silver)} AS "s" WHERE {new})'
    cols, select = fact_select(d, g, extra_where=extra, source=source)
    return Stmt(f"gold.{g.name} append",
                f"INSERT INTO {tgt} ({', '.join(q(c) for c in cols)}) {select}")


def _grain_src(g: GTable, k: str) -> str:
    """The source-side expression of a grain column ("s".col, or the snapshot date)."""
    return g.grain_expr.get(k, f'"s".{q(k)}')


def fact_changed(g: GTable, t: str, n: str) -> str:
    """Condition: the loaded row `t` differs from the fresh row `n` (audit key aside)."""
    types = {c.name: c.ctype for c in g.columns}
    names = [x for x in _fact_value_columns(g)
             if not any(c.name == x and c.role == "audit" for c in g.columns)]
    return " OR ".join(changed(f'"{t}".{q(x)}', f'"{n}".{q(x)}',
                               text=(x in types and types[x].base == "varchar")) for x in names)


def _fact_value_columns(g: GTable) -> list[str]:
    return list(dict.fromkeys([lk.key_col for lk in g.links] +
                              [c.name for c in g.columns if c.name not in g.grain]))


def fact_upsert(d: Design, g: GTable) -> list[Stmt]:
    """Update rows already loaded whose source values, or dimension keys, changed. New rows
    are appended by fact_load afterwards. This is what makes corrections, ship dates that
    arrive later and dimension members that arrive after their facts show up."""
    if g.load_mode != "upsert" or not g.grain:
        return []
    names = _fact_value_columns(g)
    if not [n for n in names if not any(c.name == n and c.role == "audit" for c in g.columns)]:
        return []
    if g.append_only and not g.links:
        return []
    tgt = qt("gold", g.name)
    _, select = fact_select(d, g, existing=tgt)
    on = " AND ".join(f'"t".{q(k)} = "s".{q(k)}' for k in g.grain)
    return [Stmt(f"gold.{g.name} update changed rows",
                 f"MERGE INTO {tgt} AS \"t\" USING ({select}) AS \"s\" ON {on} "
                 f"WHEN MATCHED AND ({fact_changed(g, 't', 's')}) THEN UPDATE SET "
                 f"{', '.join(q(n) + ' = ' + sc(n) for n in names)}")]


RELOAD_FROM, RELOAD_TO = "DATE '0001-01-01'", "DATE '0001-01-02'"


def fact_reload(d: Design, g: GTable) -> list[Stmt]:
    """Bring the loaded rows of a date range back in line with silver, whatever the compare
    window or append-only setting says, and add missing ones. Nothing is deleted. The range is
    two marker dates that the caller swaps for real ones (see ops.py)."""
    if not g.reload_date:
        return []
    src, col = g.reload_date
    header = "".join(f' LEFT JOIN {qt("silver", j.silver)} AS "h" ON '
                     + " AND ".join(f'"h".{q(a)} = "{j.src}".{q(b)}' for a, b in j.on)
                     for j in g.joins if j.alias == "h") if src == "h" else ""
    rows = (f'(SELECT "s".* FROM {qt("silver", g.silver)} AS "s"{header} WHERE '
            f'CAST("{src}".{q(col)} AS DATE) BETWEEN {RELOAD_FROM} AND {RELOAD_TO})')
    whole = replace(g, window_days=None, append_only=False)
    tgt = qt("gold", g.name)
    names = _fact_value_columns(g)
    on = " AND ".join(f'"t".{q(k)} = "s".{q(k)}' for k in g.grain)
    out = []
    if fact_changed(g, "t", "s"):
        _, select = fact_select(d, whole, existing=tgt, source=rows)
        out.append(Stmt(f"gold.{g.name} reload a date range",
                        f"MERGE INTO {tgt} AS \"t\" USING ({select}) AS \"s\" ON {on} "
                        f"WHEN MATCHED AND ({fact_changed(g, 't', 's')}) THEN UPDATE SET "
                        f"{', '.join(q(n) + ' = ' + sc(n) for n in names)}"))
    return out


def gone_rows_where(g: GTable, alias: str, table=qt) -> str:
    """Loaded rows whose source row is gone. An empty source is read as a failed extract,
    never as "everything was deleted"."""
    silver = table("silver", g.silver)
    on = " AND ".join(f'"x".{q(k)} = "{alias}".{q(k)}' for k in g.grain)
    return (f'EXISTS (SELECT 1 FROM {silver} AS "e") AND NOT EXISTS '
            f'(SELECT 1 FROM {silver} AS "x" WHERE {on})')


def fact_zero_missing(g: GTable) -> list[Stmt]:
    """Full-copy sources: amounts of rows that left the source go to zero (the row stays, so
    keys and history are not lost)."""
    if not g.zero_missing or not g.grain:
        return []
    tgt = qt("gold", g.name)
    keys = ", ".join(f'"f".{q(k)}' for k in g.grain)
    on = " AND ".join(f'"t".{q(k)} = "s".{q(k)}' for k in g.grain)
    diff = " OR ".join(f"{tc(c)} <> 0" for c in g.zero_missing)
    return [Stmt(f"gold.{g.name} zero rows gone from the source",
                 f'MERGE INTO {tgt} AS "t" USING (SELECT {keys} FROM {tgt} AS "f" WHERE '
                 f'{gone_rows_where(g, "f")}) AS "s" ON {on} WHEN MATCHED AND ({diff}) '
                 f"THEN UPDATE SET {', '.join(q(c) + ' = 0' for c in g.zero_missing)}")]


def fact_delete_filtered(d: Design, g: GTable, table=qt, target: str | None = None
                         ) -> list[Stmt]:
    """Loaded rows that a filter rule now removes. A rebuild would not have them. A row that
    is only absent from bronze is left to the rules for missing rows. Snapshot facts that keep
    a row per load date keep their history."""
    if not g.grain or g.grain_expr:
        return []
    s = d.view(g.silver)
    keys = filtered_keys(s, g.grain, table)
    if not keys:
        return []
    on = " AND ".join(f'"t".{q(k)} = "s".{q(k)}' for k in g.grain)
    return [Stmt(f"gold.{g.name} remove filtered rows",
                 f'MERGE INTO {target or qt("gold", g.name)} AS "t" USING ({keys}) AS "s" '
                 f"ON {on} WHEN MATCHED THEN DELETE")]


def gold_loads(d: Design) -> list[tuple[GTable, list[Stmt]]]:
    """Dimensions first, then facts and bridges."""
    out = [(g, dim_loads(d, g)) for g in d.gold if g.is_dim]
    if d.audit_dim:
        out.insert(0, (GTable(key="#audit", kind="audit", name="dim_audit", silver="",
                              columns=[]), [audit_insert()]))
    out += [(g, fact_upsert(d, g) + fact_delete_filtered(d, g) + fact_zero_missing(g) +
             [fact_load(d, g)])
            for g in d.gold if not g.is_dim]
    return out


# ---------------------------------------------------------------- dim_date
def _date_range(start: int | None, end: int | None) -> tuple[str, str]:
    cfg = settings()["date_dimension"]
    return f"{start or cfg['start_year']}-01-01", f"{end or cfg['end_year']}-12-31"


def dim_date_select(target: str, start: int | None = None, end: int | None = None,
                    with_unknown: bool = True) -> str:
    """SELECT producing every dim_date row (plus the -1 unknown row) for one target."""
    a, b = _date_range(start, end)
    # One digit table per decimal place, so the numbers always reach the last day.
    last = (date.fromisoformat(b) - date.fromisoformat(a)).days
    places = "abcdefg"[:max(5, len(str(last)))]
    offset = " + ".join(f"{p}.v" + (f" * {10 ** i}" if i else "") for i, p in enumerate(places))
    # SQL Server may add the days before it filters, so numbers past the end must not overflow.
    step = offset if len(places) == 5 else f"CASE WHEN {offset} <= {last} THEN {offset} END"
    digits = "\n    CROSS JOIN ".join(
        f"(VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)) AS {p}(v)" for p in places)
    unknown = ("SELECT -1 AS date_key, NULL AS full_date, NULL AS year, NULL AS quarter, "
               "NULL AS month, 'Unknown' AS month_name, NULL AS day_of_month, "
               "NULL AS day_of_week, 'Unknown' AS day_name, NULL AS is_weekend\nUNION ALL\n")
    if target in ("tsql", "fabric"):
        unknown = unknown.replace("NULL AS full_date", "CAST(NULL AS DATE) AS full_date")
        months = " ".join(f"WHEN {i} THEN '{m}'" for i, m in enumerate(
            ["January", "February", "March", "April", "May", "June", "July", "August",
             "September", "October", "November", "December"], start=1))
        days = " ".join(f"WHEN {i} THEN '{d}'" for i, d in enumerate(
            ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]))
        body = f"""SELECT
    CAST(CONVERT(CHAR(8), dt, 112) AS INT) AS date_key,
    dt AS full_date,
    YEAR(dt) AS year,
    DATEPART(QUARTER, dt) AS quarter,
    MONTH(dt) AS month,
    CASE MONTH(dt) {months} END AS month_name,
    DAY(dt) AS day_of_month,
    DATEDIFF(DAY, CAST('19000101' AS DATE), dt) % 7 + 1 AS day_of_week,   -- 1 = Monday
    CASE DATEDIFF(DAY, CAST('19000101' AS DATE), dt) % 7 {days} END AS day_name,
    CAST(CASE WHEN DATEDIFF(DAY, CAST('19000101' AS DATE), dt) % 7 >= 5 THEN 1 ELSE 0 END AS BIT)
        AS is_weekend
FROM (
    SELECT DATEADD(DAY, {step},
                   CAST('{a}' AS DATE)) AS dt
    FROM {digits}
    WHERE {offset}
          <= DATEDIFF(DAY, CAST('{a}' AS DATE), CAST('{b}' AS DATE))
) AS days"""
    elif target == "spark":
        body = f"""SELECT
    CAST(DATE_FORMAT(dt, 'yyyyMMdd') AS INT) AS date_key,
    dt AS full_date,
    YEAR(dt) AS year,
    QUARTER(dt) AS quarter,
    MONTH(dt) AS month,
    DATE_FORMAT(dt, 'MMMM') AS month_name,
    DAYOFMONTH(dt) AS day_of_month,
    WEEKDAY(dt) + 1 AS day_of_week,                                       -- 1 = Monday
    DATE_FORMAT(dt, 'EEEE') AS day_name,
    WEEKDAY(dt) >= 5 AS is_weekend
FROM (SELECT EXPLODE(SEQUENCE(DATE'{a}', DATE'{b}', INTERVAL 1 DAY)) AS dt) AS days"""
    else:
        body = f"""SELECT
    CAST(STRFTIME(dt, '%Y%m%d') AS INTEGER) AS date_key,
    CAST(dt AS DATE) AS full_date,
    YEAR(dt) AS year,
    QUARTER(dt) AS quarter,
    MONTH(dt) AS month,
    MONTHNAME(dt) AS month_name,
    DAY(dt) AS day_of_month,
    ISODOW(dt) AS day_of_week,                                            -- 1 = Monday
    DAYNAME(dt) AS day_name,
    ISODOW(dt) >= 6 AS is_weekend
FROM GENERATE_SERIES(DATE '{a}', DATE '{b}', INTERVAL 1 DAY) AS days(dt)"""
    return (unknown if with_unknown else "") + body


def dim_date_load(target: str, start: int | None = None, end: int | None = None) -> str:
    """Idempotent load of gold.dim_date: inserts only dates that are missing."""
    tbl = qtable("gold", "dim_date", target)
    cols = ", ".join(qtarget(c[0], target) for c in DATE_COLUMNS)
    key = qtarget("date_key", target)
    return (f"INSERT INTO {tbl} ({cols})\nSELECT {cols} FROM (\n"
            f"{dim_date_select(target, start, end)}\n) AS src\n"
            f"WHERE NOT EXISTS (SELECT 1 FROM {tbl} AS x WHERE x.{key} = src.{key});")
