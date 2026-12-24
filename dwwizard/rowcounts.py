"""Did everything arrive? Rows per table in the source, bronze, silver and gold, compared after
every load, with the reason for every difference.

ops.source_rows holds what each source said it had, written just before it was copied.
ops.row_counts keeps one line per table per load.
"""
from __future__ import annotations

from . import dq
from .design import CType, Design, GTable, STable
from .pipelines import empties_bronze
from .project import Check, Project
from .sqlgen import filtered_keys, finalize, lit, q, qt

STEP = 8990             # in ops.run_log: after the gold steps, before the data checks
_NAME, _BIG = CType("varchar", length=300), CType("bigint")
SOURCE_ROWS = [("bronze_table", _NAME, False), ("source_rows", _BIG, False),
               ("counted_at", CType("datetime"), False)]
ROW_COUNTS = [("run_id", CType("varchar", length=200), False), ("source_table", _NAME, False),
              ("source_rows", _BIG, True), ("bronze_rows", _BIG, False),
              ("not_arrived", _BIG, False), ("older_copies", _BIG, False),
              ("filtered_out", _BIG, False), ("silver_rows", _BIG, False),
              ("gold_table", _NAME, True), ("not_in_gold", _BIG, False)]


def key_columns(s: STable) -> list[str]:
    """The key, as bronze names it. Empty: a row cannot be told apart in bronze."""
    cols = [s.col(k) for k in s.natural_key]
    return [c.bronze for c in cols] if cols and all(c and c.bronze for c in cols) else []


def countable(p: Project, s: STable) -> bool:
    """Can the number of rows in the source be compared with bronze? A table that is copied by
    changes needs a declared key: only then is one source row one key."""
    if empties_bronze(p, s):
        return True
    declared = {c.name for t in p.schema_.tables if f"{t.source}.{t.schema_name}.{t.name}".lower()
                == s.key for c in t.columns if c.is_primary_key}
    return bool(declared) and declared == set(key_columns(s))


def gold_of(d: Design, s: STable) -> tuple[GTable | None, bool]:
    """(the gold table that must hold every row of this silver view, can it be checked)."""
    views = {s.name} | {x.name for x in d.shared if any(m.view == s.name for m in x.members)}
    own = [g for g in d.gold if g.silver in views and not g.junk_cols]
    for g in own:
        if dq.complete_keys(g):
            return g, True
    if own:
        return own[0], False
    return next((g for g in d.gold if any(j.silver == s.name for j in g.joins)), None), False


def _missing(d: Design, s: STable, g: GTable) -> str:
    if g.silver == s.name:
        return dq.failing_rows_sql(Check(id="x", table=f"gold.{g.name}", kind="complete",
                                         columns=dq.complete_keys(g)), d)
    # one source of a shared table: found back by its match ID
    m = next(m for x in d.shared if x.name == g.silver for m in x.members if m.view == s.name)
    mid = g.natural_key[0]
    return (f'SELECT "s".{q(m.key)} FROM {qt("silver", s.name)} AS "s" WHERE "s".{q(m.key)} '
            f'IS NOT NULL AND NOT EXISTS (SELECT 1 FROM {qt("gold", g.name)} AS "g" WHERE '
            f'"g".{q(mid)} = "s".{q(m.picks[mid])})')


def _count(inner: str) -> str:
    return f'(SELECT COUNT(*) FROM ({inner}) AS "n")'


def _line(d: Design, p: Project, s: STable) -> str:
    bronze = qt("bronze", s.bronze_name)
    keys = key_columns(s)
    source = "CAST(NULL AS BIGINT)"
    arrived = "0"
    if countable(p, s):
        source = (f'(SELECT MAX("source_rows") FROM {qt("ops", "source_rows")} WHERE '
                  f'"bronze_table" = {lit(s.bronze_name)})')
        arrived = f"(SELECT COUNT(*) FROM {bronze})" if empties_bronze(p, s) else _count(
            f'SELECT DISTINCT {", ".join(map(q, keys))} FROM {bronze} WHERE '
            + " AND ".join(f"{q(k)} IS NOT NULL" for k in keys))
    gone = filtered_keys(s, s.natural_key) if s.natural_key else None
    filtered = _count(gone) if gone else "0" if not s.unfiltered else \
        f'(SELECT COUNT(*) FROM {bronze}) - (SELECT COUNT(*) FROM {qt("silver", s.name)})'
    g, checked = gold_of(d, s)
    return (f'SELECT {lit(f"{s.source}.{s.schema_name}.{s.table}")} AS "source_table", '
            f'{source} AS "source_rows", {arrived} AS "arrived", '
            f'(SELECT COUNT(*) FROM {bronze}) AS "bronze_rows", '
            f'{filtered} AS "filtered_out", '
            f'(SELECT COUNT(*) FROM {qt("silver", s.name)}) AS "silver_rows", '
            f'{lit("gold." + g.name) if g else "NULL"} AS "gold_table", '
            f'{_count(_missing(d, s, g)) if g and checked else "0"} AS "not_in_gold"')


def select(d: Design, p: Project) -> str:
    """One line per source table (DuckDB syntax)."""
    lines = " UNION ALL ".join(_line(d, p, s) for s in d.silver)
    return ('SELECT "c"."source_table", "c"."source_rows", "c"."bronze_rows", '
            'CASE WHEN "c"."source_rows" > "c"."arrived" THEN "c"."source_rows" - "c"."arrived" '
            'ELSE 0 END AS "not_arrived", '
            'CASE WHEN "c"."bronze_rows" > "c"."silver_rows" + "c"."filtered_out" THEN '
            '"c"."bronze_rows" - "c"."silver_rows" - "c"."filtered_out" ELSE 0 END '
            'AS "older_copies", "c"."filtered_out", "c"."silver_rows", "c"."gold_table", '
            f'"c"."not_in_gold" FROM ({lines}) AS "c"')


def insert(d: Design, p: Project, run: str) -> str:
    """Target SQL that stores this load's counts. run: SQL for the run's ID."""
    names = ", ".join(q(n) for n, _, _ in ROW_COUNTS)
    sql = finalize(f'INSERT INTO {qt("ops", "row_counts")} ({names}) SELECT \'dw_run_marker\', '
                   f'"r".* FROM ({select(d, p)}) AS "r"', d.target)
    assert "'dw_run_marker'" in sql
    return sql.replace("'dw_run_marker'", run, 1)
