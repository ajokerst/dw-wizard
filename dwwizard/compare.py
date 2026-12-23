"""Compare the design with a warehouse that already exists, and script only the difference.

Reads table and column metadata only. The script adds what is missing and widens what is too
small. It never drops a table or a column and never shrinks a type: those are listed, with the
reason, for a person to decide.
"""
from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from .design import CType, Design, canonical, render_type
from .ingest.db_metadata import ConnectionRequest, SourceKind, read_schema
from .sqlgen import (AUDIT_COLUMNS_DDL, DATE_COLUMNS, bronze_ddl, bronze_table_columns, gold_ddl,
                     history_columns, qtable, qtarget)

READS = {"tsql": (SourceKind.SQLSERVER,), "fabric": (SourceKind.FABRIC,),
         "spark": (SourceKind.FABRIC,), "duckdb": (SourceKind.DUCKDB,)}
INTS = ["smallint", "int", "bigint"]


class Difference(BaseModel):
    table: str
    column: Optional[str] = None
    kind: Literal["new_table", "new_column", "wider", "type", "extra_column", "extra_table",
                  "blocks_load"]
    now: str = ""
    want: str = ""
    note: str = ""


class Comparison(BaseModel):
    differences: list[Difference] = Field(default_factory=list)
    same: int = 0               # tables that match
    found: int = 0              # warehouse tables looked at
    sql: str = ""


def expected(d: Design) -> dict[str, list[tuple[str, CType, bool]]]:
    out = {f"bronze.{s.bronze_name}": bronze_table_columns(d, s) for s in d.silver}
    for g in d.gold:
        out[f"gold.{g.name}"] = [(c.name, c.ctype, c.nullable) for c in g.columns]
        if g.history:
            out[f"gold.{g.history}"] = history_columns(d, g)
    if d.date_dim:
        out["gold.dim_date"] = list(DATE_COLUMNS)
    if d.audit_dim:
        out["gold.dim_audit"] = list(AUDIT_COLUMNS_DDL)
    return out


def _wider(now: CType, want: CType) -> bool:
    """Every value that fits `now` also fits `want`."""
    if now.base == want.base == "varchar":
        return (want.unicode or not now.unicode) and (
            want.length is None or (now.length is not None and want.length >= now.length))
    if now.base in INTS and want.base in INTS:
        return INTS.index(want.base) >= INTS.index(now.base)
    if want.base == "decimal":
        whole = (want.precision or 18) - (want.scale or 0)
        if now.base == "decimal":
            return (want.scale or 0) >= (now.scale or 0) and \
                whole >= (now.precision or 18) - (now.scale or 0)
        if now.base in INTS:
            return whole >= {"smallint": 5, "int": 10, "bigint": 19}[now.base]
    return now.base == "date" and want.base == "datetime"


def compare(d: Design, req: ConnectionRequest, connection: Any = None) -> Comparison:
    if req.kind not in READS[d.target]:
        raise ValueError(f"The design targets {d.target}; connect to a "
                         f"{READS[d.target][0].value} warehouse to compare")
    req = req.model_copy(update={"schemas": None, "include_views": False})
    have = {f"{t.schema_name}.{t.name}".lower(): t
            for t in read_schema(req, connection).tables
            if t.schema_name.lower() in ("bronze", "gold")}
    t = d.target
    want = expected(d)
    ddl = {f"bronze.{n}": s for n, s in bronze_ddl(d)} | {f"gold.{n}": s for n, s in gold_ddl(d)}
    out = Comparison(found=len(have))
    creates, adds, widens, manual = [], [], [], []

    def rendered(ct: CType) -> str:
        return render_type(ct, t)
    for name, cols in want.items():
        table = have.get(name.lower())
        schema, short = name.split(".", 1)
        full = qtable(schema, short, t)
        if table is None:
            out.differences.append(Difference(table=name, kind="new_table",
                                              want=f"{len(cols)} columns"))
            creates.append(ddl[name])
            continue
        before = len(out.differences)
        now = {c.name.lower(): c for c in table.columns}
        for col, ct, nullable in cols:
            c = now.pop(col.lower(), None)
            if c is None:
                note = "" if nullable else ("Rows already loaded have no value for it, so it is "
                                            "added as optional. Reload the table to fill it")
                out.differences.append(Difference(table=name, column=col, kind="new_column",
                                                  want=rendered(ct), note=note))
                add = f"{qtarget(col, t)} {rendered(ct)}"
                adds.append(f"ALTER TABLE {full} ADD COLUMNS ({add});" if t == "spark" else
                            f"ALTER TABLE {full} ADD COLUMN {add};" if t == "duckdb" else
                            f"ALTER TABLE {full} ADD {add} NULL;")
                continue
            have_t = canonical(c.data_type)
            if rendered(have_t) == rendered(ct):
                continue
            alter = f"ALTER TABLE {full} ALTER COLUMN {qtarget(col, t)} " + (
                f"SET DATA TYPE {rendered(ct)};" if t == "duckdb" else
                f"{rendered(ct)} {'NULL' if c.nullable else 'NOT NULL'};")
            if _wider(have_t, ct) and t in ("tsql", "duckdb"):
                note = "Drop and re-create any index or key on it first" if t == "tsql" and \
                    (c.is_primary_key or have_t.base != ct.base) else ""
                out.differences.append(Difference(table=name, column=col, kind="wider",
                                                  now=rendered(have_t), want=rendered(ct),
                                                  note=note))
                widens.append((f"-- {note}.\n" if note else "") + alter)
            else:
                if _wider(ct, have_t):
                    note = "The warehouse column is already bigger. Nothing to do"
                elif t in ("fabric", "spark"):
                    note = "This platform cannot change a column's type. Rebuild the table"
                else:
                    note = "Values may not fit or convert. Check them, then change it by hand"
                out.differences.append(Difference(table=name, column=col, kind="type",
                                                  now=rendered(have_t), want=rendered(ct),
                                                  note=note))
                if "Nothing to do" not in note:
                    manual.append(f"-- {name}.{col}: {rendered(have_t)} -> {rendered(ct)}. {note}."
                                  + (f"\n-- {alter}" if t in ("tsql", "duckdb") else ""))
        for c in now.values():
            if not c.nullable and t != "duckdb":
                out.differences.append(Difference(
                    table=name, column=c.name, kind="blocks_load", now=c.data_type,
                    note="Not in the design and does not allow empty values, so inserts fail "
                         "unless it has a default"))
                ct = canonical(c.data_type)
                manual.append(f"-- {name}.{c.name} is not in the design and is NOT NULL: new rows "
                              "will fail unless it has a default.\n"
                              f"-- ALTER TABLE {full} ALTER COLUMN {qtarget(c.name, t)} "
                              f"{rendered(ct)} NULL;")
            else:
                out.differences.append(Difference(table=name, column=c.name, kind="extra_column",
                                                  now=c.data_type, note="Not in the design. Kept"))
        out.same += len(out.differences) == before
    known = {n.lower() for n in want}
    for key, table in have.items():
        if key not in known:
            out.differences.append(Difference(table=f"{table.schema_name}.{table.name}",
                                              kind="extra_table",
                                              now=f"{len(table.columns)} columns",
                                              note="Not in the design. Kept"))
    sep = "\nGO\n\n" if t in ("tsql", "fabric") else "\n\n"
    parts = []
    for title, items in (("New tables", creates), ("New columns", adds),
                         ("Columns made bigger", widens), ("Decide by hand", manual)):
        if items:
            joined = (sep if title != "Decide by hand" else "\n").join(items)
            parts.append(f"-- ---- {title}\n{joined}")
    out.sql = sep.join(parts)
    return out


def script(c: Comparison, header: str, target: str) -> str:
    if not c.sql:
        return header + "\n-- The warehouse already matches the design.\n"
    views = "sql/02_silver_views.sql" + (" and sql/05_load_procedures.sql"
                                         if target in ("tsql", "fabric") else "")
    return (header + "-- Adds and widens only. Nothing is dropped or made smaller.\n\n" + c.sql
            + f"\n\n-- Then run {views}: they replace the old versions.\n")
