"""Small source schemas from different industries, in a compact notation, plus random rows.

tests/industries/*.json: {"tables": {table: ["column|type|flags|ref_table.ref_column"]},
"kinds": {table: expected kind}}. Flags: k = key, n = nullable. Written for these tests;
no vendor schema is copied.
"""
from __future__ import annotations

import datetime as dt
import json
import random
from pathlib import Path

from dwwizard.ingest.csv_schema import parse_csv_text
from dwwizard.naming import standardize_schema_names
from dwwizard.project import Naming, Project
from dwwizard.sample import SampleTable
from dwwizard.suggest import suggest

HERE = Path(__file__).parent / "industries"
NAMES = sorted(p.stem for p in HERE.glob("*.json"))
HEAD = ("source,schema_name,table_name,column_name,data_type,is_nullable,is_primary_key,"
        "references_table,references_column\n")


def load(name: str) -> dict:
    return json.loads((HERE / f"{name}.json").read_text(encoding="utf-8"))


def _col(c: str) -> tuple[str, str, str, list[str]]:
    p = c.split("|") + ["", "", ""]
    return p[0], p[1], p[2], (p[3].split(".") if p[3] else [])


def schema_csv(tables: dict) -> str:
    out = HEAD
    for t, cols in tables.items():
        for c in cols:
            name, typ, fl, ref = _col(c)
            out += (f's,dbo,{t},{name},"{typ}",{"Y" if "n" in fl else "N"},'
                    f'{"Y" if "k" in fl else "N"},{",".join(ref or ["", ""])}\n')
    return out


def project(tables: dict, target: str = "duckdb", **kw) -> Project:
    text = schema_csv(tables)
    schema = parse_csv_text(text)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    return Project(schema=schema, suggestions=suggest(parse_csv_text(text)),
                   naming=Naming(**naming), target=target, **kw)


def samples(tables: dict, rows: dict) -> dict[str, SampleTable]:
    return {f"s.dbo.{t}": SampleTable(columns=[_col(c)[0] for c in tables[t]],
                                      rows=[list(r) for r in rs]) for t, rs in rows.items()}


# ---------------------------------------------------------------- random rows
def _value(rng: random.Random, typ: str, nullable: bool):
    if nullable and rng.random() < 0.25:
        return None
    base = typ.split("(")[0]
    if base in ("date", "datetime"):
        d = dt.date(2026, 1, 1) + dt.timedelta(days=rng.randrange(60))
        return d.isoformat() + (f" {rng.randrange(24):02d}:15:00" if base == "datetime" else "")
    if base == "bit":
        return rng.random() < 0.5
    if base in ("int", "bigint"):
        return rng.randrange(1, 50)
    if base in ("decimal", "float"):
        return f"{rng.randrange(1, 9999) / 100:.2f}"
    n = int(typ.split("(")[1].rstrip(")")) if "(" in typ else 10
    return "".join(rng.choice("ABCDE") for _ in range(min(n, 3))) if rng.random() < 0.9 else ""


def random_rows(tables: dict, rng: random.Random, n: int = 8) -> dict[str, dict]:
    """{table: {key: row}}; some links point at rows that do not exist yet."""
    out: dict[str, dict] = {}
    for t, cols in tables.items():
        parsed = [_col(c) for c in cols]
        out[t] = {}
        for i in range(1, n + 1):
            row = [_key(rng, typ, i) if "k" in fl and not ref else
                   _link(rng, typ, fl, n) if ref else _value(rng, typ, "n" in fl)
                   for _, typ, fl, ref in parsed]
            out[t][tuple(str(v) for v, c in zip(row, parsed) if "k" in c[2])] = row
    return out


def _key(rng, typ, i):
    if typ.startswith("date"):
        return _value(rng, typ, False)
    return i if "int" in typ else f"K{i}"


def _link(rng, typ, fl, n):
    if "n" in fl and rng.random() < 0.2:
        return None
    i = rng.randrange(1, n + 2)             # n + 1 does not exist: a late or orphan row
    return i if "int" in typ else f"K{i}"


def mutate(tables: dict, rows: dict, rng: random.Random, delete: set[str]) -> dict:
    """Next extract: corrected values, new rows, and rows gone from the `delete` tables."""
    out = {}
    for t, cols in tables.items():
        parsed = [_col(c) for c in cols]
        new = {}
        for k, r in rows[t].items():
            if t in delete and rng.random() < 0.15:
                continue
            new[k] = [v if "k" in fl or rng.random() < 0.7 else
                      (_link(rng, typ, fl, len(rows[t])) if ref else _value(rng, typ, "n" in fl))
                      for v, (_, typ, fl, ref) in zip(r, parsed)]
        extra = random_rows({t: cols}, rng, 10)[t]
        for k, r in list(extra.items())[8:]:
            new.setdefault(k, r)
        out[t] = new
    return out


def as_rows(rows: dict) -> dict[str, list]:
    return {t: list(r.values()) for t, r in rows.items()}
