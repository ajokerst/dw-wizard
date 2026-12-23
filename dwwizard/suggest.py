"""Rules engine: propose facts, dimensions, lookups and bridges.

Every decision carries human-readable reasons so the user (and the
optional LLM refinement step) can see why a table was classified.
"""
from __future__ import annotations

import re
from typing import Optional

from .models import (Column, DimLink, ForeignKey, HeaderLine, Schema, Suggestions, Table,
                     TableKind, TableSuggestion)
from .naming import singular, standardize, standardize_table

NUMERIC = re.compile(r"^(decimal|numeric|money|smallmoney|float|real|double|int|bigint|"
                     r"smallint|tinyint|number|integer)")
DATE = re.compile(r"^(date|datetime|datetime2|smalldatetime|timestamp|datetimeoffset)")
TEXT = re.compile(r"^(n?varchar|n?char|n?text|string)")

MEASURE_WORDS = {"amount", "cost", "price", "revenue", "total", "quantity", "weight",
                 "miles", "distance", "count", "fee", "tax", "margin", "paid",
                 "balance", "hours", "duration", "rate", "minutes", "minute", "second",
                 "unit", "score", "rating", "affected", "point", "megabyte"}
FACT_WORDS = {"order", "transaction", "line", "detail", "event", "log", "shipment",
              "movement", "invoice", "payment", "sale", "stop", "load", "activity",
              "history", "receipt", "booking", "holding", "snapshot", "inventory",
              "reading", "measurement", "encounter", "visit", "admission", "claim",
              "appointment", "enrollment", "subscription", "ticket", "session", "trip",
              "call", "return", "refund", "posting", "adjustment", "inspection", "incident",
              "prescription", "attendance", "defect", "downtime",
              "temperature", "telemetry"}
DIM_WORDS = {"customer", "product", "carrier", "location", "employee", "user", "vendor",
             "driver", "equipment", "account", "region", "category", "item", "contact",
             "tag", "address", "company", "office", "team", "supplier", "person", "people",
             "city", "country", "state", "province", "territory", "color", "package",
             "group", "method", "warehouse", "store", "site", "brand", "member", "partner",
             "client", "staff", "department", "branch", "patient", "provider", "physician",
             "facility", "payer", "diagnosis", "procedure", "machine", "plant", "promotion",
             "plan", "student", "teacher", "instructor", "course", "vehicle", "route",
             "policyholder", "holder", "agent", "property", "device", "part"}
CONFIG_WORDS = {"parameter", "setting", "config", "configuration", "setup"}
# Row bookkeeping, not business data: ignored when scoring tables.
AUDIT_COLUMNS = {
    "last_edited_by", "last_edited_when", "last_edited_date", "last_edited_on",
    "valid_from", "valid_to", "created_by", "created_at", "created_date", "created_on",
    "created_when", "modified_by", "modified_at", "modified_date", "modified_on",
    "updated_by", "updated_at", "updated_date", "updated_on", "last_modified",
    "last_modified_by", "last_modified_date", "last_updated", "last_updated_by",
    "row_version", "rowversion", "inserted_at", "inserted_by", "sys_start_time",
    "sys_end_time", "period_start", "period_end", "etl_load_date", "load_date",
    "load_dts", "record_source"}
HISTORY_NAME = re.compile(r"^(.+?)_(archive|archived|history|hist|audit|bak|backup|old)$")
LOOKUP_WORDS = {"status", "type", "code", "reason", "lookup", "ref"}
LINE_WORDS = {"line", "detail", "item", "row", "position"}
NOT_MEASURE = {"latitude", "longitude", "lat", "lon", "zip", "phone", "year", "sequence"}
SCD2_HINTS = {"name", "address", "city", "state", "zip", "status", "phone", "email",
              "manager", "region", "insurance", "rating", "tier"}


def _words(name: str) -> set[str]:
    return {singular(w) for w in standardize(name).split("_")}


def is_audit(col: Column) -> bool:
    return standardize(col.name) in AUDIT_COLUMNS


def _is_key_like(col: Column) -> bool:
    std = standardize(col.name)
    return col.is_primary_key or col.foreign_key is not None or std == "id" \
        or std.endswith("_id") or std.endswith("_key")


def _is_measure(col: Column) -> bool:
    if _is_key_like(col) or not NUMERIC.match(col.data_type):
        return False
    words = _words(col.name)
    if words & NOT_MEASURE:
        return False
    return bool(words & MEASURE_WORDS) or col.data_type.startswith(("decimal", "money",
                                                                    "numeric", "float"))


# Measure additivity: a rate, ratio, percentage, unit price or discount is never summed;
# a balance, inventory level or quota is summed across entities but not across dates.
NON_ADDITIVE_WORDS = {"price", "rate", "ratio", "percent", "percentage", "discount",
                      "temperature", "margin", "average", "pct", "vibration", "pressure",
                      "humidity", "voltage", "speed", "score", "rating", "bmi", "index", "gpa"}
SEMI_ADDITIVE_WORDS = {"balance", "outstanding", "inventory", "stocktake", "quota", "ytd",
                       "mrr", "arr", "headcount", "reserve"}
# "discount_amount" and "total_price" are money that adds up; "unit_price" never does.
AMOUNT_WORDS = {"amount", "total", "extended"}
PER_WORDS = {"unit", "per", "each", "rate", "ratio", "percent", "percentage", "pct", "average"}
SNAPSHOT_WORDS = {"holding", "holdings", "inventory", "snapshot", "balance",
                  "census", "quota_history"}


PERIODIC_WORDS = {"snapshot", "daily", "weekly", "monthly", "quarterly", "period", "quota",
                  "census", "balance", "eod"}


def fact_type(t: Table, measures: list[Column], fks: list[Column],
              additivity: dict[str, str]) -> tuple[str, str]:
    """Kimball fact table type from structure alone, with the reason.

    periodic_snapshot: a date is part of the key and amounts are balances, quotas or levels.
    current_state:     no business date and on-hand style amounts (a table that is
                       overwritten in place; capture it daily to make a periodic snapshot).
    accumulating:      several milestone dates that fill in later (nullable).
    factless:          links and a date but nothing to add up.
    transaction:       everything else.
    """
    dates = [c for c in t.columns if DATE.match(c.data_type) and not is_audit(c)]
    words = _words(t.name)
    semi = any(v == "semi_additive" for v in additivity.values())
    pk_dates = [c for c in t.primary_key if DATE.match(c.data_type)]
    nullable = [c for c in dates if c.nullable]
    if pk_dates and len(t.primary_key) > 1 and (semi or words & PERIODIC_WORDS):
        return "periodic_snapshot", (f"periodic snapshot: one row per entity per "
                                     f"{pk_dates[0].name}")
    if not dates and (semi or words & SNAPSHOT_WORDS):
        return "current_state", ("current state: no business date and on-hand style "
                                 "amounts; capture it each load for history")
    if (len(dates) >= 3 and nullable) or len(nullable) >= 2:
        return "accumulating_snapshot", ("accumulating snapshot: milestone dates that fill "
                                         "in later (" + ", ".join(c.name for c in dates) + ")")
    if not measures and len(fks) >= 2 and dates:
        return "factless", "factless: links and a date, nothing to add up"
    return "transaction", ""


def measure_additivity(table_name: str, column_name: str) -> str:
    """Classify a measure as additive, semi_additive (not across time) or non_additive."""
    col = standardize(column_name)
    words = set(col.split("_"))
    table = standardize_table(table_name)
    table_words = set(table.split("_"))
    if words & AMOUNT_WORDS and not words & (PER_WORDS | SEMI_ADDITIVE_WORDS | {"temperature"}):
        return "additive"         # an amount or total is a sum, not a unit price
    if {"result", "value"} <= words or {"reading", "value"} <= words:
        return "non_additive"     # lab results and meter values mix units
    if words & NON_ADDITIVE_WORDS or "per" in words:       # cost_per_mile
        return "non_additive"
    if "cost" in words and (words & {"unit", "standard", "last", "average", "avg"}):
        return "non_additive"
    if col in ("on_hand", "quantity_on_hand") or "on_hand" in col:
        return "semi_additive"
    if words & SEMI_ADDITIVE_WORDS:
        return "semi_additive"
    if table_words & SNAPSHOT_WORDS and words & {"quantity", "qty", "units", "unit", "stock"}:
        return "semi_additive"
    return "additive"


# ---------------------------------------------------------------- key inference
KEY_SUFFIX = re.compile(r"_?(key|id|code|num|no)$")


def column_prefix(t: Table) -> str:
    """Shared short prefix on every column, e.g. 'c_' in TPC-H customer (c_custkey...)."""
    names = [standardize(c.name) for c in t.columns]
    if len(names) < 2:
        return ""
    first = names[0].split("_")[0]
    if 1 <= len(first) <= 4 and all(n.startswith(first + "_") and n != first + "_"
                                    for n in names):
        return first + "_"
    return ""


def _match_name(col: Column, prefix: str) -> str:
    """Column name used for key matching: standardized, table prefix removed."""
    std = standardize(col.name)
    return std[len(prefix):] if prefix and std.startswith(prefix) else std


def find_history_copies(schema: Schema) -> dict[int, Table]:
    """Archive / history copies of another table: {id(copy): base table}.

    A copy has no declared keys, a name like <base>_Archive or <base>_History (or lives
    in an archive/history schema), and the base table's columns.
    """
    out: dict[int, Table] = {}
    for t in schema.tables:
        if t.primary_key or any(c.foreign_key and not c.foreign_key.inferred
                                for c in t.columns):
            continue
        std = standardize(t.name)
        m = HISTORY_NAME.match(std)
        base_name = m.group(1) if m else (std if t.schema_name.lower() in
                                          ("archive", "history", "hist", "audit") else None)
        if not base_name:
            continue
        cols = {c.name.lower() for c in t.columns}
        for b in schema.tables:
            if b is t or b.source != t.source or standardize(b.name) != base_name:
                continue
            base_cols = {c.name.lower() for c in b.columns}
            if base_cols and len(base_cols & cols) >= 0.9 * len(base_cols):
                out[id(t)] = b
                break
    return out


def infer_primary_keys(schema: Schema, skip: set[int] | None = None) -> list[str]:
    """For tables with no declared PK, use the leading key-style columns that name the table.

    customer(c_custkey, c_name)            -> c_custkey
    partsupp(ps_partkey, ps_suppkey, ...)  -> ps_partkey + ps_suppkey
    lineitem(l_orderkey, ...)              -> none ('order' does not name lineitem)
    """
    notes = []
    for t in schema.tables:
        if t.primary_key or id(t) in (skip or set()):
            continue
        prefix = column_prefix(t)
        table = standardize_table(t.name).replace("_", "")
        picked: list[Column] = []
        seen_stems: set[str] = set()
        for c in t.columns:
            m = _match_name(c, prefix)
            if c.foreign_key is not None or (not KEY_SUFFIX.search(m) and m != "id"):
                break           # a declared link to another table is not this table's key
            stem = KEY_SUFFIX.sub("", m).replace("_", "")
            if picked and stem in seen_stems:
                break           # StateProvinceCode after StateProvinceID: alternate key
            if m == "id" or (stem and (stem in table or table.startswith(stem)
                                       or stem.startswith(table))):
                picked.append(c)
                seen_stems.add(stem)
            else:
                break           # first key column that names another table ends the key
        if picked:
            for c in picked:
                c.is_primary_key = True
                c.nullable = False
            notes.append(f"Inferred primary key {t.name}({', '.join(c.name for c in picked)}): "
                         "no key was declared")
    return notes


def infer_foreign_keys(schema: Schema, skip: set[int] | None = None) -> list[str]:
    """Fill in missing FKs by matching column names to other tables' PKs.

    Rules (applied only to columns with no declared FK):
      1. exact PK-name match:   orders.customer_id -> customers.customer_id
      2. role-playing suffix:   loads.origin_location_id -> locations.location_id
    Returns notes describing each inferred link.
    """
    notes: list[str] = []
    pk_index: dict[str, tuple[Table, Column]] = {}
    skip = skip or set()
    for t in schema.tables:
        pks = t.primary_key
        if len(pks) == 1 and id(t) not in skip:
            pk_index[_match_name(pks[0], column_prefix(t))] = (t, pks[0])
    for t in schema.tables:
        if id(t) in skip:
            continue
        prefix = column_prefix(t)
        single_pk = {_match_name(c, prefix) for c in t.primary_key} \
            if len(t.primary_key) == 1 else set()
        for col in t.columns:
            if col.foreign_key is not None:
                continue
            std = _match_name(col, prefix)
            if std in single_pk:
                continue
            match = pk_index.get(std)
            role = None
            if match is None:
                for pk_name, cand in pk_index.items():
                    if std.endswith("_" + pk_name) and cand[0] is not t:
                        match, role = cand, std[: -(len(pk_name) + 1)]
                        break
            if match and match[0] is not t:
                col.foreign_key = ForeignKey(ref_table=match[0].name,
                                             ref_column=match[1].name,
                                             inferred=True, role=role)
                notes.append(f"Inferred {t.name}.{col.name} -> {match[0].name}."
                             f"{match[1].name}" + (f" (role: {role})" if role else ""))
    return notes


# ---------------------------------------------------------------- classification
def _classify(t: Table, in_refs: int, line_refs: int = 0,
              is_line: bool = False) -> TableSuggestion:
    cols = [c for c in t.columns if not is_audit(c)]      # audit columns say nothing
    fks = [c for c in cols if c.foreign_key]
    measures = [c for c in cols if _is_measure(c)]
    dates = [c for c in cols if DATE.match(c.data_type)]
    if _words(t.name) & FACT_WORDS and len(fks) >= 2 and any(not c.nullable for c in dates):
        # An event other events point back to (an encounter with claims and lab results):
        # being pointed at says "parent event" here, not "business entity".
        in_refs = min(in_refs, 1)
    texts = [c for c in cols if TEXT.match(c.data_type) and not _is_key_like(c)]
    non_key = [c for c in cols if not _is_key_like(c)]
    name_words = _words(t.name)
    reasons: list[str] = []

    # Bridge: two or more FKs and almost nothing else. A lone business date makes it an
    # event (attendance, enrollment): a factless fact, handled below.
    # An optional end date (EmployeeDepartmentHistory) is an effective-dated link: still a bridge.
    lone_date = len(non_key) == 1 and bool(DATE.match(non_key[0].data_type)) \
        and not non_key[0].nullable
    # A table with its own id that others point at (a class section) is an entity, not a link.
    entity = in_refs > 0 and len(t.primary_key) == 1 and t.primary_key[0].foreign_key is None
    if len(fks) >= 2 and len(non_key) <= 1 and not measures and not lone_date and not entity:
        return TableSuggestion(
            table=t.name, kind=TableKind.BRIDGE, confidence=0.85,
            proposed_name="bridge_" + standardize_table(t.name),
            reasons=[f"{len(fks)} foreign keys and {len(non_key)} other column(s): "
                     "looks like a many-to-many link"],
            grain=[c.name for c in t.primary_key],
            dimension_links=[DimLink(column=c.name, dimension=c.foreign_key.ref_table,
                                     dim_column=c.foreign_key.ref_column or None,
                                     inferred=c.foreign_key.inferred) for c in fks],
            scores={"bridge": 1.0})

    # Links out count less after the third: dimensions often point at several
    # lookups. Being pointed at is the strongest dimension signal.
    fact = 2.0 * min(len(fks), 3) + 1.0 * max(len(fks) - 3, 0) + 1.5 * len(measures) \
        + (1.0 if dates else 0.0)
    dim = 3.0 * in_refs + 3.0 * (len(texts) / max(len(cols), 1)) \
        + (1.0 if len(fks) <= 1 else 0.0)
    if fks:
        reasons.append(f"{len(fks)} foreign key(s) to other tables")
    if measures:
        reasons.append("numeric measures: " + ", ".join(c.name for c in measures))
    if in_refs:
        reasons.append(f"referenced by {in_refs} other table(s)")
    if name_words & FACT_WORDS:
        fact += 4.0
        reasons.append("name suggests an event/transaction")
    if line_refs:
        fact += 3.0
        reasons.append("has its own line table: looks like a header (invoice, order...)")
    if is_line:
        fact += 4.0
        reasons.append("line rows of a header: its key is the header key plus a line number")
    if name_words & DIM_WORDS and not is_line:
        dim += 4.0
        reasons.append("name suggests a business entity")

    # Lookup: a code -> description table. Either the name says so, or it has
    # exactly one descriptive column and nothing else besides the key.
    is_lookup = (bool(name_words & LOOKUP_WORDS) and len(cols) <= 4) or (
        len(non_key) == 1 and len(texts) == 1 and not measures and not fks)
    if name_words & CONFIG_WORDS and not in_refs:
        reasons.append("looks like application settings, not business data")
        kind, conf = TableKind.UNKNOWN, 0.5
    elif is_lookup:
        reasons.append("small code/description table")
        kind = TableKind.LOOKUP
        conf = 0.8
    elif abs(fact - dim) < 1.0:
        kind, conf = TableKind.UNKNOWN, 0.4
        reasons.append("scores are close: needs your decision")
    else:
        kind = TableKind.FACT if fact > dim else TableKind.DIMENSION
        conf = round(min(0.95, 0.5 + abs(fact - dim) / (fact + dim + 1e-9) / 2), 2)

    std = standardize_table(t.name)
    s = TableSuggestion(table=t.name, kind=kind, confidence=conf, reasons=reasons,
                        proposed_name=("fact_" if kind == TableKind.FACT else
                                       "stg_" if kind == TableKind.UNKNOWN else "dim_") + std,
                        scores={"fact": round(fact, 2), "dimension": round(dim, 2)})
    if kind == TableKind.FACT:
        s.grain = [c.name for c in t.primary_key]
        s.measures = [c.name for c in measures]
        s.measure_additivity = {c.name: measure_additivity(t.name, c.name)
                                for c in measures}
        s.fact_type, why = fact_type(t, measures, fks, s.measure_additivity)
        if why:
            s.reasons.append(why)
        if not s.grain and s.fact_type == "current_state" and fks:
            # No declared key on an overwritten-in-place table: everything that is not an
            # amount identifies the row (product + warehouse + bin).
            s.grain = [c.name for c in cols if c not in measures]
            s.reasons.append("no key declared: assuming one row per " + ", ".join(s.grain)
                             + " (check it in Edit model)")
        s.dimension_links = [DimLink(column=c.name, dimension=c.foreign_key.ref_table,
                                     dim_column=c.foreign_key.ref_column or None,
                                     role=c.foreign_key.role,
                                     inferred=c.foreign_key.inferred) for c in fks]
        s.degenerate_dims = [c.name for c in cols
                             if TEXT.match(c.data_type) and not c.foreign_key
                             and _words(c.name) & {"number", "num", "reference", "ref"}]
    else:
        s.natural_key = [c.name for c in t.primary_key]
        if kind == TableKind.LOOKUP:
            s.suggested_scd = 1
        else:
            tracked = [c.name for c in cols
                       if not c.is_primary_key and _words(c.name) & SCD2_HINTS]
            s.suggested_scd = 2 if tracked else 1
            s.scd_tracked = tracked
            if tracked:
                s.reasons.append("attributes that change over time: " + ", ".join(tracked))
    return s


def _key(t: Table) -> str:
    return f"{t.source}.{t.schema_name}.{t.name}".lower()


def resolve_ref(schema: Schema, from_table: Table, ref_table: str) -> Optional[Table]:
    """Find the referenced table: same source+schema first, then same source, then any."""
    ref = ref_table.lower()
    candidates = [t for t in schema.tables if t.name.lower() == ref]
    for test in (lambda t: t.source == from_table.source
                 and t.schema_name == from_table.schema_name,
                 lambda t: t.source == from_table.source,
                 lambda t: True):
        hits = [t for t in candidates if test(t)]
        if hits:
            return hits[0]
    return None


def suggest(schema: Schema, infer_fks: bool = True) -> Suggestions:
    history = find_history_copies(schema)
    skip = set(history)
    notes = (infer_primary_keys(schema, skip) + infer_foreign_keys(schema, skip)) \
        if infer_fks else []
    if history:
        notes.append(f"Left out {len(history)} history/archive copies of other tables: "
                     + ", ".join(sorted(t.name for t in schema.tables if id(t) in history)))

    # Resolve every FK to a concrete table key, then count incoming references.
    resolved: dict[tuple[str, str], str] = {}      # (table key, column) -> target key
    # A table pointed at by its own line table (InvoiceLines -> Invoices) is a header:
    # that reference counts toward "fact", not toward "dimension".
    in_refs: dict[str, int] = {_key(t): 0 for t in schema.tables}
    line_refs: dict[str, int] = {_key(t): 0 for t in schema.tables}
    for t in schema.tables:
        targets, header_targets = set(), set()
        if id(t) in history:
            continue
        for c in t.columns:
            if c.foreign_key and not is_audit(c):
                target = resolve_ref(schema, t, c.foreign_key.ref_table)
                if target is not None:
                    resolved[(_key(t), c.name)] = _key(target)
                    if target is not t and (_named_line_of(t, target) or
                                            _child_by_key(t, c)):
                        header_targets.add(_key(target))
                    else:
                        targets.add(_key(target))
        for k in targets:
            in_refs[k] += 1
        for k in header_targets:
            line_refs[k] += 1

    results = []
    for t in schema.tables:
        if id(t) in history:
            base = history[id(t)]
            results.append(TableSuggestion(
                key=_key(t), source=t.source, table=t.name, kind=TableKind.UNKNOWN,
                confidence=0.9, proposed_name="stg_" + standardize_table(t.name),
                history_of=_key(base),
                reasons=[f"history copy of {base.name} (same columns, no keys); left out of "
                         "the warehouse. It can seed SCD history later."]))
            continue
        is_line = any(c.foreign_key and _child_by_key(t, c) for c in t.primary_key)
        r = _classify(t, in_refs[_key(t)], line_refs[_key(t)], is_line)
        r.key, r.source = _key(t), t.source
        for link in r.dimension_links:
            link.dimension_key = resolved.get((r.key, link.column))
        results.append(r)
    by_key = {r.key: r for r in results}

    # Links from one fact to another. A line table pointing at its header (InvoiceLines
    # -> Invoices) is a header/line pair: by default one fact per line with the header's
    # dimensions and dates copied down (step 2, Grain). Any other fact-to-fact link
    # keeps the number on the fact as a degenerate dimension, with no join.
    tables_by_key = {_key(t): t for t in schema.tables}
    pairs: list[HeaderLine] = []
    for r in results:
        if r.kind != TableKind.FACT:
            continue
        t = tables_by_key[r.key]
        for link in r.dimension_links:
            target = by_key.get(link.dimension_key or "")
            if not target or target.kind != TableKind.FACT:
                continue
            if link.column not in r.degenerate_dims:
                r.degenerate_dims.append(link.column)
            ht = tables_by_key[target.key]
            if target.key != r.key and not any(p.line == r.key for p in pairs) \
                    and _is_line_of(t, ht, link):
                pairs.append(HeaderLine(
                    header=target.key, line=r.key, header_table=target.table,
                    line_table=r.table, line_column=link.column,
                    header_column=ht.primary_key[0].name,
                    header_measures=list(target.measures)))
                notes.append(f"{r.table} is the line table of {target.table}: by default one "
                             f"fact row per line, with {_possessive(target.table)} dimensions and dates "
                             "copied onto each line (Grain, step 2)")
            elif target.key == r.key:
                notes.append(f"{r.table}.{link.column} points back at {r.table}: kept as a "
                             "degenerate dimension (a plain column, no join)")
            else:
                notes.append(f"{r.table}.{link.column} points at fact {target.table}: kept as "
                             "a degenerate dimension (the number stays on the fact, no join)")

    folded = {p.header for p in pairs}
    header_of = {p.line: by_key[p.header] for p in pairs}
    bus: dict[str, list[str]] = {}
    for r in results:
        if r.kind != TableKind.FACT or r.key in folded:
            continue
        dims = []
        links = list(r.dimension_links)
        if r.key in header_of:
            links += header_of[r.key].dimension_links
        for link in links:
            target = by_key.get(link.dimension_key or "")
            if target and target.kind in (TableKind.DIMENSION, TableKind.LOOKUP):
                label = target.proposed_name + (f" ({link.role})" if link.role else "")
                if label not in dims:
                    dims.append(label)
        bus[r.proposed_name] = dims

    # Same gold name from different sources: conform or rename.
    by_name: dict[str, list[str]] = {}
    for r in results:
        by_name.setdefault(standardize_table(r.table), []).append(r.key)
    for name, keys in by_name.items():
        if len(keys) > 1:
            notes.append(f"'{name}' comes from {len(keys)} tables ({', '.join(keys)}): "
                         "conform them into one table or rename")

    has_dates = any(DATE.match(c.data_type) for t in schema.tables for c in t.columns)
    if has_dates:
        for name in bus:
            bus[name].append("dim_date")
    return Suggestions(tables=results, header_lines=pairs, add_date_dimension=has_dates,
                       bus_matrix=bus, notes=notes)


def _possessive(name: str) -> str:
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def _named_line_of(line: Table, header: Table) -> bool:
    """InvoiceLines / order_detail / invoices_line: the header's name plus a line word that
    is not already in the header's name (StockItemTransactions is not a line of StockItems)."""
    lw, hw = _words(line.name), _words(header.name)
    return hw <= lw and bool((lw - hw) & LINE_WORDS)


def _is_line_of(line: Table, header: Table, link: DimLink) -> bool:
    """Is `line` the line/detail table of `header`, joined on `link`?

    The link must hit the header's single-column key, and either the line's name holds
    the header's name plus a line word (InvoiceLines, order_detail, invoices_line), or
    the header key is part of the line's own composite key (OrderID + LineNo).
    """
    if len(header.primary_key) != 1:
        return False
    hk = header.primary_key[0].name.lower()
    if (link.dim_column or hk).lower() != hk:
        return False
    by_name = _named_line_of(line, header)
    col = next((c for c in line.columns if c.name == link.column), None)
    return by_name or (col is not None and _child_by_key(line, col))


def _child_by_key(t: Table, col: Column) -> bool:
    """col is part of t's composite key next to a line number (OrderID + LineNo), not
    next to another foreign key (that is a bridge) or an effective date (history)."""
    pk = t.primary_key
    return len(pk) > 1 and col.is_primary_key and \
        all(not c.foreign_key and not DATE.match(c.data_type)
            for c in pk if c.name != col.name)
