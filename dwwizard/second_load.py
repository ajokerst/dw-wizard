"""Step 5: make up a second load from the sample rows, and say what it did to gold.

The made-up load holds each touched table in full. A full-copy source gets rows changed,
added and removed. A changes-only source never loses a row: run_test adds only the rows that
differ to bronze, the way an incremental copy would.

No randomness and no clock: the same samples give the same second load.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import itertools
import string
from collections import Counter
from typing import Any, Optional

import duckdb
from pydantic import BaseModel

from .design import CType, Design, GTable, STable
from .naming import standardize
from .project import Project
from .sqlgen import create_table, finalize, q, qt, schema_ddl, silver_select

ORIGIN = "made up"


# ---------------------------------------------------------------- values
def _empty(v: Any) -> bool:
    return v is None or str(v).strip() == ""


def _when(v: Any) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(str(v).strip()[:19])
    except ValueError:
        return None


def _date_text(t: dt.datetime, ctype: CType) -> str:
    return t.date().isoformat() if ctype.base == "date" else t.isoformat(sep=" ")


def _number(v: Any) -> Optional[decimal.Decimal]:
    try:
        n = decimal.Decimal(str(v).strip())
    except decimal.InvalidOperation:
        return None
    return n if n.is_finite() else None


_FLIPS = [("true", "false"), ("yes", "no"), ("y", "n"), ("1", "0"), ("t", "f")]


def _flip(v: Any) -> Any:
    if isinstance(v, bool):
        return not v
    text = str(v).strip()
    for a, b in _FLIPS:
        for x, y in ((a, b), (b, a)):
            if text.lower() == x:
                return y.upper() if text.isupper() else y.title() if text.istitle() else y
    return None


def _fit(base: str, suffix: str, length: Optional[int]) -> str:
    return (base if length is None else base[:max(length - len(suffix), 0)]) + suffix


def other_value(v: Any, ctype: CType, present: list[Any]) -> Any:
    """A different, valid value. A column whose values repeat (a city, a status) takes
    another value it already holds; anything else is nudged."""
    seen = [str(x) for x in present if not _empty(x)]
    distinct = sorted(set(seen))
    if ctype.base == "boolean":
        return True if _empty(v) else _flip(v)
    if len(distinct) > 1 and len(distinct) < len(seen):
        after = [x for x in distinct if x > str(v)] if not _empty(v) else []
        return (after or [x for x in distinct if x != str(v)])[0]
    if ctype.base == "varchar":
        text = "New value" if _empty(v) else str(v)
        out = _fit(text, " 2", ctype.length)
        if _empty(v):
            out = text if ctype.length is None else text[:ctype.length]
        if out == str(v) or (ctype.length is not None and ctype.length < 3):
            out = text[:(ctype.length or 1) - 1] + ("Y" if text.endswith("X") else "X")
        return out
    if ctype.is_numeric:
        n = decimal.Decimal(0) if _empty(v) else _number(v)
        if n is None:
            return None
        limit = {"smallint": 32767, "int": 2147483647}.get(ctype.base)
        if ctype.base == "decimal":
            limit = decimal.Decimal(10) ** ((ctype.precision or 18) - (ctype.scale or 0)) - 1
        up = n + 1 if limit is None or n + 1 <= limit else n - 1
        return str(up)
    if ctype.is_temporal:
        t = _when(v)
        return _date_text((t or dt.datetime(2026, 1, 1)) + dt.timedelta(days=1), ctype)
    return None


def corrected(v: Any, ctype: CType) -> Optional[str]:
    """An amount put right: about ten percent more (one more for whole numbers)."""
    n = _number(v)
    if n is None:
        return None
    if ctype.base in ("int", "smallint", "bigint"):
        return other_value(v, ctype, [])
    places = decimal.Decimal(1).scaleb(-(ctype.scale if ctype.scale is not None else 2))
    step = max(abs(n) / 10, places if ctype.base == "decimal" else decimal.Decimal(1))
    new = (n + step).quantize(places)
    if ctype.base == "decimal":
        top = decimal.Decimal(10) ** ((ctype.precision or 18) - (ctype.scale or 0))
        if abs(new) >= top:
            new = (n - step).quantize(places)
    return str(new)


def new_key(template: Any, ctype: CType, present: list[Any]) -> Any:
    """A key value nobody has: one above the highest number, or text with a suffix."""
    taken = {str(x) for x in present if not _empty(x)} | {"-1"}
    if ctype.is_numeric:
        numbers = [n for n in map(_number, taken) if n is not None]
        return str(int(max(numbers, default=decimal.Decimal(0))) + 1)
    if ctype.is_temporal:
        days = [t for t in map(_when, taken) if t]
        return _date_text(max(days, default=dt.datetime(2026, 1, 1)) + dt.timedelta(days=1),
                          ctype)
    if ctype.base != "varchar":
        return None
    for i in range(2, 1000):
        out = _fit(str(template), f"-{i}", ctype.length)
        if out not in taken and (ctype.length is None or len(out) <= ctype.length):
            return out
    chars = string.ascii_uppercase + string.digits
    for combo in itertools.product(chars, repeat=min(ctype.length or 3, 3)):
        out = "".join(combo)
        if out not in taken:
            return out
    return None


# ---------------------------------------------------------------- one source table
class _Table:
    def __init__(self, p: Project, d: Design, s: STable, sample, con):
        self.p, self.d, self.s, self.sample, self.con = p, d, s, sample, con
        self.rows = [list(r) + [None] * (len(sample.columns) - len(r)) for r in sample.rows]
        self.removed: set[int] = set()
        self.touched: set[int] = set()
        self.added: list[list[Any]] = []
        self.full = p.extracts.get(s.source) == "full"
        low = {c.lower(): i for i, c in enumerate(sample.columns)}
        std = {standardize(c): i for i, c in enumerate(sample.columns)}
        self.types = {n: s.casts.get(n, t) for n, t, _ in s.bronze_columns}
        self.index = {}
        for n in self.types:
            i = low.get(n.lower(), std.get(standardize(n)))
            if i is not None:
                self.index[n] = i
        self.bronze = {c.name: c.bronze for c in s.columns if c.bronze and not c.fold}
        self.filtered = any(r.table == s.key and r.enabled and r.kind == "filter"
                            for r in p.rules)
        self.ruled: set[str] = set()                # bronze columns a business rule reads
        for r in p.rules:
            if r.table == s.key and r.enabled:
                self.ruled |= {c for c in [r.column, *r.columns,
                                           r.left.column if r.left else None,
                                           r.right.column if r.right else None] if c}
        self.key = [self.bronze[k] for k in s.natural_key if k in self.bronze]
        if not all(k in self.index for k in self.key):
            self.key = []
        counts = Counter(self.key_of(r) for r in self.rows)
        self.good = [i for i, r in enumerate(self.rows)          # safe to build on
                     if (not self.key or (counts[self.key_of(r)] == 1
                                          and not any(map(_empty, self.key_of(r, raw=True)))))
                     and self.passes(r)]

    def get(self, row: list, col: str) -> Any:
        return row[self.index[col]] if col in self.index else None

    def set(self, row: list, col: str, value: Any) -> None:
        row[self.index[col]] = value

    def values(self, col: str) -> list[Any]:
        return [self.get(r, col) for r in self.rows + self.added]

    def key_of(self, row: list, raw: bool = False) -> tuple:
        vals = tuple(self.get(row, k) for k in self.key)
        return vals if raw else tuple(str(v) for v in vals)

    def name(self, row: list) -> str:
        if self.key:
            return f"{self.s.table} {'/'.join(self.key_of(row))}"
        return f"{self.s.table} row"

    def passes(self, row: list) -> bool:
        """Does the row get through the filter rules of this table?"""
        if not self.filtered:
            return True
        from .sample import SampleTable, _load_one
        table = qt("bronze", self.s.bronze_name)
        self.con.execute(create_table("bronze", self.s.bronze_name,
                                      [(n, t, True) for n, t, _ in self.s.bronze_columns],
                                      "duckdb"))
        self.con.execute(f"DELETE FROM {table}")
        _load_one(self.con, self.s, SampleTable(columns=self.sample.columns, rows=[row]), [], [])
        sql, _ = silver_select(dataclasses.replace(self.s, dedupe=False, folds=[]), self.p.rules)
        try:
            return bool(self.con.execute(
                f"SELECT COUNT(*) FROM ({finalize(sql, 'duckdb', pretty=False)}) AS x"
            ).fetchone()[0])
        except duckdb.Error:
            return False

    def stamp_columns(self) -> list[str]:
        """Last-changed and effective-date columns: they move forward on changed rows."""
        silver = [self.s.order_by] + [g.effective_col for g in self.d.gold
                                      if g.silver == self.s.name]
        return list(dict.fromkeys(self.bronze[c] for c in silver
                                  if c in self.bronze and self.bronze[c] in self.index))

    def stamp(self, row: list, fallback: dt.datetime) -> None:
        for col in self.stamp_columns():
            ctype = self.types[col]
            present = [v for v in (self.get(r, col) for r in self.rows) if not _empty(v)]
            if ctype.is_temporal:
                latest = max((t for t in map(_when, present) if t), default=fallback)
                self.set(row, col, _date_text(latest + dt.timedelta(days=1), ctype))
            elif ctype.is_numeric:
                top = max((n for n in map(_number, present) if n is not None), default=0)
                self.set(row, col, str(int(top) + 1))

    def changed(self) -> bool:
        return bool(self.removed or self.touched or self.added)

    def result(self):
        from .sample import SampleTable
        rows = [r for i, r in enumerate(self.rows) if i not in self.removed] + self.added
        return SampleTable(columns=self.sample.columns, rows=rows, origin=ORIGIN)


# ---------------------------------------------------------------- the made-up load
class SecondLoad(BaseModel):
    samples2: dict[str, Any]
    changes: list[str]


class _Maker:
    def __init__(self, p: Project, d: Design, samples, con):
        self.p, self.d, self.changes = p, d, []
        by_name = {s.name: s for s in d.silver}
        self.tables = {s.name: _Table(p, d, s, samples[s.key], con) for s in by_name.values()
                       if s.key in samples and samples[s.key].rows}
        days = [t for tb in self.tables.values() for r in tb.rows for v in r
                if isinstance(v, str) and len(v) >= 10 and v[4:5] == "-" for t in [_when(v)] if t]
        self.latest = max(days, default=dt.datetime(2026, 1, 1))
        self.declared = {(f"{t.source}.{t.schema_name}.{t.name}".lower(), c.name)
                         for t in p.schema_.tables for c in t.columns if c.foreign_key}
        self.dims = [g for g in d.gold if g.is_dim and not g.junk_cols and not g.mini_of
                     and g.silver in self.tables]
        self.facts = [g for g in d.gold if g.kind == "fact" and g.silver in self.tables]
        self.checked = {(c.table.split(".")[-1], col) for c in p.checks
                        if c.enabled and c.kind == "accepted_values" for col in c.columns}
        self.facts.sort(key=self._fact_rank, reverse=True)

    def _fact_rank(self, g: GTable):
        t = self.tables[g.silver]
        linked = [lk for lk in g.links if lk.src == "s" and self._dim(lk.dim)]
        return (bool(t.good), bool(g.grain) and not g.append_only,
                any(c.role == "measure" and c.src == "s" for c in g.columns), len(linked))

    def _dim(self, name: str) -> Optional[GTable]:
        return next((g for g in self.dims if g.name == name), None)

    def _foreign(self, t: _Table) -> set[str]:
        """Bronze columns of a table that point somewhere else."""
        out = {c for c in t.types if (t.s.key, c) in self.declared}
        for g in self.d.gold:
            if g.silver == t.s.name:
                out |= {t.bronze[a] for lk in g.links if lk.src == "s"
                        for a, _ in lk.pairs if a in t.bronze}
        out |= {t.bronze[fk] for _, _, fk, _ in t.s.folds if fk in t.bronze}
        return out

    def _attributes(self, g: GTable) -> list[tuple[bool, str]]:
        """(tracked, bronze column) of the values a dimension row may change."""
        t = self.tables[g.silver]
        fixed = set(t.key) | self._foreign(t) | t.ruled | set(t.stamp_columns())
        out = []
        for c in g.columns:
            col = t.bronze.get(c.silver) if c.role == "attribute" else None
            sc = t.s.col(c.silver) if col else None
            if (not col or col not in t.index or col in fixed or sc.is_audit
                    or (g.name, c.name) in self.checked or (t.s.name, c.name) in self.checked
                    or standardize(col).endswith(("_id", "_key", "_sk"))
                    or t.types[col].base in ("binary", "time")):
                continue
            tracked = g.scd_type in (2, 3, 4, 6) and c.silver in g.tracked
            out.append((tracked, col))
        return sorted(out, key=lambda x: not x[0])      # tracked first, else design order

    def _used(self, fact: GTable, lk) -> list[int]:
        """Rows of the linked dimension that a fact row points at."""
        dim = self._dim(lk.dim)
        ft, dtab = self.tables[fact.silver], self.tables[dim.silver]
        if not all(a in ft.bronze and b in dtab.bronze for a, b in lk.pairs):
            return []
        refs = {tuple(str(ft.get(ft.rows[i], ft.bronze[a])) for a, _ in lk.pairs)
                for i in ft.good}
        return [i for i in dtab.good
                if tuple(str(dtab.get(dtab.rows[i], dtab.bronze[b])) for _, b in lk.pairs) in refs]

    def _links(self) -> list[tuple[GTable, Any]]:
        return [(f, lk) for f in self.facts for lk in f.links
                if lk.src == "s" and self._dim(lk.dim)]

    def _spoken_for(self, t: _Table, col: str) -> list[Any]:
        """Values other rows already use for this key, also ones that match nothing yet: a new
        row must not turn an orphan reference into a link."""
        out = list(t.values(col))
        for other in self.tables.values():
            out += [v for c in other.index if standardize(c) == standardize(col)
                    for v in other.values(c)]
        for g in self.d.gold:
            ft = self.tables.get(g.silver)
            for lk in g.links if ft else []:
                dim = self._dim(lk.dim)
                if dim and dim.silver == t.s.name and lk.src == "s":
                    out += [v for a, b in lk.pairs if t.bronze.get(b) == col and a in ft.bronze
                            for v in ft.values(ft.bronze[a])]
        return out

    # ---- steps
    def change_dimension(self) -> Optional[tuple[str, int]]:
        def rank(g: GTable):
            linked = bool(self.facts) and any(lk.dim == g.name for lk in self.facts[0].links)
            return (any(tr for tr, _ in self._attributes(g)), linked, g.kind == "dimension",
                    len(self.tables[g.silver].good))
        for g in sorted((g for g in self.dims if g.scd_type != 0), key=rank, reverse=True):
            t, cols = self.tables[g.silver], self._attributes(g)
            if not cols or not t.good:
                continue
            used = [i for f, lk in self._links() if lk.dim == g.name for i in self._used(f, lk)]
            i = (used or t.good)[0]
            row = list(t.rows[i])
            said = []
            for _, col in cols:
                old = t.get(row, col)
                new = other_value(old, t.types[col], [t.get(t.rows[j], col) for j in t.good])
                if new is None or str(new) == str(old):
                    continue
                trial = list(row)
                t.set(trial, col, new)
                if not t.passes(trial):
                    continue
                row = trial
                said.append(f"{t.name(row)}: {col} changed from "
                            f"{'empty' if _empty(old) else old} to {new}")
                if len(said) == 2:
                    break
            if said:
                t.stamp(row, self.latest)
                t.rows[i] = row
                t.touched.add(i)
                self.changes += said
                return g.silver, i
        self.changes.append("No dimension value changed: no dimension sample row has a "
                            "descriptive value that can safely change.")
        return None

    def _editable(self, f: GTable) -> bool:
        return bool(f.grain) and not f.append_only

    def correct_amount(self) -> Optional[tuple[str, int]]:
        for f in self.facts:
            if not self._editable(f):
                continue
            t = self.tables[f.silver]
            for c in f.columns:
                col = t.bronze.get(c.silver) if c.role == "measure" and c.src == "s" else None
                if (not col or col not in t.index or col in t.ruled or c.silver in f.grain
                        or col in t.key or not t.types[col].is_numeric):
                    continue
                for i in t.good:
                    old = t.get(t.rows[i], col)
                    new = corrected(old, t.types[col])
                    if new is None or _number(new) == _number(old):
                        continue
                    row = list(t.rows[i])
                    t.set(row, col, new)
                    if not t.passes(row):
                        continue
                    t.stamp(row, self.latest)
                    t.rows[i] = row
                    t.touched.add(i)
                    self.changes.append(f"{t.name(row)}: {col} corrected from {old} to {new}")
                    return f.silver, i
        why = ""
        if self.facts and not any(map(self._editable, self.facts)):
            why = " Loaded rows of an event log, or of a table with no grain, are never updated."
        self.changes.append("No amount corrected: no fact sample row has an amount that can be "
                            "updated." + why)
        return None

    def fill_date(self) -> Optional[tuple[str, int]]:
        for f in self.facts:
            if not self._editable(f):
                continue
            t = self.tables[f.silver]
            dates = [t.bronze[c] for alias, c in f.date_src.values()
                     if alias == "s" and c in t.bronze and c not in f.grain]
            fixed = t.ruled | set(t.key) | set(t.stamp_columns())
            for col in dict.fromkeys(dates):
                if col not in t.index or col in fixed or not t.types[col].is_temporal:
                    continue
                for i in t.good:
                    if not _empty(t.get(t.rows[i], col)):
                        continue
                    row = list(t.rows[i])
                    # A day after the dates that come before it, else a day before the later
                    # ones, so the row's milestones stay in order.
                    order = list(dict.fromkeys(dates))
                    at = order.index(col)
                    earlier = [x for x in (_when(t.get(row, c)) for c in order[:at]) if x]
                    later = [x for x in (_when(t.get(row, c)) for c in order[at + 1:]) if x]
                    day = dt.timedelta(days=1)
                    when = max(earlier) + day if earlier else \
                        min(later) - day if later else self.latest + day
                    new = _date_text(when, t.types[col])
                    t.set(row, col, new)
                    if not t.passes(row):
                        continue
                    t.stamp(row, self.latest)
                    t.rows[i] = row
                    t.touched.add(i)
                    self.changes.append(f"{t.name(row)}: empty {col} filled in with {new}")
                    return f.silver, i
        self.changes.append("No empty date filled in: no fact sample row has one.")
        return None

    def add_rows(self, changed: Optional[tuple[str, int]]) -> set[tuple[str, int]]:
        """A new dimension row and a new fact row pointing at it. Returns the rows copied."""
        links = self._links()
        if self.facts:
            links = [x for x in links if x[0] is self.facts[0]] or links
        links.sort(key=lambda x: (changed is None or self._dim(x[1].dim).silver != changed[0],
                                  self._dim(x[1].dim).kind != "dimension"))
        for f, lk in links:
            dim = self._dim(lk.dim)
            dt_, ft = self.tables[dim.silver], self.tables[f.silver]
            if dt_ is ft or not dt_.good or not ft.good or not dt_.key:
                continue
            if not all(a in ft.bronze and ft.bronze[a] in ft.index and b in dt_.bronze
                       for a, b in lk.pairs):
                continue
            own = [k for k in dt_.key if k not in self._foreign(dt_)]
            others = [i for i in dt_.good if changed != (dim.silver, i)]
            src = (others or dt_.good)[-1]
            row = list(dt_.rows[src])
            keys = {k: new_key(dt_.get(row, k), dt_.types[k], self._spoken_for(dt_, k))
                    for k in own}
            if not keys or None in keys.values():
                continue
            for k, v in keys.items():
                dt_.set(row, k, v)
            texts = [col for _, col in self._attributes(dim) if dt_.types[col].base == "varchar"]
            texts.sort(key=lambda c: "name" not in standardize(c))
            if texts:
                trial = list(row)
                old = dt_.get(row, texts[0])
                dt_.set(trial, texts[0], _fit("" if _empty(old) else str(old), " new",
                                              dt_.types[texts[0]].length).strip() or "N")
                if dt_.passes(trial):
                    row = trial
            dt_.stamp(row, self.latest)
            if not dt_.passes(row):
                continue

            fsrc = ft.good[-1]
            fact_row = list(ft.rows[fsrc])
            pointed = set()
            for a, b in lk.pairs:
                ft.set(fact_row, ft.bronze[a], dt_.get(row, dt_.bronze[b]))
                if dt_.bronze[b] in keys:
                    pointed.add(ft.bronze[a])
            grain = [ft.bronze[g] for g in f.grain if g in ft.bronze]
            foreign = self._foreign(ft)
            unique = True
            # The new row must be new by the source key and by the fact grain.
            for wanted in (ft.key, grain):
                if not wanted or pointed & set(wanted):
                    continue
                free = [k for k in wanted if k not in foreign and k in ft.index]
                value = new_key(ft.get(fact_row, free[-1]), ft.types[free[-1]],
                                self._spoken_for(ft, free[-1])) if free else None
                if value is None:
                    unique = False
                    break
                ft.set(fact_row, free[-1], value)
                pointed.add(free[-1])
            ft.stamp(fact_row, self.latest)
            if not unique or not ft.passes(fact_row):
                continue
            dt_.added.append(row)
            ft.added.append(fact_row)
            self.changes.append(f"{dt_.name(row)}: new row")
            to = "/".join(str(dt_.get(row, dt_.bronze[b])) for _, b in lk.pairs)
            self.changes.append(f"{ft.name(fact_row)}: new row pointing at {dt_.s.table} {to}")
            return {(dim.silver, src), (f.silver, fsrc)}
        self.changes.append("No rows added: no fact and dimension pair has sample rows that can "
                            "be copied with a new key.")
        return set()

    def _no_delete(self, t: _Table) -> Optional[str]:
        if not t.full:
            return (f"Nothing removed from {t.s.table}: {t.s.source} is a changes-only source, so "
                    "a missing row means nothing. Set it to a full copy in step 4b to test "
                    "removed rows.")
        if len(t.rows) - len(t.removed) < 2:
            return (f"Nothing removed from {t.s.table}: it has only one sample row, and an empty "
                    "extract is treated as a failed one.")
        return None

    def remove_dimension_row(self, keep: set[tuple[str, int]]) -> None:
        notes = []
        for f, lk in self._links():
            dim = self._dim(lk.dim)
            t = self.tables[dim.silver]
            why = self._no_delete(t)
            if why:
                notes.append(why)
                continue
            used = [i for i in self._used(f, lk)
                    if i not in t.touched and (dim.silver, i) not in keep]
            if used:
                i = used[-1]
                t.removed.add(i)
                self.changes.append(f"{t.name(t.rows[i])}: removed (fact rows still use it, so "
                                    "it stays in gold)")
                return
        self.changes += notes[:1] or ["No dimension row removed: no fact uses one that can be "
                                      "removed."]

    def remove_fact_row(self, keep: set[tuple[str, int]]) -> None:
        notes = []
        for f in self.facts:
            t = self.tables[f.silver]
            why = self._no_delete(t)
            if why:
                notes.append(why)
                continue
            free = [i for i in t.good if i not in t.touched and (f.silver, i) not in keep]
            if free:
                i = free[-1]
                t.removed.add(i)
                what = "its amounts go to zero in gold" if f.zero_missing else "gold keeps it"
                self.changes.append(f"{t.name(t.rows[i])}: removed ({what})")
                return
        self.changes += notes[:1] or ["No fact row removed: no spare fact sample row."]


def make(p: Project, d: Design, samples) -> SecondLoad:
    """A second load built from the first one, with a line for each change."""
    d = dataclasses.replace(d, target="duckdb")
    con = duckdb.connect(":memory:")
    try:
        for stmt in schema_ddl("duckdb"):
            con.execute(stmt.rstrip(";"))
        m = _Maker(p, d, samples, con)
        if not m.tables:
            return SecondLoad(samples2={}, changes=["Load sample rows first."])
        changed = m.change_dimension()
        amount = m.correct_amount()
        date = m.fill_date()
        copied = m.add_rows(changed)
        keep = copied | {x for x in (changed, amount, date) if x}
        m.remove_dimension_row(keep)
        m.remove_fact_row(keep)
        out = {t.s.key: t.result() for t in m.tables.values() if t.changed()}
        return SecondLoad(samples2=out, changes=m.changes)
    finally:
        con.close()


# ---------------------------------------------------------------- what it did to gold
class SecondTable(BaseModel):
    table: str
    added: int = 0
    updated: int = 0
    new_versions: int = 0
    deleted: Optional[int] = None       # None: the table has no is_deleted column
    unchanged: int = 0


class SecondExample(BaseModel):
    table: str
    key: str
    column: str
    before: Optional[str] = None
    after: Optional[str] = None


def _gold_names(d: Design) -> list[tuple[str, GTable, bool]]:
    out = []
    for g in d.gold:
        out.append((g.name, g, False))
        if g.history:
            out.append((g.history, g, True))
    return out


def _rows(con, table: str) -> tuple[list[str], list[dict]]:
    res = con.execute(f"SELECT * FROM {table} ORDER BY ALL")
    cols = [c[0] for c in res.description]
    return cols, [dict(zip(cols, r)) for r in res.fetchall()]


def keep(con, d: Design) -> None:
    """Copy gold as it is now, before the second load."""
    for name, _, _ in _gold_names(d):
        try:
            con.execute(f"CREATE OR REPLACE TEMP TABLE {q('before_' + name)} AS "
                        f"SELECT * FROM {qt('gold', name)}")
        except duckdb.Error:
            pass                        # the table was not created: its step already failed


def _text(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def compare(con, d: Design) -> tuple[list[SecondTable], list[SecondExample]]:
    """Per gold table: rows added, updated, new versions, marked deleted and unchanged.
    Plus before and after values for up to three changed members or facts."""
    tables: list[SecondTable] = []
    found: list[list[list[SecondExample]]] = []         # table -> member -> columns
    for name, g, history in _gold_names(d):
        try:
            cols, before = _rows(con, q("before_" + name))
            _, after = _rows(con, qt("gold", name))
        except duckdb.Error:
            continue
        nk = [c for c in g.natural_key if c in cols]
        versioned = history or (g.is_dim and g.scd_type in (2, 6))
        if history:
            ident = nk + ["effective_from"]
        elif g.sk in cols:
            ident = [g.sk]
        else:
            ident = [c for c in g.grain if c in cols] or [c for c in cols if c != "audit_key"]
        label = nk or ident

        def whole(r):
            return tuple(_text(r[c]) for c in cols if c != "audit_key")

        def of(r, keys):
            return tuple(_text(r[c]) for c in keys)

        same = Counter(map(whole, before)) & Counter(map(whole, after))
        rep = SecondTable(table=name, unchanged=sum(same.values()),
                          deleted=0 if "is_deleted" in cols else None)
        left = []
        for rows in (before, after):
            budget, rest = Counter(same), []
            for r in rows:
                w = whole(r)
                if budget[w]:
                    budget[w] -= 1
                else:
                    rest.append(r)
            left.append(rest)
        old: dict[tuple, list[dict]] = {}
        for r in left[0]:
            old.setdefault(of(r, ident), []).append(r)
        members = {of(r, nk) for r in before}
        current = {of(r, nk): r for r in before if r.get("is_current")} if versioned else {}
        pairs = []                                  # (before, after) worth showing
        for r in left[1]:
            match = old.get(of(r, ident))
            if match:
                b = match.pop(0)
                if rep.deleted is not None and r["is_deleted"] and not b["is_deleted"]:
                    rep.deleted += 1
                else:
                    rep.updated += 1
                pairs.append((b, r))
            elif versioned and of(r, nk) in members:
                rep.new_versions += 1
                if of(r, nk) in current:
                    pairs.append((current[of(r, nk)], r))
            else:
                rep.added += 1
        tables.append(rep)
        if history:
            continue
        hidden = {"sk", "key", "durable", "scd_from", "scd_to", "scd_current", "audit"}
        names = {c.name for c in g.columns}
        hidden_cols = {c.name for c in g.columns if c.role in hidden} | {
            "audit_key", "effective_from", "effective_to", "is_current"} | {
            key for col, key in g.date_keys if col in names}
        seen: dict[str, list[SecondExample]] = {}
        for b, a in sorted(pairs, key=lambda x: not x[1].get("is_current", True)):
            key = " / ".join(str(a[c]) for c in label)
            diff = [SecondExample(table=name, key=key, column=c, before=_text(b[c]),
                                  after=_text(a[c]))
                    for c in cols if c not in hidden_cols and _text(b[c]) != _text(a[c])]
            if diff and key not in seen:
                seen[key] = diff[:3]
        if seen:
            found.append(list(seen.values()))
    # One member from each table first, so dimensions and facts both show.
    picked = [m for round_ in itertools.zip_longest(*found) for m in round_ if m][:3]
    return tables, [x for member in picked for x in member]
