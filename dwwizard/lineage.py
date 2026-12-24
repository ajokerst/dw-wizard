"""Where every column comes from: source -> bronze -> silver -> gold.

`lineage()` turns the design into tables and column links. `lineage_html()` puts them in one
self-contained page (no internet needed), used by the wizard and shipped as docs/lineage.html.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .design import Design
from .project import Project
from .sqlgen import DATE_COLUMNS, describe_rule, history_columns

PAGE = Path(__file__).resolve().parent / "lineage.html"
_QUOTED = re.compile(r'"(\w+)"\."([^"]+)"')
MADE = {"sk": "made by the warehouse", "scd_from": "set when a version starts",
        "scd_to": "set when a version ends", "scd_current": "marks today's version",
        "audit": "number of the load", "durable": "same for every version of a member"}


def lineage(d: Design, p: Project) -> dict:
    tables: list[dict] = []
    links: dict[tuple[str, str, str, str], str] = {}

    def table(tid: str, layer: str, name: str, kind: str, cols: list[tuple[str, str, str]],
              note: str = "") -> None:
        tables.append({"id": tid, "layer": layer, "name": name, "kind": kind, "note": note,
                       "columns": [{"name": n, "type": t, "how": h} for n, t, h in cols]})

    def link(a: str, ac: str, b: str, bc: str, how: str = "") -> None:
        links.setdefault((a, ac, b, bc), how)

    types = {(t.full_name.lower(), c.name): c.source_type or c.data_type
             for t in p.schema_.tables for c in t.columns}
    rules: dict[str, list] = {}
    for r in p.rules:
        if r.enabled:
            rules.setdefault(r.table, []).append(r)
    silver = {s.name: s for s in d.views}
    for s in d.silver:
        src, brz, sil = f"source:{s.key}", f"bronze:{s.bronze_name}", f"silver:{s.name}"
        table(src, "source", f"{s.schema_name}.{s.table}", s.source,
              [(n, types.get((s.key, n), str(t)), "") for n, t, _ in s.bronze_columns])
        table(brz, "bronze", s.bronze_name, "landing table",
              [(n, str(t), "") for n, t, _ in s.bronze_columns],
              "As the source sent it" + ("; each load is a full copy" if s.extract == "full"
                                         else "; each load adds changed rows"))
        mine = rules.get(s.key, [])
        by_id = {r.id: r for r in mine}
        lower = {n.lower(): n for n, _, _ in s.bronze_columns}
        from_silver = {c.name.lower(): c for c in s.columns}
        cols = []
        for n, _, _ in s.bronze_columns:
            link(src, n, brz, n)
        for c in s.columns:
            how = []
            inputs: list[str] = []
            if c.fold:
                alias, col = c.fold
                view = next(v for a, v, _, _ in s.folds if a == alias)
                fk = next(f for a, _, f, _ in s.folds if a == alias)
                link(f"silver:{view}", col, sil, c.name, f"copied from {view}")
                own = from_silver.get(fk.lower())
                if own and own.bronze:
                    link(brz, own.bronze, sil, c.name, f"finds the {view} row")
                how.append(f"copied from {view}")
            elif c.match:
                inputs += [*c.match.parts, c.match.key]
                how.append("ID shared between sources")
            elif c.bronze or c.expr_of:
                inputs.append(c.bronze or c.expr_of)
                if c.bronze in s.casts:
                    how.append(f"converted to {s.casts[c.bronze]}")
                if c.expr:
                    how.append("readable text")
            for r in mine:
                target = r.id == c.rule_id or (c.bronze and r.column == c.bronze and
                                               r.kind != "filter" and not r.output)
                if not target:
                    continue
                how.append(describe_rule(r))
            r = by_id.get(c.rule_id or "")
            if r:
                for name in [r.column, *(v.column for v in (r.left, r.right) if v), *r.columns]:
                    hit = lower.get((name or "").lower())
                    made = from_silver.get((name or "").lower())
                    if hit:
                        inputs.append(hit)
                    elif made and made.name != c.name:
                        link(sil, made.name, sil, c.name, describe_rule(r))
            for b in dict.fromkeys(inputs):
                link(brz, b, sil, c.name, "; ".join(how))
            cols.append((c.name, str(c.ctype), "; ".join(how)))
        filters = [describe_rule(r) for r in mine if r.kind == "filter"]
        table(sil, "silver", s.name, "view", cols, ". ".join(
            (["One row per " + ", ".join(s.natural_key) + (f", newest by {s.order_by}"
             if s.order_by else "")] if s.dedupe else []) + filters))

    for s in d.shared:
        sil, mid = f"silver:{s.name}", s.natural_key[0]
        for m in s.members:
            for n, col in m.picks.items():
                link(f"silver:{m.view}", col, sil, n, "recognizes the record" if n == mid else
                     f"first source with a value: {s.members[0].view}")
        table(sil, "silver", s.name, "view", [
            (c.name, str(c.ctype), "the same in every source" if c.name == mid else "")
            for c in s.columns], f"One row per {s.name} across {s.source}")

    if d.date_dim:
        table("gold:dim_date", "dimension", "dim_date", "calendar",
              [(n, str(t), "calendar") for n, t, _ in DATE_COLUMNS], "Filled by script")
    for g in d.gold:
        gid = f"gold:{g.name}"
        views = {"s": g.silver} | {j.alias: j.silver for j in g.joins}
        sums = {out: (j.silver, col) for j in g.joins for col, out in j.sums if j.alias == "l"}
        counts = {j.count_as: j for j in g.joins if j.count_as}
        labels = dict(g.junk_cols)
        by_key = {lk.key_col: lk for lk in g.links}
        date_of = {key: col for col, key in g.date_keys}
        cols = []
        for c in g.columns:
            how = MADE.get(c.role, "")
            if c.name in by_key:
                lk = by_key[c.name]
                for col, _ in lk.pairs or [(lk.silver_col, lk.dim_nk)]:
                    link(f"silver:{lk.src_silver or views.get(lk.src, g.silver)}", col, gid,
                         c.name, f"looked up in {lk.dim}")
                link(f"gold:{lk.dim}", lk.dim_sk, gid, c.name, "key")
                how = f"key of {lk.dim}" + (" on the fact's date" if lk.dim_history else "")
            elif c.role == "date_key":
                alias, col = g.date_src.get(c.name, ("s", ""))
                if alias in views and silver[views[alias]].col(col):
                    link(f"silver:{views[alias]}", col, gid, c.name, "date as yyyymmdd")
                if d.date_dim:
                    link("gold:dim_date", "date_key", gid, c.name, "key")
                how = f"key of dim_date for {date_of.get(c.name, col)}"
            elif c.role == "durable" and c.silver in by_key:
                lk = by_key[c.silver]
                link(f"gold:{lk.dim}", (d.gold_by_name(lk.dim).durable_key or lk.dim_sk), gid,
                     c.name, "durable key")
            elif c.role == "deleted":
                for n in g.natural_key:
                    link(f"silver:{g.silver}", n, gid, c.name, "still in the source?")
                how = "true once the member has left the source"
            elif c.role == "durable" and g.is_dim:
                for n in g.natural_key:
                    link(gid, n, gid, c.name, "one number per member")
            elif c.name in sums:
                view, col = sums[c.name]
                link(f"silver:{view}", col, gid, c.name, "summed")
                how = f"summed from {view}"
            elif c.name in counts:
                j = counts[c.name]
                for a, _ in j.on:
                    link(f"silver:{j.silver}", a, gid, c.name, "counted")
                how = f"rows counted in {j.silver}"
            elif c.expr:
                for alias, col in _QUOTED.findall(c.expr):
                    view = views.get(alias)
                    if view and silver[view].col(col):
                        link(f"silver:{view}", col, gid, c.name, "calculated")
                    elif view:
                        j = next((x for x in g.joins if x.alias == alias), None)
                        for a, out in (j.sums if j else []):
                            if out == col:
                                link(f"silver:{view}", a, gid, c.name, "calculated")
                        if j and j.count_as == col:
                            for a, _ in j.on:
                                link(f"silver:{view}", a, gid, c.name, "rows counted")
                how = how or ("load date" if "__TODAY" in c.expr else "calculated")
            elif c.silver and views.get(c.src):
                link(f"silver:{views[c.src]}", c.silver, gid, c.name)
            elif c.name in labels:
                link(f"silver:{g.silver}", labels[c.name], gid, c.name)
            if c.role in ("previous", "current"):
                how = "value before the last change" if c.role == "previous" else "today's value"
            cols.append((c.name, str(c.ctype), how))
        if g.outrigger and g.mini:
            mini = d.gold_by_name(g.mini)
            link(f"gold:{g.mini}", mini.sk, gid, g.outrigger, "key")
        table(gid, "dimension" if g.is_dim else "fact", g.name,
              g.kind + (f", history type {g.scd_label or g.scd_type}" if g.is_dim else ""), cols,
              f"One row per {', '.join(g.grain or g.natural_key)}"
              if (g.grain or g.natural_key) else "")
        if g.history:
            hid = f"gold:{g.history}"
            table(hid, "dimension", g.history, "history",
                  [(n, str(t), "") for n, t, _ in history_columns(d, g)], "Every version")
            for n, _, _ in history_columns(d, g):
                if any(c.name == n for c in g.columns):
                    link(gid, n, hid, n)
                elif silver[g.silver].col(n):
                    link(f"silver:{g.silver}", n, hid, n)
    have = {t["id"]: {c["name"] for c in t["columns"]} for t in tables}
    out = [{"from": [a, ac], "to": [b, bc], "how": how} for (a, ac, b, bc), how in links.items()
           if ac in have.get(a, ()) and bc in have.get(b, ())]
    return {"name": p.name, "tables": tables, "links": out}


def lineage_html(d: Design, p: Project, theme: str = "auto") -> str:
    data = json.dumps(lineage(d, p), separators=(",", ":")).replace("<", "\\u003c")
    page = PAGE.read_text(encoding="utf-8")
    return page.replace("__THEME__", theme if theme in ("light", "dark") else "auto", 1) \
        .replace("__DATA__", data, 1)
