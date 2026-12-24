"""Read table schemas from a data contract file (Open Data Contract Standard v3, YAML or JSON).

Tables, columns, types, keys, required columns and links between tables. Rules and service
levels in the file are not read: step 6c suggests its own.
"""
from __future__ import annotations

from typing import Any

import yaml

from ..models import Column, ForeignKey, Schema, Table

TYPES = {"string": "varchar(255)", "integer": "bigint", "number": "decimal(18,4)",
         "boolean": "boolean", "date": "date", "timestamp": "datetime", "time": "time"}


class ContractError(ValueError):
    pass


def _list(x: Any) -> list[dict]:
    return [i for i in x if isinstance(i, dict)] if isinstance(x, list) else []


def _type(c: dict) -> str:
    physical = c.get("physicalType")
    if isinstance(physical, str) and physical.strip():
        return physical.strip().lower()
    logical = str(c.get("logicalType") or "string").lower()
    size = (c.get("logicalTypeOptions") or {}).get("maxLength") \
        if isinstance(c.get("logicalTypeOptions"), dict) else None
    if logical == "string" and isinstance(size, int) and size > 0:
        return f"varchar({size})"
    return TYPES.get(logical, "varchar(255)")


def parse(text: str, source: str = "") -> Schema:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ContractError(f"This is not a YAML file the wizard can read: {str(e)[:200]}") from e
    if not isinstance(doc, dict) or doc.get("kind") != "DataContract" or \
            not str(doc.get("apiVersion", "")).startswith("v3"):
        raise ContractError("This is not a data contract in the Open Data Contract Standard, "
                            "version 3 (kind: DataContract, apiVersion: v3...).")
    source = source or str(doc.get("name") or "contract")
    tables, notes, skipped = [], [], 0
    for obj in _list(doc.get("schema")):
        physical = str(obj.get("physicalName") or obj.get("name") or "").strip("[]\" ")
        if not physical:
            continue
        schema_name, _, name = physical.rpartition(".")
        t = Table(source=source, schema_name=schema_name.split(".")[-1].strip("[]\"") or "dbo",
                  name=name.strip("[]\""))
        links = {}
        for r in _list(obj.get("relationships")):       # from orders.customer_id to customers.id
            if isinstance(r.get("from"), str) and isinstance(r.get("to"), str):
                links[r["from"].split(".")[-1]] = r["to"]
        for i, c in enumerate(_list(obj.get("properties")), start=1):
            column = str(c.get("physicalName") or c.get("name") or "")
            if not column or c.get("logicalType") in ("object", "array", "map", "vector"):
                skipped += 1
                continue
            to = next((r["to"] for r in _list(c.get("relationships"))
                       if isinstance(r.get("to"), str)), links.get(str(c.get("name"))))
            fk = None
            if to and "/" not in to and "." in to:
                fk = ForeignKey(ref_table=to.split(".")[-2], ref_column=to.split(".")[-1])
            key = bool(c.get("primaryKey"))
            t.columns.append(Column(name=column, data_type=_type(c), is_primary_key=key,
                                    nullable=not (key or c.get("required")), foreign_key=fk,
                                    ordinal=i))
        if t.columns:
            tables.append(t)
    if not tables:
        raise ContractError("The contract lists no tables with columns.")
    names = {str(o.get("name")): o for o in _list(doc.get("schema"))}
    for t in tables:            # links name the contract's table names; tables carry real ones
        for c in t.columns:
            if c.foreign_key and c.foreign_key.ref_table in names:
                real = str(names[c.foreign_key.ref_table].get("physicalName")
                           or c.foreign_key.ref_table)
                c.foreign_key.ref_table = real.split(".")[-1].strip("[]\"")
    if skipped:
        notes.append(f"{skipped} nested column(s) in the contract were left out.")
    return Schema(tables=tables, notes=notes)
