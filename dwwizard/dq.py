"""Step 6: data quality checks.

Checks are generated from the design, the user can switch them off, change
severity, or add their own with the point-and-click builder. Every check
renders to one "failing rows" query; the SQL checks, dbt singular tests and
Great Expectations UnexpectedRowsExpectation all reuse it.
"""
from __future__ import annotations

import json
import re

from .design import CType, Design, unknown_literal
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
    for s in d.silver:
        out[f"silver.{s.name}"] = {c.name: c.ctype for c in s.columns}
    for g in d.gold:
        out[f"gold.{g.name}"] = {c.name: c.ctype for c in g.columns}
    return out


# ---------------------------------------------------------------- generation
def suggest_checks(d: Design, sample_values: dict[str, list[str]] | None = None) -> list[Check]:
    """Default checks from the model.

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

    silver = {s.name: s for s in d.silver}
    for g in d.gold:
        t = f"gold.{g.name}"
        add(t, "row_count", min="1", severity="warn", description="Table is not empty")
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
                if s and dim and not dim.junk_cols:     # junk / mini dims link on labels
                    for col, nk in (lk.pairs or [(lk.silver_col, lk.dim_nk)]):
                        tail = (" (else it maps to the unknown member)" if d.unknown_member
                                else " (else the row is dropped)")
                        add(f"silver.{src_view}", "relationship", [col],
                            ref_table=f"silver.{dim.silver}", ref_column=nk,
                            severity="warn",
                            description=f"Source value {col} has a match in {dim.silver}.{nk}{tail}")
            if g.grain:
                add(t, "unique", g.grain, description="One row per grain")
            w = next((c.name for c in g.columns if c.name.lower().startswith("weighting_factor")), None)
            if g.kind == "bridge" and w and g.bridge_group:
                add(t, "sums_to_one", [w] + g.bridge_group,
                    description=f"{w} adds up to 1 per {', '.join(g.bridge_group)}")
            for col, key in g.date_keys:
                add(t, "relationship", [key], ref_table="gold.dim_date", ref_column="date_key",
                    description=f"{key} exists in dim_date")
                add(t, "freshness", [col], max_age_days=2, severity="warn", enabled=False,
                    description="Newest row is less than 2 days old (turn on for production)")
            for c in g.columns:
                if c.role == "measure" and c.ctype.is_numeric and \
                        re.search(r"amount|cost|price|miles|weight|quantity|fee",
                                  standardize(c.name)):
                    add(t, "range", [c.name], min="0", severity="warn",
                        description="Not negative")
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
def failing_rows_sql(c: Check, d: Design) -> str:
    """SELECT returning rows that break the check (DuckDB syntax, placeholders)."""
    t = _qtable(c.table)
    cols = c.columns
    types = column_types(d).get(c.table, {})
    if c.kind == "not_null":
        cond = " OR ".join(f"{q(x)} IS NULL" for x in cols)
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
        parts.append(f"-- {c.id}: {describe(c)} [{c.severity}]\n"
                     f"SELECT '{c.id}' AS check_id, '{c.severity}' AS severity, failures\n"
                     f"FROM (\n{inner}\n) AS chk;")
    return "\n\n".join(parts) + "\n"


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
        if c.kind == "not_null" and len(c.columns) == 1:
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
            if c.kind in ("not_null",) and len(c.columns) == 1:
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
