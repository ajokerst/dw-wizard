"""One metric definition -> one DAX expression. Nothing else lives here, so this file can be
replaced by a shared resolver without touching the model builder.

The meaning follows SQL: a filter never matches an empty value (DAX would otherwise read a
blank as 0 or ""), filtered rows must pass every filter, a ratio with nothing below is empty.
"""
from __future__ import annotations

import datetime as dt
from typing import Callable

from .project import Metric, MetricFilter

# column reference "gold_column" or "dim_x.column" -> (DAX column reference, model data type)
Lookup = Callable[[str], tuple[str, str]]

FORMATS = {"whole": "#,0", "number": "#,0.00",
           "currency": r"\$#,0.00;(\$#,0.00);\$#,0.00", "percent": "0.0%;-0.0%;0.0%"}
AGGREGATES = {"sum": "SUM", "average": "AVERAGE", "min": "MIN", "max": "MAX",
              "count_distinct": "DISTINCTCOUNTNOBLANK"}


class Skip(ValueError):
    """Why a metric cannot be written for this model."""


class Looked(str):
    """A dimension value read through a fact key that has no active relationship. `keys` is the
    fact column to filter: the condition is tested once per key, whatever the report slices by."""
    keys: str = ""


def dax_string(value: str) -> str:
    return '"' + " ".join(value.splitlines() or [""]).replace('"', '""') + '"'


def literal(value: str, data_type: str) -> str:
    v = (value or "").strip()
    try:
        if data_type in ("int64", "decimal", "double"):
            float(v)
            return v
        if data_type == "boolean":
            word = v.lower()
            if word in ("1", "true", "yes", "y"):
                return "TRUE()"
            if word in ("0", "false", "no", "n"):
                return "FALSE()"
            raise ValueError
        if data_type == "dateTime":
            when = dt.datetime.fromisoformat(v)
            out = f"DATE({when.year}, {when.month}, {when.day})"
            if when.time() != dt.time():
                out += f" + TIME({when.hour}, {when.minute}, {when.second})"
            return out
    except ValueError:
        raise Skip(f"'{value}' is not a {data_type} value") from None
    return dax_string(value or "")


def condition(f: MetricFilter, lookup: Lookup) -> str:
    ref, kind = lookup(f.column)
    op = (f.op or "=").strip().lower()
    if op == "is_null":
        return f"ISBLANK({ref})"
    filled = f"NOT ISBLANK({ref})"
    if op == "not_null":
        return filled
    if op in ("=", "<>", ">", ">=", "<", "<="):
        if f.value is None:
            raise Skip(f"the filter on {f.column} has no value")
        test = f"{ref} {op} {literal(f.value, kind)}"
    elif op in ("in", "not_in"):
        if not f.values:
            raise Skip(f"the filter on {f.column} has no values")
        test = f"{ref} IN {{{', '.join(literal(v, kind) for v in f.values)}}}"
        if op == "not_in":
            test = f"NOT ({test})"
    elif op in ("contains", "starts_with") and kind == "string":
        text = f.value or ""
        test = (f"CONTAINSSTRINGEXACT({ref}, {dax_string(text)})" if op == "contains"
                else f"LEFT({ref}, {len(text)}) = {dax_string(text)}")
    else:
        raise Skip(f"the filter '{f.op}' on {f.column} is not supported")
    return f"{filled} && {test}"


def filtered(expression: str, filters: list[MetricFilter], lookup: Lookup) -> str:
    if not filters:
        return expression
    def one(f: MetricFilter) -> str:
        ref, _ = lookup(f.column)
        test = condition(f, lookup)
        if isinstance(ref, Looked):
            test = f"FILTER(ALL({ref.keys}), {test})"
        return f"KEEPFILTERS({test})"
    kept = ", ".join(one(f) for f in filters)
    return f"CALCULATE({expression}, {kept})"


def simple(m: Metric, table_ref: str, lookup: Lookup,
           over_time: Callable[[str], str] | None = None) -> str:
    """sum, average, min, max, count, count_distinct. `over_time` wraps the sum of a
    semi-additive column so it is taken on one date only."""
    if m.kind == "count":
        expression = f"COUNTROWS({table_ref})"
    else:
        if not m.column:
            raise Skip("no column is picked")
        ref, kind = lookup(m.column)
        if m.kind in ("sum", "average") and kind not in ("int64", "decimal", "double"):
            raise Skip(f"{m.column} is not a number")
        if m.kind in ("min", "max") and kind in ("string", "boolean"):
            raise Skip(f"{m.column} is not a number or a date")
        expression = f"{AGGREGATES[m.kind]}({ref})"
        if over_time and m.kind == "sum":
            expression = over_time(expression)
    return filtered(expression, m.filters, lookup)


def combined(m: Metric, top: str, bottom: str, lookup: Lookup) -> str:
    """ratio and difference of two measures, given as [Measure] references."""
    expression = f"DIVIDE({top}, {bottom})" if m.kind == "ratio" else f"{top} - {bottom}"
    return filtered(expression, m.filters, lookup)
