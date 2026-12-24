"""A Power BI project (PBIP) with a TMDL semantic model of the gold layer.

build_model() turns the design into tables, relationships, measures and roles; render() writes
the files. Layout and property names follow Microsoft's PBIP / TMDL documentation and samples.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Optional

from .design import CType, Design, GCol, GTable, Link, PLANNED, SCol
from .naming import DEFAULT_ABBREVIATIONS, singular, split_words
from .powerbi_dax import FORMATS, Looked, Skip, combined, dax_string, literal, simple
from .project import Metric, Project
from .sqlgen import AUDIT_COLUMNS_DDL, DATE_COLUMNS
from .suggest import measure_additivity

COMPATIBILITY = 1600
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://dw-wizard/powerbi")
NUMERIC = ("int64", "decimal", "double")


@dataclass
class Col:
    name: str
    source: str                     # column in the warehouse, exact
    data_type: str
    key: str                        # stable id inside the table
    hidden: bool = False
    fmt: Optional[str] = None
    summarize: str = "none"
    sort_by: Optional[str] = None
    is_key: bool = False            # the date column of the date table
    description: str = ""


@dataclass
class Measure:
    name: str
    dax: str
    key: str
    fmt: str
    folder: str
    description: str = ""


@dataclass
class Table:
    name: str
    schema: str
    item: str                       # table in the warehouse
    kind: str                       # dimension fact bridge date audit access
    key: str                        # stable id
    columns: list[Col] = field(default_factory=list)
    measures: list[Measure] = field(default_factory=list)
    hierarchy: list[tuple[str, str]] = field(default_factory=list)   # (level, column)
    hidden: bool = False
    description: str = ""

    def col(self, source: str) -> Optional[Col]:
        low = source.lower()
        return next((c for c in self.columns if c.source.lower() == low), None)


@dataclass
class Rel:
    from_table: str                 # many side
    from_column: str
    to_table: str                   # one side
    to_column: str
    active: bool = True
    both: bool = False              # filters both ways (bridges)
    security_both: bool = False


@dataclass
class Role:
    name: str
    key: str
    filters: list[tuple[str, str]]          # (table name, DAX)
    members: list[str]


@dataclass
class Model:
    name: str
    tables: list[Table]
    relationships: list[Rel]
    roles: list[Role]
    notes: list[str]                        # what was left out or needs a look

    def table(self, name: str) -> Table:
        return next(t for t in self.tables if t.name == name)


# ---------------------------------------------------------------- names
UPPER_WORDS = {"id", "url", "vin", "sku", "gps", "ip", "vat", "usd", "etd", "eta", "po", "kpi", "pos"}


def _words(name: str, abbreviations: dict[str, str]) -> list[str]:
    words = split_words(name)
    if len(words) > 1 and words[0] == "c" and words[1][:1].isdigit():
        words = words[1:]                           # c_2020_... : the prefix for a digit name
    out = []
    for i, w in enumerate(words):
        if w == "no" and i != len(words) - 1:       # "no_show" is not "number show"
            out.append(w)
        else:
            out += split_words(abbreviations.get(w, w)) or [w]
    return out


def friendly(name: str, abbreviations: dict[str, str] | None = None) -> str:
    """customer_nm / CUSTOMER_NM / customer_name -> Customer name."""
    abbr = {**DEFAULT_ABBREVIATIONS, "sk": "key", "nm": "name", "tm": "time", "flg": "flag",
            **{k.lower(): v for k, v in (abbreviations or {}).items()}}
    words = [w.upper() if w in UPPER_WORDS else w for w in _words(name, abbr)]
    text = " ".join(words) or "Unnamed"
    return (text[0].upper() + text[1:])[:80].strip()


def lower_first(text: str) -> str:
    """For use inside a sentence; POS and ID stay as they are."""
    return text if text[1:2].isupper() else text[:1].lower() + text[1:]


def clean(name: str) -> str:
    """A typed name (metric, role): one line, no control characters."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in name).split())[:100]


class Names:
    """Hands out names that are unique without regard to case, as Power BI requires."""

    def __init__(self, taken: tuple[str, ...] = ()):
        self.used = {t.casefold() for t in taken}

    def take(self, wanted: str) -> str:
        name, n = wanted or "Unnamed", 1
        while name.casefold() in self.used:
            n += 1
            name = f"{wanted} {n}"
        self.used.add(name.casefold())
        return name


def _plural(word: str) -> str:
    if singular(word) != word or word in ("daily", "weekly", "monthly", "yearly", "hourly"):
        return word                                 # already plural, or "inventory daily"
    if word == "person":
        return "people"
    if re.search(r"[^aeiou]y$", word):
        return word[:-1] + "ies"
    if re.search(r"(s|x|z|ch|sh)$", word):
        return word + "es"
    return word + "s"


def table_name(gold: str, abbreviations: dict[str, str] | None = None) -> str:
    """dim_customer -> Customer, fact_load -> Loads, bridge_x -> X bridge."""
    prefix, _, rest = gold.partition("_")
    prefix = prefix.lower()
    words = friendly(rest or gold, abbreviations).split(" ")
    if prefix == "dim":
        if len(words[-1]) > 3 and words[-1].lower() != "flags":
            words[-1] = singular(words[-1])
    elif prefix == "fact" and words[-1].lower() != "flags":
        low = _plural(words[-1].lower())
        words[-1] = low.capitalize() if len(words) == 1 else low
    elif prefix == "bridge":
        words.append("bridge")
    return " ".join(words)


def q(name: str) -> str:
    """A TMDL object name."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return name
    return "'" + name.replace("'", "''") + "'"


def dax_table(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def dax_column(table: str, column: str) -> str:
    return f"{dax_table(table)}[{column.replace(']', ']]')}]"


def dax_measure(name: str) -> str:
    return f"[{name.replace(']', ']]')}]"


# ---------------------------------------------------------------- what stays out
def _private_columns(d: Design, p: Project) -> set[tuple[str, str]]:
    """(silver view, column) that must not be copied into the model: removed, encrypted, or
    limited to some roles (an imported copy would show the value to every reader)."""
    flagged = {(c.table.lower(), c.column.lower()) for c in p.security.columns
               if c.action == "remove" or (c.action == "keep" and (c.encrypt or c.roles))}
    if not flagged:
        return set()
    hidden: set[tuple[str, str]] = set()
    for s in d.silver:
        for c in s.columns:
            if c.bronze and (s.key, c.bronze.lower()) in flagged:
                hidden.add((s.name, c.name))
    while True:                                     # copies, labels and rule results of them
        before = len(hidden)
        for s in d.silver:
            folds = {a: view for a, view, _, _ in s.folds}
            source = {c.name for c in s.columns if (s.name, c.name) in hidden}
            bronze = {c.bronze.lower() for c in s.columns if c.bronze and c.name in source}
            bronze |= {col for table, col in flagged if table == s.key}
            for c in s.columns:
                from_fold = c.fold and (folds.get(c.fold[0]), c.fold[1]) in hidden
                if from_fold or (c.expr_of and c.expr_of.lower() in bronze):
                    hidden.add((s.name, c.name))
            for r in p.rules:
                if r.table != s.key or not r.enabled or not r.output:
                    continue
                used = [r.column, *r.columns, r.left.column if r.left else None,
                        r.right.column if r.right else None]
                if any(u and u.lower() in bronze for u in used):
                    for c in s.columns:
                        if c.rule_id == r.id:
                            hidden.add((s.name, c.name))
        for s in d.shared:
            hidden |= {(s.name, n) for m in s.members for n, col in m.picks.items()
                       if (m.view, col) in hidden}
        if len(hidden) == before:
            return hidden


def _origin(g: GTable, c: GCol) -> list[tuple[str, str]]:
    """The silver (view, column) pairs a gold column is read from."""
    views = {j.alias: j.silver for j in g.joins}
    if c.name in g.allocated:
        return [(views.get("h", g.silver), g.allocated[c.name])]
    if c.src == "l":
        return [(j.silver, line) for j in g.joins if j.alias == "l"
                for line, out in j.sums if out == c.silver]
    return [(views.get(c.src, g.silver), c.silver)] if c.silver else []


# ---------------------------------------------------------------- columns
def _data_type(ct: CType, target: str) -> Optional[str]:
    if ct.base in ("int", "bigint", "smallint"):
        return "int64"
    if ct.base == "decimal":
        return "decimal" if (ct.scale or 0) <= 4 else "double"      # fixed decimal keeps 4
    if ct.base == "float":
        return "double"
    if ct.base == "time":
        return "string" if target == "spark" else "dateTime"
    return {"boolean": "boolean", "date": "dateTime", "datetime": "dateTime",
            "varchar": "string"}.get(ct.base)                        # binary: not loaded


def _format(ct: CType, data_type: str, role: str) -> Optional[str]:
    if data_type == "int64":
        return "#,0" if role == "measure" else "0"
    if data_type in ("decimal", "double"):
        return "#,0.00"
    if data_type == "dateTime":
        return {"date": "yyyy-mm-dd", "time": "hh:nn:ss"}.get(ct.base, "yyyy-mm-dd hh:nn:ss")
    return None


HIDDEN_ROLES = ("sk", "key", "durable", "outrigger", "date_key", "scd_from", "scd_to",
                "scd_current", "deleted", "audit")


class Builder:
    def __init__(self, d: Design, p: Project):
        self.d, self.p = d, p
        self.abbr = dict(p.naming.abbreviations) if p.naming else {}
        self.private = _private_columns(d, p)
        self.silver = {s.name: s for s in d.views}
        self.sources = {s.name: f"{s.source}.{s.schema_name}.{s.table}" for s in d.silver} | \
            {s.name: s.source for s in d.shared}
        self.names = Names()
        self.tables: list[Table] = []
        self.rels: list[Rel] = []
        self.notes: list[str] = []
        self.left_out: list[str] = []
        self.by_gold: dict[str, Table] = {}
        self.copies: dict[tuple[str, str], Table] = {}
        self.additivity: dict[tuple[str, str], str] = {}     # (table, warehouse column)
        self.main_date: set[str] = set()                     # tables with an active date
        self.date: Optional[Table] = None

    def friendly(self, name: str) -> str:
        return friendly(name, self.abbr)

    # ---- tables
    def _source_column(self, g: GTable, c: GCol) -> Optional[tuple[str, SCol]]:
        for view, column in _origin(g, c):
            s = self.silver.get(view)
            got = s.col(column) if s else None
            if got:
                return view, got
        return None

    def _describe(self, g: GTable, c: GCol) -> tuple[str, bool]:
        """(description from the data dictionary, is it an audit column)."""
        got = self._source_column(g, c)
        if c.role == "sk":
            return "Surrogate key made by the warehouse.", False
        if c.role == "key":
            return "Key to the related dimension.", False
        if c.role == "date_key":
            return "Date key (yyyymmdd) to the Date table.", False
        if not got:
            return "", False
        view, s = got
        if not (s.bronze or s.expr_of):
            return f"Worked out in {view}.", s.is_audit
        text = f"From {self.sources[view]}, column {s.bronze or s.expr_of}."
        return text if s.name != c.silver or s.bronze or s.expr_of else "", s.is_audit

    def gold_table(self, g: GTable) -> None:
        kind = "dimension" if g.is_dim else g.kind
        t = Table(self.table_names[g.name], "gold", g.name, kind, g.name,
                  description=self._table_text(g))
        names = Names(tuple(m for m in self.reserved))
        for c in g.columns:
            if any(o in self.private for o in _origin(g, c)):
                self.left_out.append(f"{g.name}.{c.name}")
                continue
            data_type = _data_type(c.ctype, self.d.target)
            if data_type is None:
                self.notes.append(f"{g.name}.{c.name} is binary and is not in the model.")
                continue
            text, audit = self._describe(g, c)
            col = Col(names.take(self.friendly(c.name)), c.name, data_type, c.name,
                      hidden=c.role in HIDDEN_ROLES or audit,
                      fmt=_format(c.ctype, data_type, c.role), description=text)
            t.columns.append(col)
            if c.role == "measure" and data_type in NUMERIC:
                self.additivity[(g.name, c.name)] = self._additivity(g, c)
                if self.additivity[(g.name, c.name)] == "additive":
                    col.summarize = "sum"
        self.tables.append(t)
        self.by_gold[g.name] = t

    def _additivity(self, g: GTable, c: GCol) -> str:
        if c.name.lower().startswith(("days_", "weighting_factor")):
            return "non_additive"
        got = self._source_column(g, c)
        source = self.silver.get(g.silver)
        how = measure_additivity(source.table if source else g.silver,
                                 got[1].name if got and c.src != "l" else c.name)
        if how == "additive" and g.grain_expr:      # a copy per load: never add up over time
            return "semi_additive"
        return how

    def _table_text(self, g: GTable) -> str:
        source = self.sources.get(g.silver, g.silver)
        if g.is_dim:
            return f"Dimension from {source}." + (
                " Keeps history: one row per version." if g.scd_type in (2, 6) else "")
        grain = ", ".join(g.grain) if g.grain else "one row per source row"
        return f"{'Bridge' if g.kind == 'bridge' else 'Fact'} from {source}. Grain: {grain}."

    def date_table(self) -> None:
        # its own key: a source table named "date" also gives a dim_date (step 3 warns)
        t = Table(self.table_names["calendar"], "gold", "dim_date", "date", "calendar",
                  description="Calendar, one row per day. Marked as the date table.")
        spec = {"date_key": ("Date key", True, "0"), "full_date": ("Date", False, "yyyy-mm-dd"),
                "year": ("Year", False, "0"), "quarter": ("Quarter", False, r"\Q0"),
                "month": ("Month number", False, "0"), "month_name": ("Month", False, None),
                "day_of_month": ("Day", False, "0"), "day_of_week": ("Weekday number", False, "0"),
                "day_name": ("Weekday", False, None), "is_weekend": ("Is weekend", False, None)}
        for source, ct, _ in DATE_COLUMNS:
            name, hidden, fmt = spec[source]
            t.columns.append(Col(name, source, _data_type(ct, self.d.target), source,
                                 hidden=hidden, fmt=fmt, is_key=source == "full_date"))
        t.col("month_name").sort_by = "Month number"
        t.col("day_name").sort_by = "Weekday number"
        t.hierarchy = [("Year", "Year"), ("Quarter", "Quarter"), ("Month", "Month"),
                       ("Date", "Date")]
        self.tables.append(t)
        self.date = t

    def audit_table(self) -> None:
        t = Table(self.table_names["dim_audit"], "gold", "dim_audit", "audit", "dim_audit",
                  description="One row per warehouse load.")
        for source, ct, _ in AUDIT_COLUMNS_DDL:
            data_type = _data_type(ct, self.d.target)
            t.columns.append(Col(self.friendly(source), source, data_type, source,
                                 hidden=source == "audit_key",
                                 fmt=_format(ct, data_type, "")))
        self.tables.append(t)
        self.by_gold["dim_audit"] = t

    def copy_of(self, dim: str, label: str) -> Table:
        """The same dimension again for a second role (Destination location)."""
        got = self.copies.get((dim, label))
        if got:
            return got
        base = self.by_gold[dim]
        t = Table(self.names.take(label), base.schema, base.item, base.kind, f"{dim}@{label}",
                  [Col(**vars(c)) for c in base.columns],
                  description=f"{base.name} again, for the {lower_first(label)} role.")
        self.copies[(dim, label)] = t
        self.tables.append(t)
        return t

    # ---- relationships
    def paths_ambiguous(self) -> bool:
        return bool(ambiguous_pairs(self.rels))

    def relate(self, child: Table, column: Col, parent: Table, parent_column: Col,
               wanted: bool = True) -> Rel:
        r = Rel(child.name, column.name, parent.name, parent_column.name, active=wanted)
        self.rels.append(r)
        if r.active and self.paths_ambiguous():
            r.active = False
        return r

    def relationships(self) -> None:
        gold = {g.name: g for g in self.d.gold}
        role_links: dict[tuple[str, str], Rel] = {}          # (table, key column) -> rel
        for g in self.d.gold:
            if g.is_dim:
                continue
            by_dim: dict[str, list[Link]] = {}
            for lk in g.links:
                by_dim.setdefault(lk.dim, []).append(lk)
            for dim, links in by_dim.items():
                if dim not in self.by_gold:
                    continue
                first = next((x for x in links if not x.role), links[0])
                for lk in [first] + [x for x in links if x is not first]:
                    fact = self.by_gold[g.name]
                    column = fact.col(lk.key_col)
                    parent = self.by_gold[dim]
                    if lk is not first:
                        label = self.friendly(re.sub(r"_(sk|key)$", "", lk.key_col,
                                                     flags=re.IGNORECASE))
                        parent = self.copy_of(dim, label)
                    key = parent.col(lk.dim_sk)
                    if column and key:
                        role_links[(g.name, lk.key_col)] = self.relate(fact, column, parent, key)
        if self.d.audit_dim:
            audit = self.by_gold["dim_audit"]
            for g in self.d.gold:
                if not g.is_dim:
                    column = next((c for c in g.columns if c.role == "audit"), None)
                    if column:
                        t = self.by_gold[g.name]
                        self.relate(t, t.col(column.name), audit, audit.col("audit_key"))
        for g in self.d.gold:
            if g.kind == "fact":
                self.date_links(g)
        for g in self.d.gold:                            # Type 5: the current profile
            if g.outrigger and g.mini in self.by_gold:
                base = self.by_gold[g.name]
                mini = gold[g.mini]
                column = base.col(g.outrigger)
                if column:
                    label = self.friendly("current_" + mini.name[4:])
                    parent = self.copy_of(mini.name, label)
                    self.relate(base, column, parent, parent.col(mini.sk))
        for g in self.d.gold:
            if g.kind == "bridge":
                self.bridge_direction(g, role_links)
        for g in self.d.gold:
            if g.kind == "bridge":
                self.date_links(g)

    def date_links(self, g: GTable) -> None:
        """One active relationship to Date: the fact's main date. The others are inactive and
        get their own USERELATIONSHIP measures."""
        t = self.by_gold[g.name]
        if not self.date or not g.date_keys:
            return
        kept = [(col, key) for col, key in g.date_keys if t.col(key) and t.col(col)]
        if not kept:
            return

        def rank(item: tuple[str, str]) -> tuple:
            col, key = item
            alias, silver = g.date_src.get(key, ("s", col))
            return (alias != "=", col not in g.grain,
                    (alias, silver) != (g.asof_src, g.asof),
                    bool(PLANNED.search(col.lower())), alias != "s")
        main = min(kept, key=rank)
        for col, key in [main] + [x for x in kept if x is not main]:
            r = self.relate(t, t.col(key), self.date, self.date.col("date_key"),
                            wanted=(col, key) == main)
            if r.active:
                self.main_date.add(t.name)

    def bridge_direction(self, g: GTable, role_links: dict) -> None:
        """Facts link to one side of a bridge. That side's relationship filters both ways, so
        picking a member on the other side reaches the facts."""
        dead = (f"{self.by_gold[g.name].name} does not carry filters to any fact: no fact links "
                "to the dimension it is grouped by.")
        if not g.bridge_group:
            return
        link = next((x for x in g.links if x.silver_col == g.bridge_group[0]), None)
        rel = role_links.get((g.name, link.key_col)) if link else None
        if rel is None or not rel.active:
            self.notes.append(dead)
            return
        used = any(r.to_table == rel.to_table and r.from_table != rel.from_table and r.active
                   for r in self.rels)
        if not used:
            self.notes.append(dead)
            return
        rel.both = True
        if self.paths_ambiguous():
            rel.both = False
            self.notes.append(f"{rel.from_table} filters in one direction only: filtering both "
                              "ways would give two paths to the same table.")

    # ---- measures
    def measures(self) -> None:
        metrics = [m for m in self.p.metrics if m.enabled]
        used = Names(tuple(t.name for t in self.tables) + self.reserved)
        base: list[tuple[GTable, Measure]] = []             # plain measures, for other dates
        if metrics:
            self.own_measures(metrics, base)
        else:
            self.default_measures(used, base)
        self.other_dates(used, base)

    def over_time(self, g: GTable):
        t = self.by_gold[g.name]
        if not self.date or t.name not in self.main_date:
            return None
        day = dax_column(self.date.name, "Date")
        return lambda expr: (f"CALCULATE({expr}, LASTNONBLANK({day}, "
                             f"CALCULATE(COUNTROWS({dax_table(t.name)}))))")

    def default_measures(self, used: Names, base: list) -> None:
        for g in self.d.gold:
            if g.kind != "fact":
                continue
            t = self.by_gold[g.name]
            covered = []
            for c in g.columns:
                how = self.additivity.get((g.name, c.name))
                col = t.col(c.name)
                if col is None or how not in ("additive", "semi_additive"):
                    continue
                ref = dax_column(t.name, col.name)
                low = lower_first(col.name)
                wrap = self.over_time(g) if how == "semi_additive" else None
                if how == "semi_additive" and self.date and g.date_keys and not wrap:
                    continue
                if wrap:
                    name, dax = f"Latest {low}", wrap(f"SUM({ref})")
                    text = (f"{col.name} of {t.name} on the last date in the selection. It does "
                            "not add up over time.")
                else:
                    name = f"{col.name} (sum)" if low.lower().startswith("total") \
                        else f"Total {low}"
                    dax, text = f"SUM({ref})", f"Sum of {col.name} in {t.name}."
                m = Measure(used.take(name), dax, f"sum:{c.name}",
                            "#,0" if col.data_type == "int64" else "#,0.00", t.name, text)
                t.measures.append(m)
                base.append((g, m))
                covered.append(col)
            rows = Measure(used.take(f"Number of {lower_first(t.name)}"),
                           f"COUNTROWS({dax_table(t.name)})", "rows", "#,0", t.name,
                           f"Rows in {t.name}.")
            if g.grain_expr and self.over_time(g):
                rows.dax = self.over_time(g)(rows.dax)
                rows.description = f"Rows in {t.name} on the last date in the selection."
            t.measures.append(rows)
            base.append((g, rows))
            for col in covered:                             # the measure replaces the column
                col.hidden = True

    def lookup_for(self, g: GTable):
        def lookup(ref: str) -> tuple[str, str]:
            table, _, column = ref.rpartition(".")
            table = table.lower().removeprefix("gold.")
            t = self.by_gold[g.name]
            keyed = next((r for r in self.rels if r.from_table == t.name and any(
                c.name == r.from_column and c.source.lower() == table for c in t.columns)), None)
            if table and keyed:         # one link of several: the fact's own key names it
                fact, t = t, next(x for x in self.tables if x.name == keyed.to_table)
                if not keyed.active:
                    col = t.col(column)
                    if col is None:
                        raise Skip(f"there is no column {ref} in the model")
                    keys = dax_column(fact.name, keyed.from_column)
                    out = Looked(f"LOOKUPVALUE({dax_column(t.name, col.name)}, "
                                 f"{dax_column(t.name, keyed.to_column)}, {keys})")
                    out.keys = keys
                    return out, col.data_type
            elif table and table != g.name.lower():
                if table == "dim_date" and self.date and t.name in self.main_date:
                    t = self.date
                else:
                    name = next((x.dim for x in g.links if x.dim.lower() == table), None)
                    t = self.by_gold.get(name) if name else None
                    if t is None or not any(
                            r.active and r.from_table == self.by_gold[g.name].name
                            and r.to_table == t.name for r in self.rels):
                        raise Skip(f"{g.name} has no link to {table}")
            col = t.col(column)
            if col is None:
                raise Skip(f"there is no column {ref} in the model")
            return dax_column(t.name, col.name), col.data_type
        return lookup

    def own_measures(self, metrics: list[Metric], base: list) -> None:
        gold = {g.name.lower(): g for g in self.d.gold if not g.is_dim}
        done: dict[str, tuple[GTable, Measure]] = {}
        by_id = {m.id: m for m in metrics}

        def make(m: Metric, seen: tuple[str, ...] = ()) -> tuple[GTable, Measure]:
            if m.id in done:
                return done[m.id]
            if m.id in seen:
                raise Skip("it is built from itself")
            if m.kind in ("ratio", "difference"):
                parts = []
                for ref in (m.top, m.bottom):
                    if ref not in by_id:
                        raise Skip("one of its two metrics is missing or switched off")
                    parts.append(make(by_id[ref], seen + (m.id,)))
                g = gold.get(m.table.lower()) or parts[0][0]
                dax = combined(m, dax_measure(parts[0][1].name), dax_measure(parts[1][1].name),
                               self.lookup_for(g))
            else:
                g = gold.get(m.table.lower().removeprefix("gold."))
                if g is None:
                    raise Skip(f"there is no fact called {m.table or '(none)'}")
                lookup = self.lookup_for(g)
                how = None
                if m.column:
                    column = m.column.rpartition(".")[2].lower()
                    how = next((v for (t, c), v in self.additivity.items()
                                if t == g.name and c.lower() == column), None)
                wrap = self.over_time(g) if how == "semi_additive" else None
                if m.kind == "sum" and how == "non_additive":
                    self.notes.append(f"{m.name} adds up {m.column}, which looks like a price "
                                      "or rate. Check that the total means something.")
                if m.kind == "sum" and wrap:
                    self.notes.append(f"{m.name} is taken on the last date in the selection, "
                                      f"because {m.column} does not add up over time.")
                dax = simple(m, dax_table(self.by_gold[g.name].name), lookup, wrap)
            t = self.by_gold[g.name]
            text = m.description or f"{m.kind.replace('_', ' ').capitalize()} metric."
            measure = Measure(self.metric_names[m.id], dax, f"metric:{m.id}",
                              FORMATS[m.format], t.name, text)
            t.measures.append(measure)
            done[m.id] = (g, measure)
            if m.kind not in ("ratio", "difference"):
                base.append((g, measure))
            return g, measure

        for m in metrics:
            try:
                make(m)
            except Skip as why:
                self.notes.append(f"Metric '{clean(m.name)}' is not in the model: {why}.")

    def other_dates(self, used: Names, base: list) -> None:
        for g, m in base:
            t = self.by_gold[g.name]
            for r in self.rels:
                if r.from_table != t.name or r.active or not self.date \
                        or r.to_table != self.date.name:
                    continue
                label = re.sub(r" key( \d+)?$", "", r.from_column)
                t.measures.append(Measure(
                    used.take(f"{m.name} by {lower_first(label)}"),
                    f"CALCULATE({dax_measure(m.name)}, USERELATIONSHIP("
                    f"{dax_column(t.name, r.from_column)}, "
                    f"{dax_column(r.to_table, r.to_column)}))",
                    f"{m.key}:{r.from_column}", m.fmt, f"{t.name}\\By {lower_first(label)}",
                    f"{m.name}, with dates counted by {lower_first(label)}."))

    # ---- roles
    def roles(self) -> list[Role]:
        sec = self.p.security
        if not sec.limit_rows or not sec.roles:
            return []
        out: list[Role] = []
        names = Names()
        access = None
        if any(row.by_user for r in sec.roles for row in r.rows):
            access = Table(self.table_names["user_access"], "ops", "user_access", "access",
                           "ops.user_access", hidden=True,
                           description="Which person sees which members. Read by the roles.")
            for source in ("user_name", "role_id", "dimension", "value"):
                access.columns.append(Col(self.friendly(source), source, "string", source,
                                          hidden=True))
            self.tables.append(access)
        for role in sec.roles:
            by_table: dict[str, list[str]] = {}
            closed = False
            for row in role.rows:
                dim = row.dimension.lower()
                targets = [t for t in self.tables
                           if t.item.lower() == dim and t.schema == "gold"]
                if not targets:
                    self.notes.append(f"Role {role.name}: {row.dimension} is not in the model, "
                                      "so the role sees no rows.")
                    closed = True
                for t in targets:
                    col = t.col(row.column)
                    if col is None:
                        self.notes.append(f"Role {role.name}: {row.dimension}.{row.column} is "
                                          f"not in the model, so {t.name} shows no rows.")
                        by_table.setdefault(t.name, []).append("FALSE()")
                        continue
                    ref = dax_column(t.name, col.name)
                    by_table.setdefault(t.name, []).append(
                        self.row_filter(role, row, ref, col.data_type, access))
                    for r in self.rels:       # reach the facts behind a bridge
                        if r.both and any(o.from_table == r.from_table and o.to_table == t.name
                                          for o in self.rels):
                            r.security_both = True
            if closed:
                by_table = {t.name: ["FALSE()"] for t in self.tables if t.kind != "access"}
            filters = [(table, parts[0] if len(parts) == 1 else
                        " && ".join(f"({x})" for x in parts)) for table, parts in by_table.items()]
            if access:          # nobody reads other people's rows of the mapping table
                own = dax_column(access.name, access.col("user_name").name)
                filters.append((access.name, f"{own} = USERPRINCIPALNAME()"
                                if any(r.by_user for r in role.rows) else "FALSE()"))
            out.append(Role(names.take(clean(role.name) or clean(role.id) or "Role"), role.id,
                            filters, role.members))
        return out

    def row_filter(self, role, row, ref: str, data_type: str, access: Optional[Table]) -> str:
        if row.by_user:
            def a(source: str) -> str:
                return dax_column(access.name, access.col(source).name)
            value = a("value")
            if data_type in NUMERIC:
                value = f"VALUE({value})"
            elif data_type == "dateTime":
                value = f"DATEVALUE({value})"
            elif data_type == "boolean":
                value = f'{value} IN {{"1", "true", "True"}}'
            return (f"{ref} IN SELECTCOLUMNS(FILTER({dax_table(access.name)}, "
                    f"{a('user_name')} = USERPRINCIPALNAME() && "
                    f"{a('role_id')} = {dax_string(role.id)} && "
                    f"{a('dimension')} = {dax_string(row.dimension)}), \"v\", {value})")
        values = []
        for v in row.values:
            try:
                values.append(literal(v, data_type))
            except Skip as why:
                self.notes.append(f"Role {role.name}: {why}; that value is ignored.")
        if not values:
            self.notes.append(f"Role {role.name}: no values for {row.dimension}.{row.column}, "
                              "so it sees no rows there.")
            return "FALSE()"
        return f"{ref} IN {{{', '.join(values)}}}"

    # ---- all of it
    def build(self) -> Model:
        # Table names first: measures, role copies and helpers give way to them.
        dims = [g for g in self.d.gold if g.is_dim]
        others = [g for g in self.d.gold if not g.is_dim]
        self.table_names = {g.name: self.names.take(table_name(g.name, self.abbr)) for g in dims}
        self.table_names["calendar"] = self.names.take("Date") if self.d.date_dim else "Date"
        for g in others:
            self.table_names[g.name] = self.names.take(table_name(g.name, self.abbr))
        for key, wanted in (("dim_audit", "Load audit"), ("user_access", "User access")):
            self.table_names[key] = self.names.take(wanted)
        metric_names = Names(tuple(self.table_names.values()))
        self.metric_names = {m.id: metric_names.take(clean(m.name) or "Metric")
                             for m in self.p.metrics if m.enabled}
        self.reserved = tuple(self.metric_names.values())
        self.names.used |= {n.casefold() for n in self.reserved}
        for g in self.d.gold:
            if g.is_dim:
                self.gold_table(g)
        if self.d.date_dim:
            self.date_table()
        for g in self.d.gold:
            if not g.is_dim:
                self.gold_table(g)
        if self.d.audit_dim:
            self.audit_table()
        self.relationships()
        self.measures()
        roles = self.roles()
        if self.left_out:
            self.notes.append("Left out because of your privacy choices (step 4c): "
                              + ", ".join(self.left_out) + ".")
        return Model(_project_name(self.p), self.tables, self.rels, roles, self.notes)


def build_model(d: Design, p: Project) -> Model:
    return Builder(d, p).build()


def _paths(rels: list[Rel]) -> dict[str, list[str]]:
    """Filter direction: from the one side to the many side, and back where both."""
    graph: dict[str, list[str]] = {}
    for r in rels:
        if r.active:
            graph.setdefault(r.to_table, []).append(r.from_table)
            if r.both:
                graph.setdefault(r.from_table, []).append(r.to_table)
    return graph


def ambiguous_pairs(rels: list[Rel]) -> list[tuple[str, str]]:
    """Pairs of tables joined by more than one active filter path."""
    graph = _paths(rels)
    bad = []
    for start in graph:
        reached: set[str] = set()

        def walk(node: str, seen: set[str]) -> None:
            for nxt in graph.get(node, []):
                if nxt in seen:
                    continue
                if nxt in reached:
                    bad.append((start, nxt))
                    continue
                reached.add(nxt)
                walk(nxt, seen | {nxt})
        walk(start, {start})
    return bad


def reaches(rels: list[Rel], start: str) -> set[str]:
    graph = _paths(rels)
    todo, seen = [start], {start}
    while todo:
        for nxt in graph.get(todo.pop(), []):
            if nxt not in seen:
                seen.add(nxt)
                todo.append(nxt)
    return seen


# ---------------------------------------------------------------- TMDL
def _tag(*parts: str) -> str:
    return str(uuid.uuid5(NAMESPACE, "\n".join(parts)))


def _doc(text: str, depth: int) -> str:
    pad = "\t" * depth
    return "".join(f"{pad}/// {clean_line}\n" for line in text.splitlines()
                   if (clean_line := " ".join("".join(
                       ch if ch.isprintable() else " " for ch in line).split())))


def _column_tmdl(m: Model, t: Table, c: Col) -> str:
    out = _doc(c.description, 1) + f"\tcolumn {q(c.name)}\n\t\tdataType: {c.data_type}\n"
    if c.is_key:
        out += "\t\tisKey\n"
    if c.hidden:
        out += "\t\tisHidden\n"
    if c.fmt:
        out += f"\t\tformatString: {c.fmt}\n"
    out += (f"\t\tlineageTag: {_tag(m.name, t.key, 'column', c.key)}\n"
            f"\t\tsummarizeBy: {c.summarize}\n\t\tsourceColumn: {c.source}\n")
    if c.sort_by:
        out += f"\t\tsortByColumn: {q(c.sort_by)}\n"
    return out


def partition_source(t: Table) -> list[str]:
    columns = ", ".join(f'"{c.source}"' for c in t.columns)
    steps = ["Source = Sql.Database(Server, Database)",
             f'Data = Source{{[Schema="{t.schema}",Item="{t.item}"]}}[Data]']
    last = "Data"
    if t.kind == "date":        # a date table cannot have blanks: leave out the -1 row
        steps.append("Dated = Table.SelectRows(Data, each [full_date] <> null)")
        last = "Dated"
    steps.append(f"Columns = Table.SelectColumns({last}, {{{columns}}})")
    return ["let"] + [f"    {s}{',' if i < len(steps) - 1 else ''}"
                      for i, s in enumerate(steps)] + ["in", "    Columns"]


def table_tmdl(m: Model, t: Table) -> str:
    out = _doc(t.description, 0) + f"table {q(t.name)}\n"
    if t.hidden:
        out += "\tisHidden\n"
    out += f"\tlineageTag: {_tag(m.name, t.key)}\n"
    if t.kind == "date":
        out += "\tdataCategory: Time\n"
    for x in t.measures:
        out += ("\n" + _doc(x.description, 1) + f"\tmeasure {q(x.name)} = {x.dax}\n"
                f"\t\tformatString: {x.fmt}\n"
                f"\t\tdisplayFolder: {x.folder.replace(chr(34), '')}\n"
                f"\t\tlineageTag: {_tag(m.name, t.key, 'measure', x.key)}\n")
    for c in t.columns:
        out += "\n" + _column_tmdl(m, t, c)
    if t.hierarchy:
        out += f"\n\thierarchy Calendar\n\t\tlineageTag: {_tag(m.name, t.key, 'hierarchy')}\n"
        for level, column in t.hierarchy:
            out += (f"\n\t\tlevel {q(level)}\n\t\t\tlineageTag: "
                    f"{_tag(m.name, t.key, 'level', level)}\n\t\t\tcolumn: {q(column)}\n")
    out += f"\n\tpartition {q(t.name)} = m\n\t\tmode: import\n\t\tsource =\n"
    out += "".join(f"\t\t\t\t{line}\n" for line in partition_source(t))
    return out


def relationship_tmdl(m: Model) -> str:
    blocks = []
    for r in m.relationships:
        out = "relationship " + _tag(m.name, "relationship", m.table(r.from_table).key,
                                     m.table(r.from_table).columns[
                                         [c.name for c in m.table(r.from_table).columns]
                                         .index(r.from_column)].key,
                                     m.table(r.to_table).key) + "\n"
        if not r.active:
            out += "\tisActive: false\n"
        if r.both:
            out += "\tcrossFilteringBehavior: bothDirections\n"
        if r.security_both:
            out += "\tsecurityFilteringBehavior: bothDirections\n"
        out += (f"\tfromColumn: {q(r.from_table)}.{q(r.from_column)}\n"
                f"\ttoColumn: {q(r.to_table)}.{q(r.to_column)}\n")
        blocks.append(out)
    return "\n".join(blocks)


def role_tmdl(role: Role) -> str:
    out = f"role {q(role.name)}\n\tmodelPermission: read\n"
    for table, dax in role.filters:
        out += f"\n\ttablePermission {q(table)} = {dax}\n"
    return out


def expressions_tmdl(m: Model, target: str) -> str:
    what = {"tsql": "SQL Server or Azure SQL server name",
            "fabric": "SQL connection string of the Fabric Warehouse",
            "spark": "SQL connection string of the Lakehouse SQL analytics endpoint"}[target]
    database = "Warehouse name" if target == "fabric" else \
        "Lakehouse name" if target == "spark" else "Database name"
    out = []
    for name, value, text in (("Server", "SERVER_NAME", what),
                              ("Database", "DATABASE_NAME", database)):
        out.append(f"/// {text}. Change it for dev, test and prod.\n"
                   f'expression {name} = "{value}" meta [IsParameterQuery=true, Type="Text", '
                   f"IsParameterQueryRequired=true]\n"
                   f"\tlineageTag: {_tag(m.name, 'expression', name)}\n")
    return "\n".join(out)


def model_tmdl(m: Model) -> str:
    out = ("model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n"
           "\tsourceQueryCulture: en-US\n\n"
           "annotation __PBI_TimeIntelligenceEnabled = 0\n\n")     # no hidden auto date tables
    out += "".join(f"ref table {q(t.name)}\n" for t in m.tables)
    if m.roles:
        out += "\n" + "".join(f"ref role {q(r.name)}\n" for r in m.roles)
    return out


def _file_name(name: str, names: Names) -> str:
    safe = re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .") or "object"
    return names.take(safe[:60])


def _project_name(p: Project) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]", "_", p.output.project_name or "dw_wizard")
    return name[:40] or "dw_wizard"


def _json(value: dict) -> str:
    return json.dumps(value, indent=2) + "\n"


SCHEMAS = "https://developer.microsoft.com/json-schemas/fabric"


def project_files(m: Model, target: str) -> dict[str, str]:
    name = m.name
    sm, rp = f"powerbi/{name}.SemanticModel", f"powerbi/{name}.Report"
    f: dict[str, str] = {}
    f[f"powerbi/{name}.pbip"] = _json({
        "$schema": f"{SCHEMAS}/pbip/pbipProperties/1.0.0/schema.json", "version": "1.0",
        "artifacts": [{"report": {"path": f"{name}.Report"}}],
        "settings": {"enableAutoRecovery": True}})
    for folder, kind in ((sm, "SemanticModel"), (rp, "Report")):
        f[f"{folder}/.platform"] = _json({
            "$schema": f"{SCHEMAS}/gitIntegration/platformProperties/2.0.0/schema.json",
            "metadata": {"type": kind, "displayName": name},
            "config": {"version": "2.0", "logicalId": _tag(name, kind)}})
    f[f"{sm}/definition.pbism"] = _json({
        "$schema": f"{SCHEMAS}/item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.2", "settings": {}})
    f[f"{sm}/definition/database.tmdl"] = f"database\n\tcompatibilityLevel: {COMPATIBILITY}\n"
    f[f"{sm}/definition/model.tmdl"] = model_tmdl(m)
    f[f"{sm}/definition/expressions.tmdl"] = expressions_tmdl(m, target)
    f[f"{sm}/definition/cultures/en-US.tmdl"] = "cultureInfo en-US\n"
    if m.relationships:
        f[f"{sm}/definition/relationships.tmdl"] = relationship_tmdl(m)
    names = Names()
    for t in m.tables:
        f[f"{sm}/definition/tables/{_file_name(t.name, names)}.tmdl"] = table_tmdl(m, t)
    names = Names()
    for r in m.roles:
        f[f"{sm}/definition/roles/{_file_name(r.name, names)}.tmdl"] = role_tmdl(r)
    # The smallest report that opens the model: one empty page.
    report = f"{SCHEMAS}/item/report"
    f[f"{rp}/definition.pbir"] = _json({
        "$schema": f"{report}/definitionProperties/2.0.0/schema.json", "version": "4.0",
        "datasetReference": {"byPath": {"path": f"../{name}.SemanticModel"}}})
    f[f"{rp}/definition/version.json"] = _json({
        "$schema": f"{report}/definition/versionMetadata/1.0.0/schema.json", "version": "2.0.0"})
    f[f"{rp}/definition/report.json"] = _json({
        "$schema": f"{report}/definition/report/3.0.0/schema.json", "themeCollection": {}})
    f[f"{rp}/definition/pages/pages.json"] = _json({
        "$schema": f"{report}/definition/pagesMetadata/1.0.0/schema.json",
        "pageOrder": ["page1"], "activePageName": "page1"})
    f[f"{rp}/definition/pages/page1/page.json"] = _json({
        "$schema": f"{report}/definition/page/2.0.0/schema.json", "name": "page1",
        "displayName": "Page 1", "displayOption": "FitToPage", "height": 720, "width": 1280})
    return f


# ---------------------------------------------------------------- readme
def readme(m: Model, d: Design, p: Project) -> str:
    t = d.target
    server = {"tsql": "your SQL Server or Azure SQL server name (the same one as in "
                      "`settings/dev.toml`, if you use `warehouse.py`)",
              "fabric": "the SQL connection string: in Fabric, open the warehouse's Settings, "
                        "page SQL connection string, and copy it",
              "spark": "the SQL connection string: in Fabric, open the Settings of the "
                       "lakehouse's SQL analytics endpoint, page SQL connection string, and "
                       "copy it"}[t]
    database = {"tsql": "the database name", "fabric": "the warehouse name",
                "spark": "the lakehouse name"}[t]
    signin = {"tsql": "Pick Windows, Database or Microsoft account, whichever you use for that "
                      "server, then Connect.",
              "fabric": "Pick Microsoft account, sign in, then Connect.",
              "spark": "Pick Microsoft account, sign in, then Connect."}[t]
    out = [f"# Power BI: {m.name}", "",
           "A semantic model of the gold layer: tables, relationships, measures, a date table "
           "and formats. The report has one empty page.", "",
           "Load the warehouse first (gold must exist and have rows).", "",
           "## Open it", "",
           "1. Install Power BI Desktop on Windows, the September 2026 release or newer.",
           "2. Unzip the download into a short folder such as `C:\\pbi` (Windows limits path "
           "length).",
           f"3. Open the `powerbi` folder and double-click `{m.name}.pbip`.",
           "4. Only if Desktop says it cannot open a project: File, Options and settings, "
           "Options, Preview features, tick Power BI Project (.pbip) save option, OK. Close "
           "Desktop and open the file again.",
           "5. On the Home tab, click the arrow under Transform data, then Edit parameters.",
           f"6. In Server, type {server}.",
           f"7. In Database, type {database}. Click OK, then Apply changes.",
           "8. On the Home tab, click Refresh.",
           f"9. When asked to sign in: {signin} If asked about privacy levels, pick "
           "Organizational.",
           "10. Click Model view (left edge) to see the tables and relationships.",
           "11. File, Save.", "",
           "## Publish it", "",
           "1. On the Home tab, click Publish, pick a workspace, click Select.",
           "2. In the Power BI service, open the workspace. On the semantic model, open the "
           "... menu, then Settings.",
           "3. Under Data source credentials, click Edit credentials and sign in.",
           "4. A server inside your network also needs an on-premises data gateway: pick it "
           "under Gateway and cloud connections.",
           "5. Under Refresh, set a schedule after the warehouse load has finished.", "",
           "## Test and prod", "",
           "The same project works everywhere. Only the two parameters change.", "",
           "- In the service (simplest): publish to the test or prod workspace, open the "
           "semantic model's Settings, open Parameters, change Server and Database, click "
           "Apply, then Refresh now.",
           "- In Desktop: Transform data, Edit parameters, change both, Apply changes, then "
           "Publish to the other workspace.",
           "- Do not commit real server names into git if you do not want them there: the "
           "project ships with the placeholders SERVER_NAME and DATABASE_NAME.", ""]
    facts = [x for x in m.tables if x.kind == "fact"]
    inactive = [r for r in m.relationships if not r.active]
    copies = [x for x in m.tables if "@" in x.key]
    out += ["## How it is built", "",
            "- Data is imported. " + ("Fabric also offers Direct Lake for warehouses and "
                                     "lakehouses; this project does not use it."
                                     if t in ("fabric", "spark") else ""),
            "- Keys and technical columns are hidden. They are still there for DAX."]
    if d.date_dim:
        out.append("- Date is the date table. The warehouse row with date key -1 (unknown) has "
                   "no date, so it is not loaded. Fact rows without a date show under (Blank).")
    if inactive:
        out.append("- A fact has one active date. Its other dates have their own measures, "
                   "for example \"... by delivery date\" (USERELATIONSHIP).")
    if copies:
        out.append("- A dimension used twice by one fact appears twice, so you can filter both "
                   "roles at once: " + ", ".join(x.name for x in copies) + ".")
    if not p.metrics:
        out.append("- No metrics were defined, so each fact has sums of the columns that add "
                   "up and a row count. Prices and rates get no sum.")
    elif any(x.fmt == FORMATS["currency"] for f in facts for x in f.measures):
        out.append("- Money measures are formatted with $. Change it in Measure tools.")
    if m.roles:
        out += ["", "## Who sees which rows", "",
                "1. In the Power BI service, on the semantic model, open the ... menu, then "
                "Security.", "2. Add the people to each role below, then Save.", ""]
        for r in m.roles:
            out.append(f"- **{r.name}**: " + (", ".join(r.members) or "no members listed"))
            limited = {tb for tb, _ in r.filters if m.table(tb).kind != "access"}
            seen = set().union(*(reaches(m.relationships, x) for x in limited)) \
                if limited else set()
            open_facts = [f.name for f in facts if f.name not in seen]
            if limited and open_facts:
                out.append(f"  - Not limited for this role (no link to the filtered table): "
                           f"{', '.join(open_facts)}.")
        out += ["", "- Test it: Modeling tab, View as, pick a role.",
                "- Roles only limit people with Viewer access. Workspace Admins, Members and "
                "Contributors see everything.",
                "- Someone in two roles sees the rows of both.",
                "- If a dimension appears twice, both copies are filtered: a row shows only "
                "when the person may see every one of its members."]
        if any(x.kind == "access" for x in m.tables):
            out.append("- Per-person access is read from `ops.user_access`. Fill that table, "
                       "then refresh the model.")
    if p.security.limit_tables:
        out += ["", "Table permissions from step 4c apply in the database, not in this model. "
                    "Anyone who can open the model sees all its tables."]
    if m.notes:
        out += ["", "## Check these", ""] + [f"- {n}" for n in m.notes]
    out += ["", "## Generating again", "",
            "This folder is rewritten each time. Keep your own report pages in a separate "
            "report, or copy them over before you replace it."]
    return "\n".join(out) + "\n"


def files(d: Design, p: Project) -> dict[str, str]:
    """Files for the zip. Called by output.build_bundle before warehouse.py's plan is made."""
    if not p.output.power_bi or d.target == "duckdb" or not d.gold:
        return {}
    m = build_model(d, p)
    out = project_files(m, d.target)
    out["powerbi/README.md"] = readme(m, d, p)
    return out
