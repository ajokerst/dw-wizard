"""Infer bronze tables from a sample API / JSON payload.

- A list of objects (or one object) becomes the root table.
- Nested objects are flattened: address.city -> address_city.
- Arrays of objects become child tables with a link back to the parent.
- Arrays of scalars become child tables with a single `value` column.
"""
from __future__ import annotations

import re
from typing import Any

from ..models import Column, ForeignKey, Schema, Table
from ..naming import standardize, standardize_table

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_RANK = {"boolean": 0, "bigint": 1, "decimal": 2, "date": 3, "datetime": 4, "varchar": 9}


def _scalar_type(v: Any) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "bigint"
    if isinstance(v, float):
        return "decimal"
    if isinstance(v, str):
        if _DATE.match(v):
            return "date"
        if _DATETIME.match(v):
            return "datetime"
    return "varchar"


def _merge(a: str | None, b: str) -> str:
    if a is None or a == b:
        return b
    if {a, b} == {"bigint", "decimal"}:
        return "decimal"
    if {a, b} == {"date", "datetime"}:
        return "datetime"
    return "varchar"


class _Builder:
    def __init__(self, source: str):
        self.source = source
        self.tables: dict[str, dict] = {}

    def table(self, name: str) -> dict:
        return self.tables.setdefault(name, {"cols": {}, "nulls": set(), "fk": {}})

    def add_records(self, name: str, records: list[Any], parent: tuple[str, str] | None):
        t = self.table(name)
        if parent:
            t["fk"][parent[1]] = parent[0]
            t["cols"].setdefault(parent[1], None)
        for rec in records:
            if not isinstance(rec, dict):
                rec = {"value": rec}
            self._walk(name, t, rec, prefix="")
        for col in list(t["cols"]):
            if t["cols"][col] is None:
                t["cols"][col] = "varchar"

    def _walk(self, name: str, t: dict, obj: dict, prefix: str):
        for key, val in obj.items():
            col = standardize(prefix + key)
            if isinstance(val, dict):
                self._walk(name, t, val, prefix=prefix + key + "_")
            elif isinstance(val, list):
                child = f"{name}_{standardize_table(key)}"
                self.add_records(child, val, parent=(name, f"{standardize_table(name)}_id"))
            elif val is None:
                t["cols"].setdefault(col, None)
                t["nulls"].add(col)
            else:
                t["cols"][col] = _merge(t["cols"].get(col), _scalar_type(val))


def infer_from_json(root_name: str, payload: Any, source: str = "api") -> Schema:
    if isinstance(payload, dict):
        # common envelope: {"data": [...]} or {"items": [...]}
        lists = [v for v in payload.values() if isinstance(v, list)
                 and v and isinstance(v[0], dict)]
        records = lists[0] if len(payload) <= 3 and len(lists) == 1 else [payload]
    elif isinstance(payload, list):
        records = payload
    else:
        raise ValueError("JSON must be an object or a list of objects")

    root = standardize(root_name)
    b = _Builder(source)
    b.add_records(root, records, parent=None)

    # Any table that children point at needs an `id`; add a surrogate if missing.
    referenced = {p for spec in b.tables.values() for p in spec["fk"].values()}
    surrogates: set[str] = set()
    for parent in referenced:
        cols = b.tables[parent]["cols"]
        if "id" not in cols:
            b.tables[parent]["cols"] = {"id": "bigint", **cols}
            surrogates.add(parent)

    tables = []
    for name, spec in b.tables.items():
        cols = []
        pk_candidates = {"id", f"{standardize_table(name)}_id"}
        for i, (col, typ) in enumerate(spec["cols"].items(), start=1):
            fk = None
            if col in spec["fk"]:
                parent = spec["fk"][col]
                fk = ForeignKey(ref_table=parent, ref_column="id")
            cols.append(Column(name=col, data_type=typ, nullable=col in spec["nulls"],
                               is_primary_key=col in pk_candidates and fk is None,
                               foreign_key=fk, ordinal=i))
        tables.append(Table(source=source, schema_name="api", name=name, columns=cols))
    return Schema(tables=tables,
                  notes=[f"{t}: no id in payload, surrogate id added"
                         for t in sorted(surrogates)])
