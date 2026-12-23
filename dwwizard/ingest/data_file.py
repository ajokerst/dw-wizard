"""Start from a data file (CSV, TSV, TXT or Excel) instead of a schema.

Every column lands in bronze as text, exactly as written, so a bad value is never lost.
The types come from the values: silver converts, and values that do not fit show up in the
data quality checks.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from typing import Any

from ..models import Column, Schema, Table
from ..naming import standardize

LAND_AS = "nvarchar(4000)"
MAX_ROWS = 200_000              # rows read to work out the types
EXCEL = (".xlsx", ".xlsm")


class DataFileError(ValueError):
    pass


def _cell(v: Any) -> Any:
    if v is None or isinstance(v, str):
        return None if v is None or not v.strip() else v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _headers(raw: list[Any]) -> list[str]:
    out: list[str] = []
    for i, h in enumerate(raw, 1):
        name = re.sub(r"\s+", " ", str(h or "")).strip() or f"column_{i}"
        base, n = name, 2
        while name.lower() in {x.lower() for x in out}:
            name, n = f"{base}_{n}", n + 1
        out.append(name)
    return out


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16") if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("cp1252", errors="replace")      # Excel's "CSV" on Windows


def _delimiter(text: str) -> str:
    head = "\n".join(text.splitlines()[:20])
    try:
        return csv.Sniffer().sniff(head, delimiters=",;\t|").delimiter
    except csv.Error:
        first = text.splitlines()[0] if text else ""
        return max(",;\t|", key=first.count)


def read_tables(name: str, data: bytes) -> list[tuple[str, list[str], list[list[Any]], bool, str]]:
    """[(table name, columns, rows, every row was read, delimiter or sheet name)]"""
    stem, _, ext = name.replace("\\", "/").split("/")[-1].rpartition(".")
    if f".{ext.lower()}" in EXCEL:
        import openpyxl
        try:
            book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception as e:
            raise DataFileError(f"Could not open {name} as an Excel file: {e}")
        out = []
        sheets = [ws for ws in book.worksheets if ws.sheet_state == "visible"]
        for ws in sheets:
            it = ws.iter_rows(values_only=True)
            head = next((r for r in it if any(c not in (None, "") for c in r)), None)
            if head is None:
                continue
            width = max(i for i, c in enumerate(head) if c not in (None, "")) + 1
            rows, whole = [], True
            for r in it:
                if len(rows) >= MAX_ROWS:
                    whole = False
                    break
                vals = [_cell(v) for v in (list(r) + [None] * width)[:width]]
                if any(v is not None for v in vals):
                    rows.append(vals)
            table = stem if len(sheets) == 1 else ws.title
            out.append((table, _headers(list(head[:width])), rows, whole, ws.title))
        if not out:
            raise DataFileError(f"{name} has no sheet with data")
        return out
    if ext.lower() == "xls":
        raise DataFileError("Old .xls files are not supported. Save it as .xlsx in Excel first")
    text = _decode(data)
    if not text.strip():
        raise DataFileError(f"{name} is empty")
    delim = _delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    head = next((r for r in reader if any(c.strip() for c in r)), [])
    rows, whole = [], True
    for r in reader:
        if len(rows) >= MAX_ROWS:
            whole = False
            break
        if any(c.strip() for c in r):
            rows.append([_cell(v) for v in (r + [None] * len(head))[:len(head)]])
    return [(stem or name, _headers(head), rows, whole, delim)]


def guess_key(table: str, cols: list[str], rows: list[list[Any]]) -> str | None:
    """A filled, never-repeating column named like an identifier, the table's own first."""
    own = standardize(table).split("_")[-1].rstrip("s")
    best = None
    for i, c in enumerate(cols):
        words = standardize(c).split("_")
        if words[-1] not in ("id", "key", "number", "code", "guid", "uuid"):
            continue
        vals = [r[i] for r in rows]
        if not vals or None in vals or len(set(vals)) != len(vals):
            continue
        rank = (words == ["id"] or own in [w.rstrip("s") for w in words[:-1]], -i)
        if best is None or rank > best[0]:
            best = (rank, c)
    return best[1] if best else None


def load(name: str, data: bytes, source: str) -> tuple[Schema, dict, bool, dict]:
    """(schema with text types, {table key: rows}, every row was read, {table: its file})"""
    schema, samples, whole, files = Schema(), {}, True, {}
    file = name.replace("\\", "/").split("/")[-1]
    part = "sheet" if file.lower().endswith(EXCEL) else "delimiter"
    for table, cols, rows, all_read, detail in read_tables(name, data):
        if not rows:
            schema.notes.append(f"{table}: no data rows, so its column types are all text")
        key = guess_key(table, cols, rows)
        t = Table(source=source, schema_name="files", name=table, columns=[
            Column(name=c, data_type=LAND_AS, nullable=c != key and
                   (not rows or any(r[i - 1] is None for r in rows)), is_primary_key=c == key,
                   ordinal=i) for i, c in enumerate(cols, 1)])
        schema.tables.append(t)
        samples[t.full_name.lower()] = (cols, rows)
        whole = whole and all_read
        files[table] = {"name": file, part: detail}
        schema.notes.append(f"{table}: {len(rows):,}{'' if all_read else '+'} rows read"
                            + (f", '{key}' never repeats so it is the key"
                               if key else ", no key column found (pick one in step 2)"))
    return schema, samples, whole, files

