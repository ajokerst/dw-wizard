"""One thing, many sources: the customers of the CRM and of the ERP as one dimension (step 2).

Each source's silver view gets a match ID made from the columns you pick (an email, a tax
number). A shared silver view joins the sources on it, the first source winning where both have
a value, and gold builds one dimension from that. Facts find their row through their own
source's table, so an order from the ERP keeps using the ERP's customer number.

A record with an empty match column keeps an ID of its own (source and key): nothing is lost,
and nothing is joined by accident.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from . import security
from .design import CType, Design, Match, Member, SCol, STable, canonical, table_key
from .naming import standardize, standardize_table
from .project import Project, SharedMember, SharedTable
from .sqlgen import q, qt

SIZE = 400          # an indexed key must stay short on SQL Server
PUNCTUATION = " -./()+"
# Words people use for the same thing.
SAME_THING = [("customer", "client", "buyer", "shopper"),
              ("product", "item", "article", "material"), ("supplier", "vendor"),
              ("employee", "staff", "worker", "associate"),
              ("location", "site", "facility"), ("store", "shop", "outlet"),
              ("carrier", "hauler", "transporter"), ("department", "division")]
# What usually recognizes a record, best first.
RECOGNIZE = ["tax", "vat", "ein", "duns", "gtin", "upc", "ean", "isbn", "sku", "npi", "mrn",
             "vin", "iban", "email", "mail", "scac", "mc", "code", "number", "reference",
             "phone", "mobile", "name"]


# ---------------------------------------------------------------- the design
def usable(p: Project, full: Project, tables: list, kind_of, warnings: list[str]
           ) -> list[SharedTable]:
    """The groups that can be built. A group that cannot is said out loud and left apart."""
    by_key = {table_key(t.source, t.schema_name, t.name): t for t in tables}
    out, taken = [], set()
    for g in p.shared:
        if not g.on:
            continue
        name = standardize(g.name or "")
        members = [m.model_copy(update={"table": m.table.lower()}) for m in g.members]
        members = [m for m in members if m.table in by_key]
        why = ""
        if not name:
            why = "it has no name"
        elif len(members) < 2:
            why = "fewer than two of its tables are in the design"
        elif len({m.table for m in members}) < len(members) or taken & {m.table for m in members}:
            why = "a table can only be in it once, and in one shared table"
        elif len({len(m.match) for m in members}) > 1 or not members[0].match:
            why = "every table needs the same number of columns to match on"
        for m in members if not why else []:
            t = by_key[m.table]
            missing = [c for c in m.match if c not in {x.name for x in t.columns}]
            if kind_of(m.table) not in ("dimension", "lookup"):
                why = f"{t.name} is not a dimension"
            elif missing:
                why = f"{t.name} has no column {', '.join(missing)}"
        if why:
            warnings.append(f"Shared table '{g.name}' (step 2) is not built because {why}. Its "
                            "tables stay separate dimensions")
            continue
        taken |= {m.table for m in members}
        out.append(g.model_copy(update={"name": name, "members": members}))
    return out


def _personal(full: Project, group: SharedTable) -> bool:
    """Would the match ID show personal data? Then a number made from it is stored instead."""
    choice = {(c.table.lower(), c.column): c.action for c in full.security.columns}
    found = {(f["table"], f["column"]) for f in security.find(full)}
    return any(choice.get((m.table, c), "undecided" if (m.table, c) in found else "not_personal")
               != "not_personal" for m in group.members for c in m.match)


def _widest(a: CType, b: CType) -> CType:
    if a == b:
        return a
    text = CType("varchar", length=None if None in (a.length, b.length) else
                 max(a.length or 0, b.length or 0), unicode=a.unicode or b.unicode)
    if a.base == b.base == "varchar":
        return text
    order = ["smallint", "int", "bigint"]
    if a.base in order and b.base in order:
        return max(a, b, key=lambda x: order.index(x.base))
    if a.is_numeric and b.is_numeric:
        if "float" in (a.base, b.base):
            return CType("float")
        digits = {"smallint": (5, 0), "int": (10, 0), "bigint": (19, 0)}
        (p1, s1), (p2, s2) = [digits.get(x.base, (x.precision or 18, x.scale or 0))
                              for x in (a, b)]
        # 38 digits at most. When both do not fit, decimals give way: a whole digit too few
        # stops the load. SQL Server does the same.
        whole = max(p1 - s1, p2 - s2)
        scale = min(max(s1, s2), 38 - whole)
        return CType("decimal", precision=whole + scale, scale=scale)
    if a.is_temporal and b.is_temporal:
        return CType("datetime")
    longest = [x.length for x in (a, b) if x.base == "varchar"]
    return CType("varchar", length=None if None in longest else max([60, *longest]),
                 unicode=a.unicode or b.unicode)


def shared_table(group: SharedTable, by_key: dict[str, STable], names: set[str], full: Project,
                 warnings: list[str], notes: list[str]) -> Optional[STable]:
    """Adds the match ID to each source's silver view and returns the view that joins them."""
    views = [by_key[m.table] for m in group.members]
    for s in views:
        if len(s.natural_key) != 1:
            warnings.append(f"Shared table '{group.name}' (step 2) is not built because "
                            f"{s.table} needs one key column. Its tables stay separate "
                            "dimensions")
            return None
    name = group.name
    while name in names:
        name += "_shared"
    hashed = _personal(full, group)
    unicode = any(s.col(c.name).ctype.unicode for s, m in zip(views, group.members)
                  for c in s.columns if c.bronze in m.match)
    id_type = CType("bigint") if hashed else CType("varchar", length=SIZE, unicode=unicode)
    match_id = f"{name}_match_id"
    first, first_view = group.members[0], views[0]
    first_name = {c.bronze: c.name for c in first_view.columns if c.bronze}
    out: dict[str, SCol] = {match_id: SCol(match_id, id_type, nullable=False)}
    members = []
    for i, (m, s) in enumerate(zip(group.members, views)):
        key = s.natural_key[0]
        key_bronze = next((c.bronze for c in s.columns if c.name == key), None)
        if key_bronze is None or match_id in {c.name for c in s.columns}:
            warnings.append(f"Shared table '{group.name}' (step 2) is not built because of a "
                            f"name clash in {s.table}")
            return None
        # The key is an ordinary column only when it is what recognizes the record.
        key_is_match = m.match == [key_bronze]
        picks: dict[str, str] = {}
        for c in s.columns:
            if c.bronze and c.bronze in m.match:
                n = first_name[first.match[m.match.index(c.bronze)]]
                if not key_is_match and c.name == key:
                    n = c.name
            elif c.name == key:
                n = f"{standardize(s.source)}_{c.name}"
            elif c.bronze and m.columns.get(c.bronze) in first_name:
                n = first_name[m.columns[c.bronze]]
            else:
                n = c.name
            if n == match_id or n in picks:
                n = f"{standardize(s.source)}_{c.name}"
            picks[n] = c.name
            have = out.get(n)
            if have is None:
                out[n] = SCol(n, c.ctype, nullable=True, bronze=c.bronze or n)
            else:
                have.ctype = _widest(have.ctype, c.ctype)
        s.columns.append(SCol(match_id, id_type, nullable=False, match=Match(
            parts=list(m.match), key=key_bronze, source=standardize(s.source),
            ignore_punctuation=group.ignore_punctuation, hashed=hashed)))
        picks[match_id] = match_id
        members.append(Member(view=s.name, key=key, picks=picks, newest=s.order_by))
    seen: set[str] = set()
    for c in out.values():          # the source name finds a column again (labels, history)
        if c.bronze and c.bronze in seen:
            c.bronze = f"{c.bronze}:{c.name}"
        seen.add(c.bronze or "")
    told = " + ".join(f"{s.source}.{s.table}" for s in views)
    notes.append(f"dim_{name}: one dimension for {told}, matched on "
                 + " and ".join(first.match) + (" (stored as a number, because it is personal "
                                                "data)" if hashed else "")
                 + f". {first_view.source} wins where both have a value")
    return STable(key=first_view.key, source=" + ".join(dict.fromkeys(s.source for s in views)),
                  schema_name=first_view.schema_name, table=first_view.table, bronze_name="",
                  name=name, columns=list(out.values()), bronze_columns=[],
                  natural_key=[match_id], rule_abbr=first_view.rule_abbr,
                  extract="full" if all(s.extract == "full" for s in views) else "changes",
                  members=members, plain={c.name: c.ctype for c in out.values()})


def fact_column(src: STable, column: str, member: STable, match_id: str) -> str:
    """The match ID of the record a fact points at, looked up in its own source's table."""
    for c in src.columns:
        if c.fold and c.fold[1] == match_id and any(
                a == c.fold[0] and view == member.name and fk == column
                for a, view, fk, _ in src.folds):
            return c.name
    alias = f"id_{len(src.folds) + 1}"
    src.folds.append((alias, member.name, column, member.natural_key[0]))
    stem = re.sub(r"_(id|key|code|cd|num|no)$", "", column)
    name = f"{stem}_match_id"
    while any(c.name == name for c in src.columns):
        name += "_2"
    of = member.col(match_id)
    src.columns.append(SCol(name, of.ctype, fold=(alias, match_id)))
    return name


# ---------------------------------------------------------------- SQL (DuckDB syntax)
def match_sql(m: Match, value, text) -> str:
    """The ID of one record in one source. value(source column) is its SQL, text(source column)
    the text type to read it as."""
    parts = []
    for c in m.parts:
        e = f"UPPER(TRIM(__CAST({value(c)}, '{text(c)}')))"
        for ch in PUNCTUATION if m.ignore_punctuation else "":
            e = f"REPLACE({e}, '{ch}', '')"
        parts.append(e)
    blank = " OR ".join(f"{e} IS NULL OR {e} = ''" for e in parts)
    whole = parts[0] if len(parts) == 1 else f"CONCAT_WS('|', {', '.join(parts)})"
    own = f"CONCAT('{m.source}:', __CAST({value(m.key)}, 'varchar(150)'))"
    got = f"CASE WHEN {blank} THEN {own} ELSE {whole} END"
    return f"__SK({got})" if m.hashed else got


def shared_select(d: Design, s: STable, table=qt) -> str:
    """The silver view that joins the sources of a shared table: one row per match ID, each
    column from the first source that has a value."""
    mid = s.natural_key[0]
    types = {m.view: {c.name: c.ctype for c in d.view(m.view).columns} for m in s.members}
    every = " UNION ".join(f'SELECT {q(m.picks[mid])} AS {q(mid)} FROM {table("silver", m.view)} '
                           f'WHERE {q(m.key)} IS NOT NULL' for m in s.members)
    joins = []
    for i, m in enumerate(s.members, 1):
        order = ([f'CASE WHEN "v".{q(m.newest)} IS NULL THEN 1 ELSE 0 END',
                  f'"v".{q(m.newest)} DESC'] if m.newest else []) + [f'"v".{q(m.key)}']
        joins.append(
            f'LEFT JOIN (SELECT "v".*, ROW_NUMBER() OVER (PARTITION BY "v".{q(m.picks[mid])} '
            f'ORDER BY {", ".join(order)}) AS "dw_pick" FROM {table("silver", m.view)} AS "v" '
            f'WHERE "v".{q(m.key)} IS NOT NULL) AS "m{i}" ON "m{i}".{q(m.picks[mid])} = '
            f'"k".{q(mid)} AND "m{i}"."dw_pick" = 1')
    inner, outer = [f'"k".{q(mid)}'], []
    by_bronze = {c.bronze: c.name for c in s.columns if any(c.name in m.picks for m in s.members)}
    for c in s.columns:
        got = []
        for i, m in enumerate(s.members, 1):
            col = m.picks.get(c.name)
            if col is None or c.name == mid:
                continue
            ref, ct = f'"m{i}".{q(col)}', types.get(m.view, {}).get(col)
            want = s.plain.get(c.name, c.ctype)
            if ct is not None and ct.base == "varchar":
                ref = f"CASE WHEN TRIM({ref}) = '' THEN NULL ELSE {ref} END"
            if ct is not None and ct != want and ct.base != want.base:
                ref = f"__CAST({ref}, '{want}')"
            got.append(ref)
        if got:
            inner.append((got[0] if len(got) == 1 else f"COALESCE({', '.join(got)})")
                         + f" AS {q(c.name)}")
        base = c.name if got or c.name == mid else by_bronze.get(c.expr_of or "", c.name)
        ref = f'"x".{q(base)}'
        outer.append(f"{c.expr.replace('{b}', ref) if c.expr else ref} AS {q(c.name)}")
    return (f'SELECT {", ".join(outer)} FROM (SELECT {", ".join(inner)} FROM ({every}) AS "k" '
            f'{" ".join(joins)}) AS "x"')


def upgrades(d: Design) -> list[dict]:
    """A warehouse that already holds the first source's records as this dimension: how its rows
    get the shared ID, so keys and history stay. warehouse.py deploy runs it once."""
    from .sqlgen import finalize
    out = []
    for g in d.gold:
        s = d.view(g.silver)
        if not s.members or g.junk_cols:
            continue
        first, mid = s.members[0], g.natural_key[0]
        view = d.view(first.view)
        match = next(c.match for c in view.columns if c.match)
        kept = next(n for n, col in first.picks.items() if col == first.key)    # crm_customer_id
        types = {c.name: c.ctype for c in g.columns}
        other = f"CONCAT('{match.source}:', __CAST(\"f\".{q(first.key)}, 'varchar(150)'))"
        unknown = "-1" if types[mid].base == "bigint" else "'-1'"
        blank = types[kept] if kept in types else view.col(first.key).ctype
        nobody = "-1" if blank.is_numeric else "'-1'"
        # Two old rows can be the same record now. The first one gets the ID; facts move to it.
        rows = (f'SELECT "f".{q(g.sk)} AS "sk", CASE WHEN "f".{q(first.key)} = {nobody} THEN '
                f'{unknown} ELSE COALESCE("v"."mid", '
                f'{f"__SK({other})" if types[mid].base == "bigint" else other}) END AS "mid", '
                f'"f".{q(first.key)} AS "own" FROM {qt("gold", g.name)} AS "f" LEFT JOIN '
                f'(SELECT {q(first.picks[mid])} AS "mid", MIN({q(first.key)}) AS "own" FROM '
                f'{qt("silver", first.view)} GROUP BY {q(first.picks[mid])}) AS "v" ON '
                f'"v"."own" = "f".{q(first.key)} WHERE "f".{q(mid)} IS NULL')
        also = f', {q(kept)} = "s"."own"' if kept != first.key else ""
        out.append({"table": f"gold.{g.name}", "match": mid, "old_key": first.key, "fill": finalize(
            f'MERGE INTO {qt("gold", g.name)} AS "t" USING ({rows}) AS "s" ON "t".{q(g.sk)} = '
            f'"s"."sk" WHEN MATCHED THEN UPDATE SET {q(mid)} = "s"."mid"{also}', d.target) + ";"})
    return out


# ---------------------------------------------------------------- help with matching (step 2)
def _norm(v: Any, punctuation: bool) -> str:
    text = "" if v is None else str(v).strip().upper()
    if punctuation:
        text = "".join(ch for ch in text if ch not in PUNCTUATION)
    return text


def _values(samples: dict, key: str, column: str) -> list:
    t = samples.get(key)
    if t is None:
        return []
    at = next((i for i, c in enumerate(t.columns) if c.lower() == column.lower()), None)
    return [] if at is None else [r[at] if at < len(r) else None for r in t.rows]


def thing(name: str) -> str:
    """customer for Clients, tblCustomer, dim_customer_master."""
    words = [w for w in standardize_table(name).split("_")
             if w not in ("dim", "tbl", "table", "master", "mst", "data", "list", "header")]
    last = words[-1] if words else standardize_table(name)
    for group in SAME_THING:
        if last in group and len(words) <= 1:
            return group[0]
    return "_".join(words) or name


def _tables(p: Project) -> list[tuple[str, Any]]:
    """(key, table) of the dimensions, in source order."""
    sugg = {s.key: s for s in (p.suggestions.tables if p.suggestions else [])}
    out = []
    for t in p.schema_.tables:
        k = table_key(t.source, t.schema_name, t.name)
        s = sugg.get(k)
        kind = p.kind_overrides.get(k) or (s.kind if s else "unknown")
        if getattr(kind, "value", kind) in ("dimension", "lookup") and not (s and s.history_of):
            out.append((k, t))
    return out


def _key_of(p: Project, k: str, t) -> str | None:
    s = next((x for x in (p.suggestions.tables if p.suggestions else []) if x.key == k), None)
    keys = (s.natural_key if s else []) or [c.name for c in t.columns if c.is_primary_key]
    return keys[0] if len(keys) == 1 else None


def _rank(name: str) -> int:
    words = standardize(name).split("_")
    return next((i for i, w in enumerate(RECOGNIZE) if w in words), len(RECOGNIZE))


def candidates(p: Project, a: tuple[str, Any], b: tuple[str, Any], samples: dict,
               punctuation: bool = False) -> list[dict]:
    """Column pairs that may recognize the same record in two tables, best first."""
    (ka, ta), (kb, tb) = a, b
    keys = (_key_of(p, ka, ta), _key_of(p, kb, tb))
    out = []
    for ca in ta.columns:
        for cb in tb.columns:
            x, y = canonical(ca.data_type), canonical(cb.data_type)
            if x.is_temporal or y.is_temporal or "boolean" in (x.base, y.base) or \
                    "float" in (x.base, y.base) or "decimal" in (x.base, y.base) and \
                    (x.scale or y.scale):
                continue
            la = [n for v in _values(samples, ka, ca.name) if (n := _norm(v, punctuation))]
            lb = [n for v in _values(samples, kb, cb.name) if (n := _norm(v, punctuation))]
            va, vb = set(la), set(lb)
            same_name = standardize(ca.name) == standardize(cb.name)
            sa, sb = _rank(ca.name), _rank(cb.name)
            hit = len(va & vb)
            alike = same_name or (sa == sb < len(RECOGNIZE))
            if va and vb:
                rate = hit / min(len(va), len(vb))
                # A status or a city repeats: it recognizes nothing.
                if not hit or len(va) < 0.7 * len(la) or len(vb) < 0.7 * len(lb) or \
                        not (alike or rate >= 0.5):
                    continue
            elif alike and min(sa, sb) < len(RECOGNIZE):
                rate = None
            else:
                continue
            # 1, 2, 3 in two systems are two counters, not the same customers.
            counter = x.base in ("int", "bigint", "smallint") and \
                y.base in ("int", "bigint", "smallint") and (
                    ca.name == keys[0] or cb.name == keys[1] or min(sa, sb) == len(RECOGNIZE))
            out.append({"columns": [ca.name, cb.name], "rate": rate, "counter": counter,
                        "is_key": (ca.name, cb.name) == keys, "same_name": same_name,
                        "_order": (counter, -(rate if rate is not None else 0.5),
                                   min(sa, sb), not same_name)})
    out.sort(key=lambda c: c.pop("_order"))
    return out[:6]


def _pairs(first, other) -> dict[str, str]:
    """Columns of `other` that mean a differently named column of `first`."""
    have = {standardize(c.name): c.name for c in first.columns}
    mine = {standardize(c.name) for c in other.columns}
    out: dict[str, str] = {}
    words = {n: _meaning(n) for n in have}
    for c in other.columns:
        n = standardize(c.name)
        if n in have:
            continue
        hits = [o for o, m in words.items() if m and m == _meaning(n) and o not in mine]
        if len(hits) == 1 and have[hits[0]] not in out.values():
            out[c.name] = have[hits[0]]
    return out


MEANINGS = [("email", {"email", "mail"}), ("phone", {"phone", "telephone", "tel"}),
            ("postal", {"zip", "postal", "postcode", "zipcode"}), ("city", {"city", "town"}),
            ("state", {"state", "province", "region"}), ("country", {"country"}),
            ("status", {"status"}), ("tax", {"tax", "vat"})]


def _meaning(name: str) -> str:
    words = set(name.split("_"))
    for meaning, some in MEANINGS:
        if words & some:
            return meaning
    # customer_name, client_name, name and full_name all name the record
    if words and "name" in words and not words & {"first", "last", "middle", "contact", "user",
                                                  "file", "legal", "short"}:
        return "name"
    if "address" in words and not words & {"2", "3", "billing", "email"}:
        return "address"
    return ""


def suggest(p: Project, samples: dict) -> list[dict]:
    """Things two or more sources keep, that are not joined yet."""
    done = {m.table.lower() for g in p.shared for m in g.members}
    by_thing: dict[str, dict[str, tuple[str, Any]]] = {}
    for k, t in _tables(p):
        if k not in done:
            by_thing.setdefault(thing(t.name), {}).setdefault(t.source, (k, t))
    out = []
    for name, found in by_thing.items():
        if len(found) < 2 or any(_key_of(p, k, t) is None for k, t in found.values()):
            continue
        tables = list(found.values())
        first = tables[0]
        # One set of columns for the first table that works with every other one. AB-12 and
        # AB12 are tried as the same only when that is what it takes.
        found_with: dict[bool, tuple] = {}
        for loose in (False, True):
            lists = [candidates(p, first, other, samples, loose) for other in tables[1:]]
            best = next((c for c in lists[0] if not c["counter"] and all(any(
                x["columns"][0] == c["columns"][0] for x in more) for more in lists[1:])), None)
            found_with[loose] = (lists, best, (best or {}).get("rate") or 0)
        loose = found_with[True][2] > found_with[False][2]
        lists, best, _ = found_with[loose]
        members = [SharedMember(table=first[0], match=[best["columns"][0]] if best else [])]
        for other, options in zip(tables[1:], lists):
            pick = next((x["columns"][1] for x in options if best and
                         x["columns"][0] == best["columns"][0]), None)
            members.append(SharedMember(table=other[0], match=[pick] if pick else [],
                                        columns=_pairs(first[1], other[1])))
        out.append({"id": "shared_" + re.sub(r"\W+", "_", name), "name": name,
                    "ignore_punctuation": loose, "on": True,
                    "members": [m.model_dump() for m in members]})
    return out


def look(p: Project, samples: dict) -> dict:
    """What step 2 shows: ideas, and for each group how well its sources match."""
    tables = dict(_tables(p))
    groups = []
    for g in p.shared:
        have = [m for m in g.members if m.table.lower() in tables]
        info: dict = {"id": g.id, "members": [], "options": []}
        ids: list[set[str]] = []
        for m in have:
            t = tables[m.table.lower()]
            cols = [[_norm(v, g.ignore_punctuation) for v in _values(samples, m.table.lower(), c)]
                    for c in m.match]
            rows = list(zip(*cols)) if cols and all(cols) else []
            full = ["|".join(r) for r in rows if all(r)]
            ids.append(set(full))
            missing = [i for i in dict.fromkeys(full) if ids[0] and i not in ids[0]]
            info["members"].append({
                "table": m.table.lower(), "source": t.source, "name": t.name,
                "key": _key_of(p, m.table.lower(), t), "columns": [c.name for c in t.columns],
                "rows": len(rows), "blank": len(rows) - len(full),
                "twice": len(full) - len(set(full)),
                "matched": len(ids[-1] & ids[0]) if len(ids) > 1 else None,
                "missing": len(missing) if len(ids) > 1 else 0, "examples": missing[:3]
                if len(ids) > 1 else []})
        for m in have[1:]:
            info["options"].append({"table": m.table.lower(), "candidates": candidates(
                p, (have[0].table.lower(), tables[have[0].table.lower()]),
                (m.table.lower(), tables[m.table.lower()]), samples, g.ignore_punctuation)})
        info["personal"] = _personal(p, g.model_copy(update={"members": [
            m.model_copy(update={"table": m.table.lower()}) for m in g.members]}))
        groups.append(info)
    return {"groups": groups, "ideas": suggest(p, samples),
            "tables": [{"table": k, "source": t.source, "name": t.name,
                        "key": _key_of(p, k, t), "columns": [c.name for c in t.columns]}
                       for k, t in tables.items()]}


def unmatched_things(p: Project) -> list[str]:
    """Names of things in two or more sources that nobody joined or turned down."""
    return [g["name"] for g in suggest(p, {})]
