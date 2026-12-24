"""Metrics and business questions: one definition, used in SQL, the design doc and Power BI.

`resolve(m, d, p)` is the one place that reads a Metric against a design. Everything else
(SQL, sentences, the Power BI model) starts from what it returns.

A column is written either as a fact column ("carrier_cost"), as a column of a linked
dimension ("dim_customer.city", "dim_date.month"), or, when a fact links one dimension more
than once, through the fact's key column ("origin_locations_key.city"). A plain
"dim_x.column" then means the first of those links.

Percent values are fractions: 0.25 is 25%.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from .design import CType, Design, GCol, GTable, STable
from .naming import singular, standardize
from .project import Metric, MetricFilter, Project, Question
from .sqlgen import DATE_COLUMNS, finalize, q, qt, rule_condition
from .suggest import measure_additivity

AGGREGATES = ("sum", "average", "min", "max", "count", "count_distinct")
COMBINED = ("ratio", "difference")
VALUE_OPS = ("=", "<>", ">", ">=", "<", "<=", "contains", "starts_with")
LIST_OPS = ("in", "not_in")
OP_WORDS = {"=": "is", "<>": "is not", ">": "is more than", ">=": "is at least",
            "<": "is less than", "<=": "is at most", "in": "is one of", "not_in": "is not one of",
            "is_null": "is empty", "not_null": "is filled in", "contains": "contains",
            "starts_with": "starts with"}
KIND_WORDS = {"sum": "Sum of", "average": "Average", "min": "Smallest", "max": "Largest",
              "count_distinct": "Number of different"}
_ID_ROLES = ("sk", "nk", "key", "date_key", "grain", "degenerate", "durable", "audit",
             "outrigger")
_DIM_ROLES = ("nk", "attribute", "previous", "current", "deleted")
_DATE_PARTS = ("year", "quarter", "month", "month_name", "day_name", "full_date", "is_weekend")


# ---------------------------------------------------------------- reading the design
@dataclass(frozen=True)
class ColumnRef:
    """One column as a metric sees it: on the fact, or on a dimension the fact links to."""
    table: str                      # gold fact
    column: str                     # actual column name, in the fact or in `dim`
    ctype: CType
    role: str                       # the gold column's role
    dim: Optional[str] = None       # gold dimension (or dim_date); None: a fact column
    key_col: Optional[str] = None   # fact column that joins to it
    dim_sk: Optional[str] = None    # dimension column it joins to
    link_role: Optional[str] = None     # "origin", "ship_date"... when linked more than once

    @property
    def path(self) -> str:
        if not self.dim:
            return self.column
        return f"{self.key_col if self.link_role else self.dim}.{self.column}"


@dataclass
class FilterRef:
    column: ColumnRef
    op: str
    value: Optional[str] = None
    values: list[str] = field(default_factory=list)


@dataclass
class Resolved:
    """A metric read against the design. Usable only when `problems` is empty."""
    metric: Metric
    table: str = ""                 # gold fact (empty for ratio and difference)
    column: Optional[ColumnRef] = None
    additivity: Optional[str] = None
    filters: list[FilterRef] = field(default_factory=list)
    top: Optional["Resolved"] = None
    bottom: Optional["Resolved"] = None
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def leaves(self) -> list["Resolved"]:
        """The aggregates this is computed from (itself, unless ratio or difference)."""
        if self.metric.kind not in COMBINED:
            return [self]
        return [x for side in (self.top, self.bottom) if side for x in side.leaves()]


def label(name: str) -> str:
    """A column or table name as words: CARRIER_COST -> Carrier cost."""
    text = standardize(name).replace("_", " ")
    return text[:1].upper() + text[1:]


def _plural(word: str) -> str:
    if singular(word) != word:
        return word
    if word.endswith(("s", "x", "ch", "sh")):
        return word + "es"
    if word.endswith("y") and word[-2:-1] not in "aeiou":
        return word[:-1] + "ies"
    return word + "s"


def table_label(name: str) -> str:
    """fact_load -> Loads."""
    words = re.sub(r"^(fact|dim|bridge)_", "", name.lower()).split("_")
    words[-1] = _plural(words[-1])
    return label("_".join(words))


def facts(d: Design) -> list[GTable]:
    return [g for g in d.gold if g.kind == "fact"]


def _fact(d: Design, name: str) -> Optional[GTable]:
    return next((g for g in facts(d) if g.name.lower() == (name or "").lower()), None)


def _named(cols, name: str):
    return next((c for c in cols if c.name == name), None) or \
        next((c for c in cols if c.name.lower() == name.lower()), None)


def _links(d: Design, g: GTable) -> list[tuple[str, str, str, str]]:
    """(dimension, fact key column, dimension key column, role words) for every join."""
    out = []
    for lk in g.links:
        role = lk.role or re.sub(r"_(key|sk)$", "", lk.key_col.lower())
        out.append((lk.dim, lk.key_col, lk.dim_sk, role))
    if d.date_dim:
        out += [("dim_date", key, "date_key", col) for col, key in g.date_keys]
    return out


def _dim_columns(d: Design, dim: str) -> list[tuple[str, CType, str]]:
    if dim == "dim_date":
        return [(n, t, "attribute" if n != "date_key" else "sk") for n, t, _ in DATE_COLUMNS]
    g = d.gold_by_name(dim)
    return [(c.name, c.ctype, c.role) for c in g.columns] if g else []


def find_column(d: Design, g: GTable, text: str) -> tuple[Optional[ColumnRef], str, str]:
    """(column, problem, note) for a column written as described at the top of this file."""
    text = (text or "").strip()
    if not text:
        return None, "No column picked", ""
    if "." not in text:
        c = _named(g.columns, text)
        if c is None:
            return None, f"Column {text} is not in {g.name}", ""
        return ColumnRef(g.name, c.name, c.ctype, c.role), "", ""
    prefix, name = text.split(".", 1)
    prefix = prefix.lower()
    if prefix == g.name.lower():
        return find_column(d, g, name)
    links = _links(d, g)
    hits = [x for x in links if x[1].lower() == prefix] or \
        [x for x in links if x[0].lower() == prefix]
    if not hits:
        through = [b.name for b in d.gold if b.kind == "bridge"
                   and any(lk.dim.lower() == prefix for lk in b.links)]
        if through:
            return None, (f"{table_label(g.name)} is linked to {table_label(prefix)} only through "
                          f"{through[0]}, which metrics do not follow"), ""
        if d.gold_by_name(prefix) is None and prefix != "dim_date":
            return None, f"Column {text}: {prefix} is not linked to {g.name}", ""
        return None, (f"{table_label(g.name)} has no link to {table_label(prefix)}, so it cannot be "
                      f"split or filtered by it ({g.name}, {prefix})"), ""
    dim, key_col, dim_sk, role = hits[0]
    col = next((x for x in _dim_columns(d, dim) if x[0].lower() == name.lower()), None)
    if col is None:
        return None, f"Column {name} is not in {dim}", ""
    same = [x for x in links if x[0] == dim]
    note = ""
    if len(same) > 1 and prefix == dim.lower():
        note = f"{g.name} links to {dim} {len(same)} times; using {label(role).lower()}"
    return ColumnRef(g.name, col[0], col[1], col[2], dim, key_col, dim_sk,
                     role if len(same) > 1 else None), "", note


def additivity(d: Design, g: GTable, column: str) -> str:
    """additive, semi_additive (not across dates) or non_additive, for a fact column."""
    c: Optional[GCol] = _named(g.columns, column)
    if c is None:
        return "additive"
    if (c.expr or "").startswith("__DAYS") or c.name.lower().startswith("weighting_factor"):
        return "non_additive"
    if c.name in g.allocated:
        base = "additive"           # a share of an additive header amount
    else:
        alias, source = c.src, c.silver
        if alias == "l":            # a summed line column: judge the line column itself
            join = next(j for j in g.joins if j.alias == "l")
            view = join.silver
            source = next((a for a, b in join.sums if b == c.name), None)
        else:
            view = g.silver if alias == "s" else \
                next((j.silver for j in g.joins if j.alias == alias), g.silver)
        s: Optional[STable] = d.view(view)
        sc = s.col(source) if s and source else None
        words = sc.meanings if sc else {c.name}
        table = s.table if s else g.name
        found = {measure_additivity(table, w) for w in words}
        base = next((a for a in ("non_additive", "semi_additive") if a in found), "additive")
    if base == "additive" and g.grain_expr:
        return "semi_additive"      # captured again every day: days must not be added up
    return base


def _check_filter(f: MetricFilter, ref: ColumnRef) -> str:
    """Why this filter cannot run, or ''."""
    op, name = f.op, label(ref.column).lower()
    if op not in OP_WORDS:
        return f"Unknown filter operator {op}"
    if op in ("is_null", "not_null"):
        return ""
    if op in ("contains", "starts_with") and ref.ctype.base != "varchar":
        return f"'{OP_WORDS[op]}' only works on text, and {name} is not text"
    values = f.values if op in LIST_OPS else [f.value]
    if not values or any(v is None or str(v).strip() == "" for v in values):
        return f"The filter on {name} needs a value"
    for v in values:
        v = str(v).strip()
        try:
            if ref.ctype.is_numeric:
                if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)", v):
                    return f"'{v}' is not a number, and {name} holds numbers"
            elif ref.ctype.is_temporal:
                dt.datetime.fromisoformat(v)
            elif ref.ctype.base == "boolean":
                if v.lower() not in ("true", "false", "1", "0", "yes", "no"):
                    return f"'{v}' is not yes or no"
        except ValueError:
            return f"'{v}' is not a date (write 2026-03-01)"
    return ""


def resolve(m: Metric, d: Design, p: Project, _seen: tuple[str, ...] = ()) -> Resolved:
    """Table, column, linked dimension columns for the filters, and what is wrong.

    No side effects. `problems` are plain sentences for the person who made the metric."""
    r = Resolved(metric=m)
    if m.kind in COMBINED:
        by_id = {x.id: x for x in p.metrics}
        words = "divide" if m.kind == "ratio" else "subtract"
        for side, ident in (("top", m.top), ("bottom", m.bottom)):
            other = by_id.get(ident or "")
            if not ident:
                r.problems.append(f"Pick two numbers to {words}")
            elif other is None:
                r.problems.append("One of the numbers it uses was deleted")
            elif ident == m.id:
                r.problems.append("It uses itself")
            elif ident in _seen:
                r.problems.append("The numbers it uses point back at it, in a circle")
            else:
                sub = resolve(other, d, p, _seen + (m.id,))
                setattr(r, side, sub)
                r.problems += [x if x.startswith(("The numbers", "It uses")) else
                               f"{other.name}: {x}" for x in sub.problems]
                r.notes += sub.notes
        if m.filters:
            r.problems.append("Put filters on the two numbers it uses, not on the result")
        r.problems = list(dict.fromkeys(r.problems))
        r.notes = list(dict.fromkeys(r.notes))
        return r

    g = _fact(d, m.table)
    if g is None:
        r.problems.append(f"Table {m.table} is not in the design" if m.table else "No table picked")
        return r
    r.table = g.name
    if m.kind != "count":
        ref, problem, note = find_column(d, g, m.column or "")
        if ref is not None and ref.dim:
            ref, problem = None, f"Pick a column of {g.name}, not of {ref.dim}"
        if problem:
            r.problems.append(problem)
        if ref is not None and f"gold.{g.name}.{ref.column}" in d.hidden and \
                m.kind != "count_distinct":
            r.problems.append(f"{label(ref.column)} is encrypted (step 4c), so it holds a code")
        if ref is not None:
            r.column = ref
            name = label(ref.column).lower()
            if m.kind in ("sum", "average"):
                if ref.role in _ID_ROLES:
                    r.problems.append(f"{label(ref.column)} is an identifier, not an amount")
                elif not ref.ctype.is_numeric:
                    r.problems.append(f"{label(ref.column)} is not a number")
                else:
                    r.additivity = additivity(d, g, ref.column)
                    if m.kind == "sum" and r.additivity == "non_additive":
                        r.problems.append(f"Adding up {name} gives a meaningless total "
                                          "(a price, rate, share or day count). Average it instead")
                    elif m.kind == "sum" and r.additivity == "semi_additive":
                        r.problems.append(f"{label(ref.column)} is a level at a point in time: "
                                          "adding it across dates counts it again and again. "
                                          "Average it instead")
            elif m.kind in ("min", "max") and not (ref.ctype.is_numeric or ref.ctype.is_temporal):
                r.problems.append(f"{label(ref.column)} is not a number or a date")
    for f in m.filters:
        ref, problem, note = find_column(d, g, f.column)
        if problem:
            r.problems.append(f"Filter: {problem}")
            continue
        if note:
            r.notes.append(note)
        if f"gold.{ref.dim or g.name}.{ref.column}" in d.hidden and \
                f.op not in ("is_null", "not_null"):
            r.problems.append(f"{label(ref.column)} is encrypted (step 4c), so it cannot be "
                              "used to filter")
        bad = _check_filter(f, ref)
        if bad:
            r.problems.append(bad)
        r.filters.append(FilterRef(ref, f.op, f.value, list(f.values)))
    return r


def problems(m: Metric, d: Design, p: Project) -> list[str]:
    return resolve(m, d, p).problems


def sentence(m: Metric, d: Design, p: Project) -> str:
    """The metric in words."""
    by_id = {x.id: x for x in p.metrics}
    if m.kind in COMBINED:
        a, b = (by_id[i].name if i in by_id else "?" for i in (m.top or "", m.bottom or ""))
        text = f"{a} divided by {b}" if m.kind == "ratio" else f"{a} minus {b}"
        return text + (", as a percentage" if m.format == "percent" else "")
    r = resolve(m, d, p)
    where = table_label(m.table) if m.table else "?"
    column = label(m.column).lower() if m.column else "?"
    text = f"Count of {where}" if m.kind == "count" else \
        f"{KIND_WORDS[m.kind]} {column} in {where}"
    parts = []
    for i, f in enumerate(m.filters):
        ref = r.filters[i].column if len(r.filters) == len(m.filters) else None
        name = label(f.column.split(".")[-1]).lower()
        if ref is not None and ref.link_role:
            name = f"{label(ref.link_role).lower()} {name}"
        value = ", ".join(f.values) if f.op in LIST_OPS else \
            "" if f.op in ("is_null", "not_null") else (f.value or "")
        parts.append(f"{name} {OP_WORDS.get(f.op, f.op)} {value}".strip())
    return text + (", where " + " and ".join(parts) if parts else "")


# ---------------------------------------------------------------- SQL
def _clean(name: str) -> str:
    """A name safe to use as a column heading and inside a -- comment."""
    return " ".join((name or "").split())[:100] or "value"


def _unique(name: str, taken: set[str]) -> str:
    out, n = name, 2
    while out.lower() in taken:
        out, n = f"{name} {n}", n + 1
    taken.add(out.lower())
    return out


def _expr(ref: ColumnRef, aliases: dict[str, str]) -> str:
    return f'{q(aliases[ref.key_col] if ref.dim else "f")}.{q(ref.column)}'


def _group_columns(d: Design, g: GTable, by: list[str]) -> tuple[list[ColumnRef], list[str], list[str]]:
    """(columns, problems, notes) for `by` on one fact. A month, quarter or day name without
    its year would add different years together, so the year comes along."""
    refs: list[ColumnRef] = []
    probs, notes = [], []
    for path in by:
        ref, problem, note = find_column(d, g, path)
        if problem:
            probs.append(problem)
            continue
        if note:
            notes.append(note)
        refs.append(ref)
    for ref in list(refs):
        if ref.dim == "dim_date" and ref.column in ("month", "month_name", "quarter"):
            have = [x for x in refs if x.key_col == ref.key_col]
            if not any(x.column in ("year", "full_date") for x in have):
                year = dataclasses.replace(ref, column="year")
                refs.insert(refs.index(ref), year)
    return refs, probs, notes


def _leaf_select(d: Design, r: Resolved, by: list[ColumnRef], by_alias: list[str],
                 slots: list[tuple[str, str]]) -> str:
    """One aggregate query. `slots` is (column name, SQL or NULL) for each value column."""
    g = d.gold_by_name(r.table)
    aliases: dict[str, str] = {}
    joins: list[str] = []

    def join(dim: str, key_col: str, dim_sk: str) -> str:
        if key_col not in aliases:
            aliases[key_col] = f"j{len(aliases) + 1}"
            a = q(aliases[key_col])
            joins.append(f'LEFT JOIN {qt("gold", dim)} AS {a} ON {a}.{q(dim_sk)} = '
                         f'"f".{q(key_col)}')
        return aliases[key_col]

    for ref in by + [f.column for f in r.filters]:
        if ref.dim:
            join(ref.dim, ref.key_col, ref.dim_sk)
    value = _value_sql(d, g, r, join)
    where = []
    for f in r.filters:
        ref = f.column
        fv, fvs = f.value, f.values
        if ref.ctype.base == "boolean":
            yes = lambda v: "true" if str(v).strip().lower() in ("true", "1", "yes") else "false"  # noqa: E731
            fv, fvs = (yes(fv) if fv is not None else None), [yes(v) for v in fvs]
        elif ref.ctype.is_numeric or ref.ctype.is_temporal:
            fv = str(fv).strip() if fv is not None else None
            fvs = [str(v).strip() for v in fvs]
        rule = MetricFilter(column=ref.column, op=f.op, value=fv, values=fvs)
        where.append(rule_condition(rule, _expr(ref, aliases), ref.ctype))
    select = [f"{_expr(ref, aliases)} AS {q(a)}" for ref, a in zip(by, by_alias)]
    select += [f"{value if sql is None else sql} AS {q(name)}" for name, sql in slots]
    out = f'SELECT {", ".join(select)} FROM {qt("gold", g.name)} AS "f"'
    if joins:
        out += " " + " ".join(joins)
    if where:
        out += " WHERE " + " AND ".join(f"({w})" for w in where)
    if by:
        out += " GROUP BY " + ", ".join(_expr(ref, aliases) for ref in by)
    return out


def _value_sql(d: Design, g: GTable, r: Resolved, join) -> str:
    kind, ref = r.metric.kind, r.column
    if kind == "count":
        return "COUNT(*)"
    col = f'"f".{q(ref.column)}'
    if kind == "count_distinct":
        # The unknown member is not one more customer.
        lk = next((x for x in g.links if x.key_col == ref.column), None)
        if lk is not None and d.unknown_member:
            a = q(join(lk.dim, lk.key_col, lk.dim_sk))
            col = f"CASE WHEN {a}.{q(lk.dim_nk)} = {lk.unknown_value} THEN NULL ELSE {col} END"
        elif ref.role == "date_key":
            col = f"CASE WHEN {col} = -1 THEN NULL ELSE {col} END"
        return f"COUNT(DISTINCT {col})"
    if kind == "sum":
        if ref.ctype.base in ("int", "smallint"):
            col = f"__CAST({col}, 'bigint')"    # SQL Server overflows a SUM of INT
        return f"SUM({col})"
    if kind == "average":
        return f"AVG(__CAST({col}, 'float'))"   # SQL Server averages INT as a whole number
    return f"{'MIN' if kind == 'min' else 'MAX'}({col})"


def _value_type(r: Resolved) -> str:
    kind = r.metric.kind
    if kind in ("count", "count_distinct"):
        return "bigint"
    if kind == "average":
        return "float"
    t = r.column.ctype
    if kind == "sum":
        if t.base == "decimal":
            return f"decimal(38,{t.scale or 0})"
        return "float" if t.base == "float" else "bigint"
    return str(t)


def _combine(r: Resolved, slot: dict[int, str]) -> str:
    """SQL for a metric from the values of its leaves."""
    if r.metric.kind not in COMBINED:
        return slot[id(r)]

    def side(x: Resolved) -> str:
        sql = _combine(x, slot)
        # Nothing matched is zero for a count or a total; an average of nothing stays empty.
        if x.metric.kind in ("sum", "count", "count_distinct"):
            return f"COALESCE({sql}, 0)"
        return sql

    top, bottom = side(r.top), side(r.bottom)
    if r.metric.kind == "difference":
        return f"({top} - {bottom})"
    # Totals divided by totals, never an average of ratios. FLOAT: no integer division.
    return f"(__CAST({top}, 'float') / NULLIF({bottom}, 0))"


@dataclass
class Query:
    sql: str = ""                   # DuckDB syntax; run it through sqlgen.finalize
    columns: list[str] = field(default_factory=list)
    formats: list[str] = field(default_factory=list)    # "" for a group column
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def build_query(metrics: list[Metric], d: Design, p: Project, by: Optional[list[str]] = None,
                order: bool = True) -> Query:
    """One SELECT with the group columns, then one column per metric."""
    by = list(by or [])
    out = Query()
    if not metrics:
        out.problems.append("No metric picked")
        return out
    resolved = [resolve(m, d, p) for m in metrics]
    for m, r in zip(metrics, resolved):
        out.problems += [f"{m.name}: {x}" for x in r.problems]
        out.notes += r.notes
    if out.problems:
        return out
    leaves = [x for r in resolved for x in r.leaves()]
    tables = list(dict.fromkeys(x.table for x in leaves))
    groups: dict[str, list[ColumnRef]] = {}
    for t in tables:
        refs, probs, notes = _group_columns(d, d.gold_by_name(t), by)
        groups[t] = refs
        out.problems += probs
        out.notes += notes
    if len(tables) > 1:
        for path in by:
            if "." not in path or path.split(".")[0].lower() in [t.lower() for t in tables]:
                out.problems.append(f"{path} is a column of one table only. To compare "
                                    f"{' and '.join(tables)}, group by a dimension both link to")
    out.problems = list(dict.fromkeys(out.problems))
    out.notes = list(dict.fromkeys(out.notes))
    if out.problems:
        return out

    taken: set[str] = set()
    first = groups[tables[0]]
    names = []
    for ref in first:
        same = sum(1 for x in first if x.column == ref.column)
        want = ref.column if same == 1 else \
            f"{ref.link_role or ref.dim or ref.table}_{ref.column}"
        names.append(_unique(want, taken))
    values = [_unique(_clean(m.name), taken) for m in metrics]
    out.columns = names + values
    out.formats = [""] * len(names) + [m.format for m in metrics]

    if len(metrics) == 1 and metrics[0].kind not in COMBINED:
        sql = _leaf_select(d, leaves[0], first, names, [(values[0], None)])
    else:
        sql = _stacked(d, resolved, leaves, groups, names, values)
    out.sql = _ordered(sql, out.columns, names, first, values[0], metrics[0]) if order else sql
    return out


def _stacked(d: Design, resolved: list[Resolved], leaves: list[Resolved],
             groups: dict[str, list[ColumnRef]], names: list[str], values: list[str]) -> str:
    """Each aggregate on its own (its own table and filters), stacked, then lined up by the
    group columns. No joins between facts, so nothing is multiplied, and empty group values
    line up too."""
    slot_names = [f"v{i}" for i in range(len(leaves))]
    parts = []
    for i, leaf in enumerate(leaves):
        slots = [(n, None if i == j else f"__CAST(NULL, '{_value_type(other)}')")
                 for j, (n, other) in enumerate(zip(slot_names, leaves))]
        parts.append(_leaf_select(d, leaf, groups[leaf.table], names, slots))
    slot = {id(leaf): f"MAX({q(n)})" for leaf, n in zip(leaves, slot_names)}
    select = [q(n) for n in names] + [f"{_combine(r, slot)} AS {q(v)}"
                                      for r, v in zip(resolved, values)]
    sql = f'SELECT {", ".join(select)} FROM ({" UNION ALL ".join(parts)}) AS "u"'
    if names:
        sql += " GROUP BY " + ", ".join(q(n) for n in names)
    return sql


_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December")


def _ordered(sql: str, columns: list[str], names: list[str], refs: list[ColumnRef], value: str,
             first: Metric) -> str:
    """Dates in calendar order; otherwise the biggest first (for a difference, the losses)."""
    if not names:
        return sql
    if not any(ref.dim == "dim_date" for ref in refs):
        way = "ASC NULLS FIRST" if first.kind == "difference" else "DESC NULLS LAST"
        return f"{sql} ORDER BY {q(value)} {way}"
    keys = []
    for n, ref in zip(names, refs):
        if ref.column == "month_name":
            whens = " ".join(f"WHEN '{m}' THEN {i}" for i, m in enumerate(_MONTHS, start=1))
            keys.append(f"CASE {q(n)} {whens} ELSE 0 END ASC NULLS FIRST")
        else:
            keys.append(f"{q(n)} ASC NULLS FIRST")
    if any(ref.column == "month_name" for ref in refs):
        # SQL Server cannot calculate with a column alias in ORDER BY, so sort from outside.
        sql = f'SELECT {", ".join(q(c) for c in columns)} FROM ({sql}) AS "t"'
    return f"{sql} ORDER BY {', '.join(keys)}"


def metric_sql(m: Metric, d: Design, p: Project, by: Optional[list[str]] = None) -> str:
    """One SELECT (DuckDB syntax, for finalize). Raises ValueError saying what is missing."""
    got = build_query([m], d, p, by)
    if got.problems:
        raise ValueError("; ".join(got.problems))
    return got.sql


# ---------------------------------------------------------------- suggestions
_MONEY = {"amount", "amt", "cost", "price", "revenue", "fee", "tax", "total", "charge", "paid",
          "sales", "sale", "margin", "profit", "balance", "payment", "refund", "mrr", "arr",
          "premium", "salary", "wage", "spend", "expense", "income"}
_NOT_MONEY = {"quantity", "qty", "units", "count", "weight", "miles", "distance", "hours",
              "minutes", "seconds", "days", "megabytes", "lines", "line", "pct", "percent"}
_PER = ("mile", "km", "unit", "hour")


def _words(name: str) -> set[str]:
    return set(standardize(name).split("_"))


def _meanings(d: Design, g: GTable, c: GCol) -> set[str]:
    """Full words for a fact column, by its gold name and its source name."""
    s = d.view(g.silver)
    if c.src != "s" or c.name in g.allocated:
        s = next((x for x in d.silver
                  if any(j.alias == c.src and j.silver == x.name for j in g.joins)), s)
    sc = s.col(c.silver) if s and c.silver else None
    names = (sc.meanings if sc else set()) | {standardize(c.name)}
    return {w for n in names for w in n.split("_")}


def _format(words: set[str], ctype: CType) -> str:
    if words & _MONEY and not words & _NOT_MONEY:
        return "currency"
    if words & {"ratio", "share", "fraction"}:
        return "percent"
    return "whole" if ctype.base in ("int", "bigint", "smallint") else "number"


def _slug(*parts: str) -> str:
    return "auto_" + "_".join(re.sub(r"[^a-z0-9]+", "_", x.lower()).strip("_") for x in parts if x)


def _definition(m: Metric) -> tuple:
    return (m.kind, m.table.lower(), (m.column or "").lower(), m.top, m.bottom,
            tuple((f.column.lower(), f.op, f.value, tuple(f.values)) for f in m.filters))


def _all_suggestions(d: Design, p: Project) -> list[Metric]:
    out: list[Metric] = []
    mine = {_definition(m): m for m in p.metrics}

    def add(m: Metric) -> str:
        """Keep a suggestion; returns the id to point at (yours, if you made the same one)."""
        had = mine.get(_definition(m))
        if had is not None:
            return had.id
        out.append(m)
        return m.id

    for g in facts(d):
        noun = table_label(g.name)
        count_id = None
        if not g.grain_expr:        # a daily capture would count every item once per day
            count_id = add(Metric(id=_slug("count", g.name), name=noun, kind="count",
                                  table=g.name, format="whole"))
        averaged_money = False
        sums: list[tuple[set[str], str, GCol, str]] = []    # words, id, column, format
        for c in g.columns:
            if c.role != "measure" or not c.ctype.is_numeric or \
                    c.name.lower().startswith("weighting_factor"):
                continue
            words = _meanings(d, g, c)
            fmt = _format(words, c.ctype)
            text = label(c.name)
            lag = (c.expr or "").startswith("__DAYS")
            if not lag and additivity(d, g, c.name) == "additive":
                ident = add(Metric(id=_slug("sum", g.name, c.name), name=text, kind="sum",
                                   table=g.name, column=c.name, format=fmt))
                sums.append((words, ident, c, fmt))
                if fmt == "currency" and not averaged_money:
                    averaged_money = True
                    add(Metric(id=_slug("average", g.name, c.name),
                               name=f"Average {text.lower()}", kind="average", table=g.name,
                               column=c.name, format="currency"))
            else:
                add(Metric(id=_slug("average", g.name, c.name), name=f"Average {text.lower()}",
                           kind="average", table=g.name, column=c.name,
                           format="number" if lag else
                           "number" if fmt == "whole" else fmt))
        _add_ratios(g, noun, sums, count_id, add)
    # Names must tell metrics apart.
    seen: dict[str, int] = {}
    for m in [*p.metrics, *out]:
        seen[m.name.lower()] = seen.get(m.name.lower(), 0) + 1
    taken = {m.name.lower() for m in p.metrics}
    for m in out:
        if seen[m.name.lower()] > 1 and m.table:
            m.name = f"{m.name} ({table_label(m.table)})"
        m.name = _unique(m.name, taken)
    return out


def _add_ratios(g: GTable, noun: str, sums: list, count_id: Optional[str], add) -> None:
    cost = next((x for x in sums if x[3] == "currency" and x[0] & {"cost", "expense", "spend"}),
                None)
    revenue = next((x for x in sums if x[3] == "currency" and
                    x[0] & {"revenue", "sales", "sale", "income"} and x is not cost), None)
    if cost and revenue:
        add(Metric(id=_slug("margin", g.name), name="Margin", kind="difference",
                   top=revenue[1], bottom=cost[1], format="currency"))
    if cost:
        for unit in _PER:
            base = next((x for x in sums if x[0] & {unit, unit + "s"} and x[3] != "currency"),
                        None)
            if base:
                add(Metric(id=_slug("per", g.name, cost[2].name, base[2].name),
                           name=f"{label(cost[2].name)} per {unit}", kind="ratio",
                           top=cost[1], bottom=base[1], format="currency"))
                break
    for c in g.columns:
        # A lag from a planned date to what happened: zero or less days means on time.
        found = re.match(r"days_(.+?)_to_(.+)$", c.name.lower())
        if not (found and (c.expr or "").startswith("__DAYS") and count_id and
                re.search(r"(^|_)(due|expected|planned|scheduled|promised|estimated|eta|etd|"
                          r"target|required|requested)(_|$)", found.group(1))):
            continue
        both = add(Metric(id=_slug("dated", g.name, c.name),
                          name=f"{noun} with both dates ({label(found.group(1)).lower()})",
                          kind="count", table=g.name, format="whole",
                          filters=[MetricFilter(column=c.name, op="not_null")]))
        good = add(Metric(id=_slug("on_time", g.name, c.name),
                          name=f"{noun} on time ({label(found.group(1)).lower()})",
                          kind="count", table=g.name, format="whole",
                          filters=[MetricFilter(column=c.name, op="<=", value="0")]))
        add(Metric(id=_slug("on_time_pct", g.name, c.name),
                   name=f"On-time % ({label(found.group(1)).lower()})", kind="ratio",
                   top=good, bottom=both, format="percent"))
        break


def suggest(d: Design, p: Project) -> list[Metric]:
    """Good starting metrics that you do not already have. Yours are never changed."""
    have = {m.id for m in p.metrics}
    return [m for m in _all_suggestions(d, p) if m.id not in have]


# ---------------------------------------------------------------- questions
@dataclass
class Answer:
    status: str                     # ready | needs
    needs: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    query: Optional[Query] = None


def answer(q_: Question, d: Design, p: Project) -> Answer:
    """Ready with a query you can run, or exactly what is missing."""
    by_id = {m.id: m for m in p.metrics}
    needs, picked = [], []
    for ident in q_.metrics:
        m = by_id.get(ident)
        if m is None:
            needs.append("A picked metric was deleted")
        elif not m.enabled:
            needs.append(f"{m.name} is switched off")
        else:
            picked.append(m)
    if not q_.metrics:
        needs.append("No metric picked")
        needs += [f"Nothing in the design has {x}" for x in match(q_.text, d, p)["missing"]]
    if needs:
        return Answer("needs", needs)
    got = build_query(picked, d, p, q_.by)
    if got.problems:
        return Answer("needs", got.problems, got.notes)
    return Answer("ready", [], got.notes, got)


def by_options(d: Design, tables: list[str]) -> list[dict]:
    """Columns every one of these facts can be grouped by (all facts' when none is given)."""
    wanted = [g for g in (_fact(d, t) for t in tables) if g is not None]
    pool = wanted or facts(d)
    out: dict[str, dict] = {}
    for g in pool:
        for x in dimension_options(d, g):
            out.setdefault(x["path"].lower(), x)
    if len(wanted) > 1 and d.date_dim and all(g.date_keys for g in wanted):
        for part in ("full_date", "year", "quarter", "month_name", "day_name", "is_weekend"):
            out[f"dim_date.{part}"] = {"path": f"dim_date.{part}", "type": "text",
                                       "label": f"{label(part)} (each table's own date)"}
    if wanted:
        return [x for x in out.values()
                if all(find_column(d, g, x["path"])[0] is not None for g in wanted)]
    return list(out.values())


def _type_word(t: CType) -> str:
    return "number" if t.is_numeric else "date" if t.is_temporal else \
        "yesno" if t.base == "boolean" else "text"


def dimension_options(d: Design, g: GTable) -> list[dict]:
    """Columns of the dimensions this fact links to, for filters and "by"."""
    out = []
    links = _links(d, g)
    for dim, key_col, _, role in links:
        many = sum(1 for x in links if x[0] == dim) > 1
        dg = d.gold_by_name(dim)
        for name, ctype, col_role in _dim_columns(d, dim):
            if dim == "dim_date":
                if name not in _DATE_PARTS:
                    continue
            elif col_role not in _DIM_ROLES or (dg and dg.junk_cols and col_role != "nk"):
                continue
            text = label(name)
            if dim == "dim_date":
                text = f"{text} ({label(role).lower()})"
            else:
                noun = label(role) if many else label(re.sub(r"^dim_", "", dim))
                text = f"{noun}: {label(name).lower()}"
            out.append({"path": f"{key_col if many else dim}.{name}", "label": text,
                        "type": _type_word(ctype)})
    return out


def fact_columns(d: Design, g: GTable) -> list[dict]:
    out = []
    for c in g.columns:
        if c.role in ("sk", "audit", "durable", "outrigger"):
            continue
        number = c.ctype.is_numeric and c.role not in _ID_ROLES
        adds = additivity(d, g, c.name) if number else None
        text = label(re.sub(r"_(key|sk)$", "", c.name.lower())) \
            if c.role == "key" else label(c.name)
        out.append({"name": c.name, "label": text, "type": _type_word(c.ctype), "role": c.role,
                    "additivity": adds, "can_sum": number and adds == "additive",
                    "can_average": number})
    return out


# Words people use -> the words a design is likely to use.
_SYNONYMS = {
    "client": "customer", "account": "customer", "shipper": "customer", "buyer": "customer",
    "vendor": "carrier", "hauler": "carrier", "trucker": "carrier", "item": "product",
    "sku": "product", "staff": "employee", "shipment": "load", "delivery": "load",
    "spend": "cost", "expense": "cost", "sales": "revenue", "sale": "revenue",
    "sell": "revenue", "sold": "revenue", "selling": "revenue", "earn": "revenue",
    "earning": "revenue", "cheapest": "cost", "expensive": "cost",
    "income": "revenue", "billing": "invoice", "bill": "invoice", "billed": "invoice",
    "stock": "inventory", "mileage": "mile", "monthly": "month", "yearly": "year",
    "annual": "year", "quarterly": "quarter", "daily": "day", "weekly": "week",
}
_STOP = {"a", "an", "the", "is", "are", "our", "we", "us", "do", "does", "did", "of", "in",
         "on", "per", "by", "for", "to", "and", "or", "how", "many", "much", "what", "which",
         "who", "where", "when", "why", "most", "least", "best", "worst", "top", "each",
         "with", "have", "has", "had", "their", "them", "they", "this", "that", "from",
         "number", "count", "total", "average", "time", "over", "was", "were", "be", "it",
         "key", "code", "id", "name", "description"}


def _terms(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        w = singular(w)
        out.append(_SYNONYMS.get(w, w))
    return out


def _money_role(m: Metric, d: Design, p: Project) -> str:
    """'revenue', 'cost' or '' for a summed money metric."""
    if m.kind != "sum" or m.format != "currency" or m.filters:
        return ""
    words = _words(m.column or "")
    g = _fact(d, m.table)
    c = _named(g.columns, m.column) if g and m.column else None
    if c is not None:
        words |= _meanings(d, g, c)
    words |= _words(m.name)
    if words & {"cost", "expense", "spend"}:
        return "cost"
    if words & {"tax", "discount", "refund", "paid", "fee", "balance"}:
        return ""
    if words & {"revenue", "sales", "sale", "income"} or \
            words & {"amount", "total"} and (set(_terms(m.table)) | _words(m.table)) & {
                "order", "invoice", "revenue", "pos", "receipt"}:
        return "revenue"
    return ""


def match(text: str, d: Design, p: Project) -> dict:
    """Metrics and "by" columns the words of a question point at. Plain word matching.

    Returns {metrics: ids, by: paths, add: Metrics (suggestions used that you do not have
    yet), missing: things asked about that nothing in the design holds}."""
    terms = _terms(text)
    words = set(terms)
    have = [m for m in p.metrics if m.enabled]
    ideas = suggest(d, p)
    pool = have + ideas
    picked: list[Metric] = []
    missing: list[str] = []
    money = words & {"money", "profit", "profitable", "margin", "losing", "lose", "loss",
                     "unprofitable"}

    def money_metric(role: str) -> Optional[Metric]:
        found = [m for m in pool if _money_role(m, d, p) == role]
        # A column that says revenue, then orders, then invoices.
        rank = lambda m: (not _words(m.column or "") & {"revenue", "sales"},  # noqa: E731
                          "order" not in m.table.lower(), m not in have)
        return min(found, key=rank) if found else None

    extra: list[Metric] = []
    if money:
        margin = next((m for m in pool if m.kind == "difference" and
                       set(_terms(m.name)) & {"margin", "profit"}), None)
        if margin:
            picked.append(margin)
        else:
            rev, cost = money_metric("revenue"), money_metric("cost")
            if rev and cost:
                margin = Metric(id="auto_margin", name=_unique("Margin", {m.name.lower()
                                                                           for m in pool}),
                                kind="difference", top=rev.id, bottom=cost.id, format="currency")
                extra += [rev, cost, margin]
                picked.append(margin)
            missing += [x for x, found in (("revenue", rev), ("cost", cost)) if not found]
    else:
        for role in ("cost", "revenue"):
            if role in words and not money_metric(role) and \
                    not any(role in _terms(m.name) for m in pool):
                missing.append(role)

    if not picked and not money:
        content = words - _STOP
        if words & {"late", "ontime", "delayed", "delay"} or {"on", "time"} <= words:
            picked += [m for m in pool if m.format == "percent" and "time" in _terms(m.name)][:1]
            if not picked:
                missing.append("a planned date to judge lateness by")
        elif "revenue" in words or "cost" in words and "per" not in words and \
                "average" not in words:
            role = "revenue" if "revenue" in words else "cost"
            found = money_metric(role)
            picked += [found] if found else []
        if not picked:
            scored = []
            for i, m in enumerate(pool):
                name = set(_terms(m.name)) - _STOP
                column = set(_terms(m.column or "")) - _STOP
                table = set(_terms(re.sub(r"^fact_", "", m.table))) - _STOP
                score = 3 * len(name & content) + len(column & content) + len(table & content)
                if not score:
                    continue
                if "average" in words:
                    score += 1 if m.kind == "average" else -1
                elif m.kind == "average":
                    score -= 1
                if {"how", "many"} <= words:
                    score += 2 if m.kind in ("count", "count_distinct") else 0
                if m.filters:
                    score -= 1
                scored.append((score, m not in have, i, m))
            if scored:
                picked.append(min(scored, key=lambda x: (-x[0], x[1], x[2]))[3])

    for m in picked:
        if m not in have and m not in extra:
            extra.append(m)
        if m.kind in COMBINED:
            by_id = {x.id: x for x in pool}
            extra += [by_id[i] for i in (m.top, m.bottom) if i in by_id and by_id[i] not in have]
    ids = {m.id for m in p.metrics}
    add = list({m.id: m for m in extra if m.id not in ids}.values())

    # ---- what to group by
    by: list[str] = []
    options = by_options(d, [])
    by_id = {x.id: x for x in pool + extra}

    def tables_of(m: Metric, depth: int = 0) -> set[str]:
        if m.kind not in COMBINED:
            return {m.table}
        return set().union(*(tables_of(by_id[i], depth + 1) for i in (m.top, m.bottom)
                             if i in by_id and depth < 5), set())

    tables = set().union(*(tables_of(m) for m in picked), set())
    one = _fact(d, next(iter(tables))) if len(tables) == 1 else None
    dates = dimension_options(d, one) if one else []
    for part, column in (("month", "month_name"), ("year", "year"), ("quarter", "quarter"),
                         ("day", "day_name")):
        if part in words and d.date_dim:
            hit = next((x["path"] for x in dates if x["path"].lower().endswith(f".{column}")),
                       f"dim_date.{column}")
            by.append(hit)
    # Words the picked numbers already explain ("carrier cost") are not a request to group
    # by carrier, unless the question says "by", "per", "which" or "each" in front.
    asked = {terms[i + 1] for i, w in enumerate(terms[:-1]) if w in ("by", "per", "which", "each")}
    used = set()
    for m in picked:
        used |= set(_terms(m.name)) | set(_terms(m.column or ""))
    used -= asked
    dims = [g for g in d.gold if g.is_dim]
    named: set[str] = set()
    for g in dims:
        noun = set(_terms(re.sub(r"^dim_", "", g.name))) - _STOP
        if not noun or not noun <= words or noun <= used:
            continue
        mine = [x for x in options if x["path"].split(".")[0].lower() == g.name.lower() or
                set(_terms(x["label"].split(":")[0])) & noun]
        if not mine:
            continue
        # A column the question names ("customer city"), else the name column.
        said = [x for x in mine if (set(_terms(x["path"].split(".")[-1])) - _STOP - noun) & words]
        nk = {n.lower() for n in g.natural_key}
        pick = (said or [x for x in mine if "name" in x["path"].split(".")[-1].lower()]
                or [x for x in mine if x["path"].split(".")[-1].lower() not in nk] or mine)[0]
        by.append(pick["path"])
        named |= noun
    # A column named on its own ("by origin city"), preferring the link the words point at.
    found: dict[str, tuple[int, str]] = {}
    for x in options:
        col = set(_terms(x["path"].split(".")[-1])) - _STOP
        if x["path"].lower().startswith("dim_date") or not col or not col & words - used or \
                not col - {"code"} <= words or col & named or \
                any(set(_terms(b.split(".")[-1])) & col for b in by):
            continue
        score = len(set(_terms(x["label"].split(":")[0])) & words)
        key = x["path"].split(".")[-1].lower()
        if key not in found or score > found[key][0]:
            found[key] = (score, x["path"])
    by += [path for _, path in sorted(found.values(), key=lambda v: -v[0])][:max(0, 2 - len(by))]
    # "customers" asked for, but nothing holds them.
    for noun in ("customer", "carrier", "product", "employee", "supplier", "driver"):
        if noun in words and not any(noun in _terms(x["label"]) for x in options):
            missing.append(noun)
    return {"metrics": [m.id for m in picked], "by": list(dict.fromkeys(by)), "add": add,
            "missing": list(dict.fromkeys(missing))}


# ---------------------------------------------------------------- the UI
def describe(p: Project, d: Design) -> dict:
    """Everything step 6b shows."""
    ideas = suggest(d, p)
    tables = [{"name": g.name, "label": table_label(g.name), "columns": fact_columns(d, g),
               "dimensions": dimension_options(d, g)} for g in facts(d)]
    by_id = {m.id: m for m in p.metrics}
    questions: dict[str, Any] = {}
    for qu in p.questions:
        got = answer(qu, d, p)
        leaves = [x for i in qu.metrics if i in by_id for x in resolve(by_id[i], d, p).leaves()]
        questions[qu.id] = {"status": got.status, "needs": got.needs, "notes": got.notes,
                            "by_options": by_options(d, [x.table for x in leaves if x.table])}
    return {"suggestions": [m.model_dump() for m in ideas], "tables": tables,
            "problems": {m.id: problems(m, d, p) for m in p.metrics},
            "sentences": {m.id: sentence(m, d, p) for m in p.metrics},
            "questions": questions}


def preview(p: Project, d: Design, samples: dict, metric_ids: list[str],
            question_id: Optional[str] = None, limit: int = 20) -> dict:
    """Run metrics, or one question, on the sample rows in a scratch DuckDB."""
    def no(message: str) -> dict:
        return {"columns": [], "formats": [], "rows": [], "message": message, "notes": []}

    if not samples:
        return no("No sample rows yet. Load them in step 5, then try again.")
    by: list[str] = []
    if question_id:
        qu = next((x for x in p.questions if x.id == question_id), None)
        if qu is None:
            return no("That question is gone.")
        got = answer(qu, d, p)
        if got.status != "ready":
            return no("Needs: " + "; ".join(got.needs))
        query = got.query
    else:
        picked = [m for m in p.metrics if m.id in metric_ids]
        query = build_query(picked, d, p, by)
        if query.problems:
            return no("Needs: " + "; ".join(query.problems))
    con, failed = scratch(p, d, samples)
    try:
        sql = finalize(query.sql, "duckdb", pretty=False)
        found = con.execute(sql).fetchall()
    except Exception as e:  # a bad sample value can break a load or a comparison
        return no(f"Could not run on the sample rows: {type(e).__name__}: {e}"[:400])
    finally:
        con.close()
    from .sample import _plain
    rows = [[_plain(v) for v in r] for r in found[:limit]]
    message = ""
    if failed:
        message = f"Some tables did not load from the sample rows ({failed}); check step 5."
    elif not found:
        message = "No rows. The sample rows have nothing that matches."
    elif len(found) > limit:
        message = f"First {limit} of {len(found)} rows."
    return {"columns": query.columns, "formats": query.formats, "rows": rows,
            "message": message, "notes": query.notes}


def scratch(p: Project, d: Design, samples: dict):
    """(DuckDB connection with gold loaded from the samples, first failed step or '')."""
    import duckdb

    from .sample import date_years, load_bronze, sample_date_bounds
    from .sqlgen import dim_date_load, gold_ddl, gold_loads, schema_ddl, silver_views
    d = dataclasses.replace(d, target="duckdb")
    con = duckdb.connect(":memory:")
    failed: list[str] = []

    def run(what: str, sql: str) -> None:
        try:
            con.execute(sql)
        except Exception:  # reported by name; step 5 shows the detail
            failed.append(what)

    for stmt in schema_ddl("duckdb"):
        con.execute(stmt.rstrip(";"))
    load_bronze(con, d, samples, [], [])
    for v in silver_views(d, p)[0]:
        run(v.label, f"CREATE VIEW {qt('silver', v.label[7:])} AS "
                     f"{finalize(v.sql, 'duckdb', pretty=False)}")
    for name, ddl in gold_ddl(d):
        run(f"gold.{name}", ddl)
    if d.date_dim:
        run("gold.dim_date", dim_date_load("duckdb", *date_years(*sample_date_bounds(samples))))
    for g, stmts in gold_loads(d):
        for s in stmts:
            run(f"gold.{g.name}", finalize(s.sql, "duckdb", pretty=False))
    return con, failed[0] if failed else ""


# ---------------------------------------------------------------- files in the zip
FORMAT_WORDS = {"whole": "whole number", "number": "number", "currency": "money",
                "percent": "percent (the query returns a fraction: 0.25 is 25%)"}


def _head(d: Design, purpose: str) -> str:
    from .output import TARGET_DB            # output imports this module
    return (f"-- {purpose}\n-- Run in: {TARGET_DB[d.target]}.\n"
            "-- Read only (SELECT). Not a deploy script.\n"
            f"-- Generated by DW Wizard on {dt.date.today().isoformat()}.\n")


def files(d: Design, p: Project) -> dict[str, str]:
    """Files for the zip. Called by output.build_bundle before warehouse.py's plan is made."""
    on = [m for m in p.metrics if m.enabled]
    if not on and not p.questions:
        return {}
    out: dict[str, str] = {}
    md = ["# Metrics and questions", "",
          "The numbers the business uses, defined once. Queries run on the gold tables in "
          + _head(d, "").split("Run in: ")[1].split("\n")[0].rstrip(".") + ".",
          "They are not deploy scripts: run them by hand or paste them into a report.", ""]
    if p.output.output == "dbt":
        md += ["dbt: these are not dbt models or metrics. Run the queries after `dbt build`.", ""]
    totals = []
    if on:
        md += ["## Metrics", ""]
    for m in on:
        r = resolve(m, d, p)
        md += [f"### {_clean(m.name)}", "", sentence(m, d, p) + ".", "",
               f"- Format: {FORMAT_WORDS[m.format]}"]
        if m.description:
            md.append(f"- {_clean(m.description)}")
        md += [f"- Note: {x}" for x in r.notes]
        md += [f"- Cannot be calculated yet: {x}" for x in r.problems]
        md.append("")
        if r.ok:
            got = build_query([m], d, p)
            totals.append(f"-- {_clean(m.name)}: {_clean(sentence(m, d, p))}\n"
                          f"{finalize(got.sql, d.target)};")
    ready = []
    if p.questions:
        md += ["## Questions", ""]
    for qu in p.questions:
        got = answer(qu, d, p)
        if got.status == "ready":
            md.append(f"- {_clean(qu.text)} Ready: see `questions.sql`.")
            notes = "".join(f"-- {_clean(x)}\n" for x in got.notes)
            ready.append(f"-- {_clean(qu.text)}\n{notes}{finalize(got.query.sql, d.target)};")
        else:
            md.append(f"- {_clean(qu.text)} Needs: {'; '.join(got.needs)}.")
    out["metrics/README.md"] = "\n".join(md).rstrip() + "\n"
    if totals:
        out["metrics/metrics.sql"] = _head(d, "One total per metric.") + "\n" + \
            "\n\n".join(totals) + "\n"
    if ready:
        out["metrics/questions.sql"] = _head(d, "One query per question that can be answered.") \
            + "\n" + "\n\n".join(ready) + "\n"
    return out


def doc_sections(d: Design, p: Project) -> list[str]:
    """The Metrics and Questions parts of the design doc (markdown lines)."""
    def cell(x: str) -> str:
        return _clean(x).replace("|", "\\|")

    out: list[str] = []
    if p.metrics:
        out += ["## Metrics", "", "| Metric | Meaning | Format | Status |", "|---|---|---|---|"]
        for m in p.metrics:
            probs = problems(m, d, p)
            state = "off" if not m.enabled else "; ".join(probs) if probs else "ok"
            out.append(f"| {cell(m.name)} | {cell(sentence(m, d, p))} | {m.format} | "
                       f"{cell(state) if state != 'ok' else 'ok'} |")
        out.append("")
    if p.questions:
        got = [(qu, answer(qu, d, p)) for qu in p.questions]
        no = sum(1 for _, a in got if a.status != "ready")
        out += ["## Questions", "",
                f"{len(got) - no} of {len(got)} can be answered."
                + (" The rest cannot be answered yet." if no else ""), "",
                "| Question | Answer |", "|---|---|"]
        for qu, a in got:
            names = {m.id: m.name for m in p.metrics}
            text = "Ready: " + ", ".join(names[i] for i in qu.metrics) + \
                (" by " + ", ".join(qu.by) if qu.by else "") if a.status == "ready" else \
                "Needs: " + "; ".join(a.needs)
            out.append(f"| {cell(qu.text)} | {cell(text)} |")
        out.append("")
    return out
