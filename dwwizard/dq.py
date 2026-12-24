"""Step 6: data quality checks.

Checks are generated from the design, the user can switch them off, change
severity, or add their own with the point-and-click builder. Every check
renders to one "failing rows" query; the SQL checks, dbt singular tests and
Great Expectations UnexpectedRowsExpectation all reuse it.
"""
from __future__ import annotations

import json
import re

from .design import PLANNED, CType, Design, unknown_literal
from .naming import standardize
from .options import DQ_FRAMEWORKS
from .project import Check, Project, Rule
from .sqlgen import bronze_value, finalize, lit, q, rule_condition

CHECK_KINDS = {
    "not_null": "Column is never empty",
    "unique": "Values (or a column combination) appear once",
    "relationship": "Every value exists in another table",
    "accepted_values": "Only listed values appear",
    "range": "Values stay between a minimum and a maximum",
    "freshness": "Newest value is recent",
    "row_count": "Table has a minimum (or maximum) number of rows",
    "condition": "Every row meets a condition",
}

# The five C's: what each asks, in the order people learn them.
AREAS = {
    "clean": ("Clean", "No empty, double, impossible or badly typed values"),
    "consistent": ("Consistent", "Tables agree with each other: every fact points at a real row"),
    "conformed": ("Conformed", "The same customer or product is one record in every source"),
    "current": ("Current", "The data is as recent as you need"),
    "comprehensive": ("Comprehensive", "Everything arrived: no missing rows or tables"),
}
AREA_OF = {"not_null": "clean", "unique": "clean", "accepted_values": "clean", "range": "clean",
           "condition": "clean", "converts": "clean", "relationship": "consistent",
           "sums_to_one": "consistent", "freshness": "current", "row_count": "comprehensive",
           "complete": "comprehensive"}


def area(c: Check) -> str:
    """Which of the five C's a check is about."""
    return c.area or AREA_OF[c.kind]


def _split(table: str) -> tuple[str, str]:
    schema, _, name = table.partition(".")
    return (schema, name) if name else ("gold", schema)


def _qtable(table: str) -> str:
    s, n = _split(table)
    return f"{q(s)}.{q(n)}"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80]


def column_types(d: Design) -> dict[str, dict[str, CType]]:
    out: dict[str, dict[str, CType]] = {}
    for s in d.views:
        out[f"silver.{s.name}"] = {c.name: c.ctype for c in s.columns}
    for g in d.gold:
        out[f"gold.{g.name}"] = {c.name: c.ctype for c in g.columns}
    return out


# ---------------------------------------------------------------- generation
def complete_keys(g) -> list[str]:
    """Columns that find a silver row back in gold. Empty: the table cannot be compared (its
    rows are combinations of labels, or it has no grain)."""
    if g.is_dim:
        return [] if g.junk_cols else list(g.natural_key)
    return [k for k in g.grain if k not in g.grain_expr]


def ages(p: Project) -> dict[str, int]:
    """How old each source's data may be, in days, where that was answered."""
    return {name: s.max_age_days for name, s in p.contracts.sources.items()
            if s.max_age_days and not s.any_age}


def overview(d: Design, p: Project) -> dict:
    """What step 6 shows around the checks: the five C's, the question per source, and what
    the wizard cannot know by itself."""
    from . import conform
    got = suggest_checks(d, ages={s.source: 1 for s in d.silver})
    by_source: dict[str, list[str]] = {}
    where = {f"gold.{g.name}": d.view(g.silver).source for g in d.gold} | \
        {f"silver.{s.name}": s.source for s in d.silver}
    for c in got:
        if c.kind == "freshness":
            by_source.setdefault(where[c.table], []).append(f"{c.table}.{c.columns[0]}")
    names = sorted({s.source for s in d.silver})
    return {"areas": [{"id": k, "name": n, "what": w} for k, (n, w) in AREAS.items()],
            "area_of": AREA_OF,
            "sources": [{"name": n, "dates": by_source.get(n, [])} for n in names],
            "shared": [s.name for s in d.shared], "apart": conform.unmatched_things(p)}


def fresh_column(d: Design, g) -> str | None:
    """The date that says how recent a fact is: its own first date, planned dates aside."""
    dates = [n for n, key in g.date_keys if g.date_src.get(key, ("", ""))[0] in ("s", "h")]
    return next((n for n in dates if not PLANNED.search(n.lower())), None)


def suggest_checks(d: Design, sample_values: dict[str, list[str]] | None = None,
                   ages: dict[str, int] | None = None) -> list[Check]:
    """Default checks from the model.

    ages: how old each source's data may be, in days (asked in step 6).

    sample_values: optional {"gold.dim_x.col": [distinct values]} from the
    sample test, used for accepted-values checks on lookups.
    """
    checks: list[Check] = []

    def add(table: str, kind: str, columns: list[str] | None = None, **kw) -> None:
        cols = columns or []
        cid = _slug(f"{kind}_{table}_{'_'.join(cols)}_{kw.get('ref_table', '')}")
        if any(c.id == cid for c in checks):
            return
        checks.append(Check(id=cid, table=table, kind=kind, columns=cols, **kw))

    silver = {s.name: s for s in d.views}
    for g in d.gold:
        t = f"gold.{g.name}"
        add(t, "row_count", min="1", severity="warn", description="Table is not empty")
        if complete_keys(g):
            add(t, "complete", complete_keys(g),
                severity="error" if d.unknown_member or g.is_dim else "warn",
                description=f"Every row of silver.{g.silver} arrived"
                + ("" if d.unknown_member or g.is_dim else
                   " (a row with no match in a dimension is left out)"))
        if g.is_dim:
            add(t, "not_null", [g.sk], description="Surrogate key is filled")
            add(t, "unique", [g.sk], description="Surrogate key is unique")
            if g.scd_type in (2, 6):
                add(t, "unique", g.natural_key + ["effective_from"],
                    description="One version per key per start date")
            else:
                add(t, "unique", g.natural_key, description="One row per natural key")
            if g.kind == "lookup" and sample_values:
                vals = sample_values.get(f"{t}.{g.natural_key[0]}")
                if vals:
                    if d.unknown_member:
                        nk_type = next(c.ctype for c in g.columns if c.name == g.natural_key[0])
                        vals = list(vals) + [unknown_literal(nk_type).strip("'")]
                    add(t, "accepted_values", [g.natural_key[0]], values=sorted(set(vals))[:500],
                        severity="warn", description="Codes seen in the sample data")
        else:
            for lk in g.links:
                add(t, "not_null", [lk.key_col], description=f"Every row has a {lk.dim} key")
                add(t, "relationship", [lk.key_col], ref_table=f"gold.{lk.dim}",
                    ref_column=lk.dim_sk, description=f"Key exists in {lk.dim}")
                src_view = lk.src_silver or g.silver      # a folded header's own view
                s = silver.get(src_view)
                dim = d.gold_by_name(lk.dim)
                if lk.own_col:      # one thing from several sources: look in its own source
                    add(f"silver.{src_view}", "relationship", [lk.own_col],
                        ref_table=f"silver.{lk.own_view}", ref_column=lk.own_key, severity="warn",
                        description=f"Source value {lk.own_col} has a match in "
                        f"{lk.own_view}.{lk.own_key}")
                elif s and dim and not dim.junk_cols:     # junk / mini dims link on labels
                    for col, nk in (lk.pairs or [(lk.silver_col, lk.dim_nk)]):
                        tail = (" (else it maps to the unknown member)" if d.unknown_member
                                else " (else the row is dropped)")
                        add(f"silver.{src_view}", "relationship", [col],
                            ref_table=f"silver.{dim.silver}", ref_column=nk,
                            severity="warn",
                            description=f"Source value {col} has a match in {dim.silver}.{nk}{tail}")
            if g.grain:
                add(t, "unique", g.grain, area="consistent", description="One row per grain")
            w = next((c.name for c in g.columns if c.name.lower().startswith("weighting_factor")), None)
            if g.kind == "bridge" and w and g.bridge_group:
                add(t, "sums_to_one", [w] + g.bridge_group,
                    description=f"{w} adds up to 1 per {', '.join(g.bridge_group)}")
            for col, key in g.date_keys:
                add(t, "relationship", [key], ref_table="gold.dim_date", ref_column="date_key",
                    description=f"{key} exists in dim_date")
            for c in g.columns:
                if c.role == "measure" and c.ctype.is_numeric and \
                        re.search(r"amount|cost|price|miles|weight|quantity|fee",
                                  standardize(c.name)):
                    add(t, "range", [c.name], min="0", severity="warn",
                        description="Not negative")
            age = (ages or {}).get(s.source) if (s := silver.get(g.silver)) else None
            when = fresh_column(d, g)
            if age and when and g.kind == "fact":
                add(t, "freshness", [when], max_age_days=age, severity="warn",
                    description=f"{s.source}: the newest {when} is less than "
                    f"{age} day{'' if age == 1 else 's'} old")
    dated = {c.table for c in checks if c.kind == "freshness"}
    fed = {silver[g.silver].source for g in d.gold if f"gold.{g.name}" in dated}
    for s in d.silver:              # a source with no facts: its last-changed columns
        age = (ages or {}).get(s.source)
        if age and s.source not in fed and s.order_by and s.col(s.order_by).ctype.is_temporal:
            add(f"silver.{s.name}", "freshness", [s.order_by], max_age_days=age, severity="warn",
                description=f"{s.source}: the newest {s.order_by} of {s.name} is less than "
                f"{age} day{'' if age == 1 else 's'} old")
    for s in d.shared:
        first = s.members[0]
        mid = s.natural_key[0]
        for m in s.members:
            v = f"silver.{m.view}"
            add(v, "unique", [mid], severity="warn", area="conformed",
                description=f"No two rows of {m.view} are the same {s.name}")
            parts = next(c.match.parts for c in d.view(m.view).columns if c.match)
            add(v, "not_null", [c.name for c in d.view(m.view).columns if c.bronze in parts],
                severity="warn", area="conformed",
                description=f"Every {s.name} of {m.view} has a value to match on")
            if m is not first:
                add(v, "relationship", [mid], ref_table=f"silver.{first.view}", ref_column=mid,
                    severity="warn", area="conformed",
                    description=f"Every {s.name} of {m.view} is also in {first.view}")
    for s in d.silver:
        for c in s.columns:
            if c.bronze in s.casts:
                add(f"silver.{s.name}", "converts", [c.name],
                    description=f"Every {c.bronze} value converts to {s.casts[c.bronze]}")
        if s.natural_key:
            add(f"silver.{s.name}", "not_null", s.natural_key,
                description="Natural key is filled in the source")
        required = [c.name for c in s.columns if c.bronze and not c.nullable
                    and c.name not in s.natural_key]
        if required:
            add(f"silver.{s.name}", "not_null", required,
                description="Columns declared NOT NULL in the source are filled")
    if d.date_dim:
        add("gold.dim_date", "unique", ["date_key"], description="One row per date")
    return checks


def validate_checks(checks: list[Check], d: Design) -> tuple[list[Check], list[str]]:
    """Drop checks whose table or columns are not in the current design."""
    types = column_types(d)
    if d.date_dim:
        types["gold.dim_date"] = {"date_key": CType("int")}
    ok, problems = [], []
    for c in checks:
        cols = types.get(c.table)
        missing = [x for x in c.columns if cols is None or x not in cols]
        ref_missing = c.kind == "relationship" and (
            c.ref_table not in types or c.ref_column not in types.get(c.ref_table, {}))
        if cols is None or missing or ref_missing:
            problems.append(f"Check '{describe(c)}' on {c.table} skipped: "
                            + ("table not in the design" if cols is None else
                               f"column {', '.join(missing)} not found" if missing else
                               f"{c.ref_table}.{c.ref_column} not found"))
            continue
        ok.append(c)
    return ok, problems


# ---------------------------------------------------------------- SQL
def _blank_counts(c: Check, ct: CType | None) -> bool:
    """Blank text recognizes nobody, so it counts as empty there."""
    return c.area == "conformed" and ct is not None and ct.base == "varchar"


def failing_rows_sql(c: Check, d: Design) -> str:
    """SELECT returning rows that break the check (DuckDB syntax, placeholders)."""
    t = _qtable(c.table)
    cols = c.columns
    types = column_types(d).get(c.table, {})
    if c.kind == "not_null":
        cond = " OR ".join(f"{q(x)} IS NULL" + (
            f" OR TRIM({q(x)}) = ''" if _blank_counts(c, types.get(x)) else "") for x in cols)
        return f"SELECT * FROM {t} WHERE {cond}"
    if c.kind == "unique":
        keys = ", ".join(q(x) for x in cols)
        return f"SELECT {keys}, COUNT(*) AS \"row_count\" FROM {t} GROUP BY {keys} " \
               f"HAVING COUNT(*) > 1"
    if c.kind == "relationship":
        col, rcol = q(cols[0]), q(c.ref_column or cols[0])
        return (f"SELECT \"c\".{col} FROM {t} AS \"c\" LEFT JOIN {_qtable(c.ref_table or '')} "
                f"AS \"p\" ON \"p\".{rcol} = \"c\".{col} WHERE \"c\".{col} IS NOT NULL AND "
                f"\"p\".{rcol} IS NULL")
    if c.kind == "accepted_values":
        ct = types.get(cols[0])
        vals = ", ".join(lit(v, ct) for v in c.values) or "NULL"
        return f"SELECT * FROM {t} WHERE {q(cols[0])} IS NOT NULL AND {q(cols[0])} NOT IN ({vals})"
    if c.kind == "range":
        ct = types.get(cols[0], CType("decimal", precision=18, scale=4))
        parts = []
        if c.min not in (None, ""):
            parts.append(f"{q(cols[0])} < {lit(c.min, ct)}")
        if c.max not in (None, ""):
            parts.append(f"{q(cols[0])} > {lit(c.max, ct)}")
        return f"SELECT * FROM {t} WHERE {' OR '.join(parts) or 'FALSE'}"
    if c.kind == "freshness":
        col = q(cols[0])
        return (f"SELECT MAX({col}) AS \"newest\" FROM {t} HAVING MAX({col}) IS NULL OR "
                f"MAX({col}) < __DAYSAGO({int(c.max_age_days or 1)})")
    if c.kind == "row_count":
        parts = []
        if c.min not in (None, ""):
            parts.append(f"COUNT(*) < {int(c.min)}")
        if c.max not in (None, ""):
            parts.append(f"COUNT(*) > {int(c.max)}")
        return f"SELECT COUNT(*) AS \"row_count\" FROM {t} HAVING {' OR '.join(parts) or 'FALSE'}"
    if c.kind == "condition":
        ct = types.get(cols[0], CType("varchar"))
        r = Rule(id=c.id, table="", kind="filter", column=cols[0], op=c.op, value=c.value,
                 values=c.values)
        return f"SELECT * FROM {t} WHERE NOT ({rule_condition(r, q(cols[0]), ct)})"
    if c.kind == "complete":
        g = d.gold_by_name(_split(c.table)[1])
        if g is None or not cols:
            return f"SELECT * FROM {t} WHERE FALSE"
        # An empty key cannot be stored in gold. The check on that key reports it.
        filled = " AND ".join(f'"s".{q(k)} IS NOT NULL' for k in cols)
        on = " AND ".join(f'"g".{q(k)} = "s".{q(k)}' for k in cols)
        keys = ", ".join(f'"s".{q(k)}' for k in cols)
        return (f'SELECT {keys} FROM {_qtable("silver." + g.silver)} AS "s" WHERE {filled} AND '
                f'NOT EXISTS (SELECT 1 FROM {t} AS "g" WHERE {on})')
    if c.kind == "sums_to_one":
        grp = ", ".join(q(x) for x in cols[1:])
        total = f"SUM(CAST({q(cols[0])} AS DOUBLE))"
        return (f"SELECT {grp}, {total} AS \"total\" FROM {t} GROUP BY {grp} "
                f"HAVING ABS({total} - 1) > 0.0001 AND {total} <> 0")   # 0: group removed at source
    if c.kind == "converts":
        s = next(x for x in d.silver if f"silver.{x.name}" == c.table)
        col = s.col(cols[0])
        if col is None or col.bronze not in s.casts:
            return f"SELECT * FROM {t} WHERE FALSE"         # the type was changed back
        raw = f'"b".{q(col.bronze)}'
        kind = next(ct.base for n, ct, _ in s.bronze_columns if n == col.bronze)
        filled = f"TRIM({raw}) <> ''" if kind == "varchar" else f"{raw} IS NOT NULL"
        return (f"SELECT {raw} FROM {q('bronze')}.{q(s.bronze_name)} AS \"b\" WHERE {filled} "
                f"AND {bronze_value(s, col.bronze)} IS NULL")
    raise ValueError(f"Unknown check kind {c.kind}")


def describe(c: Check) -> str:
    if c.description:
        return c.description
    cols = ", ".join(c.columns)
    text = {
        "not_null": f"{cols} is never empty",
        "unique": f"{cols} is unique",
        "relationship": f"{cols} exists in {c.ref_table}.{c.ref_column}",
        "accepted_values": f"{cols} is one of {', '.join(c.values)}",
        "range": f"{cols} between {c.min or '-inf'} and {c.max or '+inf'}",
        "freshness": f"newest {cols} under {c.max_age_days} days old",
        "row_count": f"row count between {c.min or 0} and {c.max or 'any'}",
        "condition": f"{cols} {c.op} {c.value or ', '.join(c.values)}",
        "converts": f"every {cols} value converts to its type",
        "complete": "every row of the source arrived",
        "sums_to_one": f"{c.columns[0] if c.columns else ''} adds up to 1 per "
                       f"{', '.join(c.columns[1:])}",
    }[c.kind]
    return " ".join(text.split())       # always one line: it is written into comments


def default_framework(output: str) -> str:
    return DQ_FRAMEWORKS[output][0]


# ---------------------------------------------------------------- renderers
def render_sql_checks(checks: list[Check], d: Design, target: str) -> str:
    """One query per check: check_id, severity, failures. Run after each load."""
    parts = []
    for c in checks:
        if not c.enabled:
            continue
        inner = finalize(f"SELECT COUNT(*) AS \"failures\" FROM ({failing_rows_sql(c, d)}) "
                         "AS \"f\"", target)
        # warehouse.py reads the five C's score from the last word of this line
        parts.append(f"-- {c.id}: {' '.join(describe(c).split())} [{c.severity}, {area(c)}]\n"
                     f"SELECT '{c.id}' AS check_id, '{c.severity}' AS severity, failures\n"
                     f"FROM (\n{inner}\n) AS chk;")
    return "\n\n".join(parts) + "\n"


def render_sql_gate(checks: list[Check], d: Design, target: str) -> str:
    """The SQL checks as one batch for SQL Server and Fabric Warehouse: each check runs once,
    the results come back, then the batch fails if an error check found failing rows.

    Only variables and VARCHAR: Fabric Warehouse has no NVARCHAR or table variables.
    """
    on = [c for c in checks if c.enabled]
    if target not in ("tsql", "fabric") or not on:
        return render_sql_checks(checks, d, target)
    out = ["SET NOCOUNT ON;"]
    for i, c in enumerate(on):
        inner = finalize(f"SELECT COUNT(*) AS \"failures\" FROM ({failing_rows_sql(c, d)}) "
                         "AS \"f\"", target)
        note = " ".join(describe(c).split())
        out.append(f"-- {c.id}: {note} [{c.severity}, {area(c)}]\nDECLARE @c{i} BIGINT;\n"
                   f"SET @c{i} = (\n{inner}\n);")
    out.append("\nUNION ALL\n".join(
        f"SELECT {lit(c.id)} AS check_id, {lit(c.severity)} AS severity, @c{i} AS failures"
        for i, c in enumerate(on)) + ";")
    errors = [(i, c) for i, c in enumerate(on) if c.severity == "error"]
    if errors:
        out.append("DECLARE @failed VARCHAR(8000);\nSET @failed = '';")
        out.append("\n".join(
            f"SET @failed = CONCAT(@failed, CASE WHEN @c{i} > 0 THEN CONCAT(' ', {lit(c.id)}, "
            f"' (', @c{i}, ')') ELSE '' END);" for i, c in errors))
        out.append("IF @failed <> '' SET @failed = LEFT(CONCAT('Data quality failed. Error "
                   "checks with failing rows:', @failed), 2000);")
        out.append("IF @failed <> '' BEGIN THROW 50001, @failed, 1; END;")
    return "\n\n".join(out) + "\n"


def render_dbt_tests(checks: list[Check], d: Design, ref) -> tuple[dict, dict[str, str]]:
    """Returns ({model: {column: [tests], "__model__": [tests]}}, {file_name: sql}).

    ref(table) -> jinja ref string for a gold/silver table name.
    """
    generic: dict = {}
    singular: dict[str, str] = {}
    for c in checks:
        if not c.enabled:
            continue
        schema, model = _split(c.table)
        model_name = f"{schema}_{model}" if schema == "silver" else model
        cfg = {"config": {"severity": c.severity}} if c.severity == "warn" else {}
        col = c.columns[0] if c.columns else None
        test = None
        if c.kind == "not_null" and len(c.columns) == 1 and c.area != "conformed":
            test = "not_null" if not cfg else {"not_null": cfg}
        elif c.kind == "unique" and len(c.columns) == 1:
            test = "unique" if not cfg else {"unique": cfg}
        elif c.kind == "relationship":
            rs, rm = _split(c.ref_table or "")
            to = f"ref('{rs + '_' + rm if rs == 'silver' else rm}')"
            test = {"relationships": {"arguments": {"to": to, "field": c.ref_column}, **cfg}}
        elif c.kind == "accepted_values" and col:
            test = {"accepted_values": {"arguments": {"values": c.values}, **cfg}}
        if test is not None and col:
            generic.setdefault(model_name, {}).setdefault(col, []).append(test)
            continue
        sql = failing_rows_sql(c, d)
        singular[f"{c.id}.sql"] = sql      # caller swaps table names for refs and translates
    return generic, singular


GX_SIMPLE = {
    "not_null": "ExpectColumnValuesToNotBeNull",
    "accepted_values": "ExpectColumnValuesToBeInSet",
    "range": "ExpectColumnValuesToBeBetween",
}


def render_gx(checks: list[Check], d: Design, target: str) -> str:
    """A Great Expectations (GX Core 1.x) script that builds one suite per table."""
    by_table: dict[str, list[Check]] = {}
    for c in checks:
        if c.enabled:
            by_table.setdefault(c.table, []).append(c)
    lines = [
        '"""Build Great Expectations suites for the warehouse (GX Core 1.x).',
        "",
        "Run: python build_suites.py  (creates or updates ./gx)",
        "Then add a data source and batch definitions for your warehouse connection",
        "and run a checkpoint. Severity is stored in each expectation's meta.",
        '"""',
        "import great_expectations as gx",
        "import great_expectations.expectations as gxe",
        "",
        'context = gx.get_context(mode="file")',
        "",
        "",
        "def suite(name):",
        "    try:",
        "        context.suites.delete(name)",
        "    except Exception:",
        "        pass",
        "    return context.suites.add(gx.ExpectationSuite(name=name))",
        "",
    ]
    for table, items in by_table.items():
        var = _slug(table)
        lines.append(f"\n# {table}")
        lines.append(f"{var} = suite({json.dumps(table.replace('.', '_'))})")
        for c in items:
            meta = json.dumps({"check_id": c.id, "severity": c.severity, "note": describe(c)})
            col = c.columns[0] if c.columns else None
            if c.kind == "not_null" and len(c.columns) == 1 and c.area != "conformed":
                lines.append(f"{var}.add_expectation(gxe.ExpectColumnValuesToNotBeNull("
                             f"column={json.dumps(col)}, meta={meta}))")
            elif c.kind == "unique" and len(c.columns) == 1:
                lines.append(f"{var}.add_expectation(gxe.ExpectColumnValuesToBeUnique("
                             f"column={json.dumps(col)}, meta={meta}))")
            elif c.kind == "unique":
                lines.append(f"{var}.add_expectation(gxe.ExpectCompoundColumnsToBeUnique("
                             f"column_list={json.dumps(c.columns)}, meta={meta}))")
            elif c.kind == "accepted_values":
                lines.append(f"{var}.add_expectation(gxe.ExpectColumnValuesToBeInSet("
                             f"column={json.dumps(col)}, value_set={json.dumps(c.values)}, "
                             f"meta={meta}))")
            elif c.kind == "range":
                lo = float(c.min) if c.min not in (None, "") else None
                hi = float(c.max) if c.max not in (None, "") else None
                lines.append(f"{var}.add_expectation(gxe.ExpectColumnValuesToBeBetween("
                             f"column={json.dumps(col)}, min_value={lo!r}, max_value={hi!r}, "
                             f"meta={meta}))")
            elif c.kind == "row_count":
                lo = int(c.min) if c.min not in (None, "") else None
                hi = int(c.max) if c.max not in (None, "") else None
                lines.append(f"{var}.add_expectation(gxe.ExpectTableRowCountToBeBetween("
                             f"min_value={lo!r}, max_value={hi!r}, meta={meta}))")
            else:
                sql = finalize(failing_rows_sql(c, d), target, pretty=False)
                schema, name = _split(c.table)
                own = finalize(f"SELECT * FROM {q(schema)}.{q(name)}", target, pretty=False)
                own_table = own[len("SELECT * FROM "):]
                sql = sql.replace(own_table, "{batch}", 1)
                lines.append(f"{var}.add_expectation(gxe.UnexpectedRowsExpectation("
                             f"unexpected_rows_query={json.dumps(sql)}, "
                             f"description={json.dumps(describe(c))}, meta={meta}))")
    lines.append('\nprint("Suites saved:", [s.name for s in context.suites.all()])')
    return "\n".join(lines) + "\n"


def frameworks_for(p: Project) -> list[str]:
    return DQ_FRAMEWORKS[p.output.output]
