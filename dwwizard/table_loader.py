"""sources/load_tables.py: copies database tables and files into bronze for everyone who does not
use a pipeline service. The code is bundle/load_tables.py; this module fills in its table list."""
from __future__ import annotations

import pathlib
import pprint

from . import pipelines, rowcounts
from .design import Design
from .project import Project

TEMPLATE = pathlib.Path(__file__).with_name("bundle") / "load_tables.py"
DEMO = pathlib.Path(__file__).with_name("samples") / "logistics_data"
PATH = "sources/load_tables.py"
ENGINE_NAMES = {"sqlserver": "SQL Server", "azuresql": "Azure SQL", "fabric": "Fabric",
                "postgres": "Postgres", "oracle": "Oracle", "mysql": "MySQL",
                "mariadb": "MariaDB", "snowflake": "Snowflake", "duckdb": "DuckDB",
                "file": "files"}


def used(d: Design, p: Project) -> bool:
    """A pipeline copies the sources itself, and a Lakehouse is filled from its workspace."""
    return d.target != "spark" and (p.output.output != "pipeline" or d.target == "duckdb")


def tables(d: Design, p: Project) -> list[dict]:
    if not used(d, p):
        return []
    from .extras import external_sources
    skip = {s.key for s in external_sources(d, p)} if p.output.external_tables else set()
    out = []
    for s in d.silver:
        kind = pipelines.source_kind(p, s)
        if kind in ("rest", "json") or s.key in skip:
            continue
        full = pipelines.empties_bronze(p, s)
        t: dict = {"source": s.source, "schema": s.schema_name, "table": s.table,
                   "bronze": s.bronze_name, "engine": "file", "full": full, "newest": None,
                   "overlap": p.output.copy_overlap_minutes, "stamp": bool(d.load_columns)}
        if kind == "db":
            t["engine"] = pipelines.engine_of(p, s.source)
            if not full:
                column, margin, _ = pipelines.newest_column(p, s)
                t |= {"newest": column or None, "full": not column,
                      "overlap": p.output.copy_overlap_minutes + margin}
        else:
            f = pipelines.file_of(p, s)
            t["file"] = f.get("name") or f"{s.table}.csv"
            t["detail"] = f.get("sheet") or f.get("delimiter") or ","
        t["columns"] = [(n, ct.base) for n, ct, _ in s.bronze_columns]
        # Compared with bronze after the copy. Changed rows only: by key, when there is one.
        t["keys"] = [] if full else rowcounts.key_columns(s) if rowcounts.countable(p, s) else []
        t["count"] = rowcounts.countable(p, s)
        out.append(t)
    return out


def sources(d: Design, p: Project) -> list[dict]:
    """What `warehouse.py setup` asks: one entry per source, with what the project knows."""
    out: dict[str, dict] = {}
    for t in tables(d, p):
        info = p.sources.get(t["source"])
        c = (info.connection or {}) if info else {}
        one = out.setdefault(t["source"], {
            "name": t["source"], "engine": t["engine"], "label": ENGINE_NAMES.get(t["engine"], ""),
            "files": [], "known": {k: c[k] for k in ("server", "database", "port", "username",
                                                     "path", "auth", "warehouse", "role")
                                   if c.get(k)}})
        if t["engine"] == "file":
            one["files"].append(t["file"])
        elif t["engine"] in ("sqlserver", "azuresql", "fabric") and one["known"].get("port"):
            one["known"]["server"] = f"{one['known'].get('server', '')},{one['known'].pop('port')}"
    for one in out.values():
        one["files"] = sorted(set(one["files"]))
    return list(out.values())


def by_hand(d: Design, p: Project) -> list[str]:
    """Bronze tables nothing in the zip fills."""
    if not used(d, p):
        return []
    return [s.bronze_name for s in d.silver if pipelines.source_kind(p, s) == "json"]


def files(d: Design, p: Project) -> dict[str, str]:
    found = tables(d, p)
    if not found:
        return {}
    text = TEMPLATE.read_text(encoding="utf-8")
    old = "TABLES: list = []       # filled in by DW Wizard"
    assert old in text
    out = {PATH: text.replace(old, "TABLES: list = " + pprint.pformat(
        found, width=96, sort_dicts=False), 1)}
    for t in found:             # the demo comes with its rows, so it can be loaded at once
        info = p.sources.get(t["source"])
        rows = DEMO / f"{t['table']}.csv"
        if info and info.kind == "demo" and rows.exists():
            out[f"data/{t['source']}/{t['file']}"] = rows.read_text(encoding="utf-8-sig")
    return out


def settings_example(d: Design, p: Project) -> str:
    out = []
    for s in sources(d, p):
        out += ["", f"# [source.{toml_key(s['name'])}]     # {s['label']}. Without this section "
                    "you fill its bronze tables yourself"]
        if s["engine"] == "file":
            out += [f'# folder = "data/{s["name"]}"     # holds {", ".join(s["files"][:6])}']
        elif s["engine"] == "duckdb":
            out += ['# path = "source.duckdb"']
        else:
            out += ['# server = ""', '# database = ""',
                    *(['# login = "windows"     # windows, entra, sql, service_principal']
                      if s["engine"] in ("sqlserver", "azuresql", "fabric") else []),
                    '# user = ""', f'# password_from = "env:{password_name(s["name"])}"']
    return "\n".join(out) + "\n" if out else ""


def password_name(source: str) -> str:
    return "DW_SOURCE_" + "".join(c if c.isalnum() else "_" for c in source).upper()


def toml_key(name: str) -> str:
    return name if name.replace("_", "").replace("-", "").isalnum() and name.isascii() \
        else '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
