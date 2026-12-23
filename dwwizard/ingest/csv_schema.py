"""Load table schemas from a CSV file (bronze layer input).

Accepted headers are case-insensitive. INFORMATION_SCHEMA.COLUMNS exports
work as-is. Required: table_name, column_name, data_type.
Optional: source, schema_name, is_nullable, is_primary_key,
references_table, references_column, ordinal.
"""
from __future__ import annotations

import csv
import io
from typing import Iterable

from ..models import Column, ForeignKey, Schema, Table

HEADER_ALIASES = {
    "source": "source", "source_name": "source", "database": "source",
    "table_catalog": "source",
    "schema": "schema_name", "schema_name": "schema_name", "table_schema": "schema_name",
    "table": "table_name", "table_name": "table_name",
    "column": "column_name", "column_name": "column_name",
    "type": "data_type", "data_type": "data_type",
    "nullable": "is_nullable", "is_nullable": "is_nullable",
    "pk": "is_primary_key", "is_pk": "is_primary_key", "is_primary_key": "is_primary_key",
    "fk_table": "references_table", "references_table": "references_table",
    "fk_column": "references_column", "references_column": "references_column",
    "ordinal": "ordinal", "ordinal_position": "ordinal",
}
REQUIRED = {"table_name", "column_name", "data_type"}
TRUE_VALUES = {"1", "y", "yes", "true", "t"}


class SchemaCsvError(ValueError):
    pass


def _flag(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in TRUE_VALUES


def parse_rows(rows: Iterable[dict[str, str]], default_source: str = "default") -> Schema:
    tables: dict[tuple[str, str, str], Table] = {}
    for i, raw in enumerate(rows, start=2):        # row 1 is the header
        row = {HEADER_ALIASES.get(k.strip().lower(), k.strip().lower()): (v or "").strip()
               for k, v in raw.items() if k is not None}
        missing = [f for f in REQUIRED if not row.get(f)]
        if missing:
            raise SchemaCsvError(f"Row {i}: missing {', '.join(sorted(missing))}")
        key = (row.get("source") or default_source, row.get("schema_name") or "dbo",
               row["table_name"])
        table = tables.setdefault(key, Table(source=key[0], schema_name=key[1], name=key[2]))
        fk = None
        if row.get("references_table"):
            fk = ForeignKey(ref_table=row["references_table"],
                            ref_column=row.get("references_column") or "")
        table.columns.append(Column(
            name=row["column_name"],
            data_type=" ".join(row["data_type"].split()).lower(),
            nullable=_flag(row.get("is_nullable"), True),
            is_primary_key=_flag(row.get("is_primary_key"), False),
            foreign_key=fk,
            ordinal=int(row["ordinal"]) if row.get("ordinal", "").isdigit()
            else len(table.columns) + 1,
        ))
    for t in tables.values():
        t.columns.sort(key=lambda c: c.ordinal)
    return Schema(tables=list(tables.values()))


def parse_csv_text(text: str, default_source: str = "default") -> Schema:
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise SchemaCsvError("CSV has no header row")
    headers = {HEADER_ALIASES.get(h.strip().lower(), h.strip().lower())
               for h in reader.fieldnames}
    missing = REQUIRED - headers
    if missing:
        raise SchemaCsvError(f"CSV header missing: {', '.join(sorted(missing))}")
    return parse_rows(reader, default_source)


def parse_csv_file(path: str, default_source: str = "default") -> Schema:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return parse_csv_text(f.read(), default_source)
