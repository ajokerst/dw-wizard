"""REST API sources in the outputs: ADF / Fabric copies, and the Python loader.

A Copy activity is written only where it can do the job right (checked against Microsoft Learn,
"Copy data from a REST endpoint" and "Schema mapping in copy activity"). Everything else is
left to sources/load_<source>.py, and the zip says so.
"""
from __future__ import annotations

import pathlib
import pprint
import re
import urllib.parse

from .design import Design, STable
from .project import Project

TEMPLATE = pathlib.Path(__file__).with_name("bundle") / "load_rest.py"
SECRET_WORD = {"api_key_header": "API_KEY", "api_key_query": "API_KEY", "bearer": "TOKEN",
               "basic": "PASSWORD", "oauth2": "CLIENT_SECRET"}


def config_of(p: Project, source: str) -> dict | None:
    info = p.sources.get(source)
    return info.rest if info and info.kind == "rest" else None


def env_name(source: str, auth: dict) -> str:
    word = SECRET_WORD.get(auth.get("kind", "none"))
    return f"DW_{re.sub(r'[^A-Za-z0-9]', '_', source).upper()}_{word}" if word else ""


def _spec(config: dict, table: str) -> tuple[dict, dict] | None:
    spec = next((t for t in config["tables"] if t["name"].lower() == table.lower()), None)
    if spec is None:
        return None
    return spec, next(e for e in config["endpoints"] if e["name"] == spec["endpoint"])


def cannot_copy(p: Project, s: STable) -> str:
    """Why a Copy activity cannot load this table. Empty: it can."""
    config = config_of(p, s.source)
    found = _spec(config, s.table) if config else None
    if not found:
        return "the API settings for this table are not in the project (add the API again)"
    spec, endpoint = found
    paging = endpoint["paging"]
    if config["auth"].get("kind") == "api_key_query":
        return "a key in the address cannot be kept secret by a REST connection"
    if spec["made_id"]:
        return "its records have no id, and a copy cannot make one for the child rows"
    if spec["parent"]:
        if endpoint["records"] or endpoint.get("is_list"):
            return ("it is a list inside each record, and a copy can only unfold one list "
                    "per answer")
        parent = _spec(config, spec["parent"])[0]
        if parent["parent"]:
            return "it is a list inside a list, which a copy cannot unfold"
    if paging["kind"] != "none" and endpoint.get("is_list"):
        return "a copy cannot page through an answer that is a plain list"
    if paging["kind"] == "cursor" and paging["cursor_field"][0] == "@last":
        return "a copy cannot use the last record's id as the next cursor"
    if paging["kind"] == "offset" and not paging.get("size"):
        return "the page size is not known"
    return ""


def skipped(d: Design, p: Project) -> list[tuple[STable, str]]:
    out = []
    for s in d.silver:
        info = p.sources.get(s.source)
        if info and info.kind == "rest" and (why := cannot_copy(p, s)):
            out.append((s, why))
    return out


# ---------------------------------------------------------------- ADF / Fabric
def linked(config: dict | None, sv, source: str, slug: str) -> dict:
    """typeProperties of the RestService linked service. Addresses and names come from the
    environment's settings, secrets from its Key Vault."""
    config = config or {"base_url": "", "auth": {"kind": "none"}}
    auth = config["auth"]
    kind = auth.get("kind", "none")

    def value(what: str, hint: str, known: str, **more) -> str:
        return sv.value(f"src_{slug}_{what}", f"{source}: {hint}", suggest=known, **more)

    def secret(what: str, hint: str) -> dict:
        return sv.secret(f"src_{slug}_{what.replace('-', '_')}_secret",
                         f"{source}: Key Vault secret that holds the {hint}",
                         f"{source}-{what}".replace("_", "-"))
    out: dict = {"url": value("url", "API base URL", config["base_url"], kind="url"),
                 "enableServerCertificateValidation": True, "authenticationType": "Anonymous"}
    if kind == "api_key_header":
        out["authHeaders"] = {auth.get("name") or "X-API-Key": secret("api-key", "API key")}
    elif kind == "bearer":
        out["authHeaders"] = {"Authorization": secret("bearer", "text 'Bearer <token>'")}
    elif kind == "basic":
        out |= {"authenticationType": "Basic",
                "userName": value("user", "user name", auth.get("username", "")),
                "password": secret("password", "password")}
    elif kind == "oauth2":
        out |= {"authenticationType": "OAuth2ClientCredential",
                "clientId": value("client_id", "client ID", auth.get("client_id", "")),
                "clientSecret": secret("client-secret", "client secret"),
                "tokenEndpoint": value("token_url", "token address", auth.get("token_url", ""),
                                       kind="url"),
                **({"scope": value("scope", "scope", auth["scope"])} if auth.get("scope") else {})}
    return out


def json_path(keys: list[str], root: str = "$") -> str:
    return root + "".join("['" + k.replace("'", "\\'") + "']" for k in keys)


def _dotted(keys: list[str]) -> str:
    """$.a.b as in the pagination examples; brackets only for unusual names."""
    if all(re.fullmatch(r"[A-Za-z_]\w*", k) for k in keys):
        return ".".join(["$", *keys])
    return json_path(keys)


def pagination(endpoint: dict) -> tuple[dict, str]:
    """(paginationRules, what to add to the relative address)."""
    paging = endpoint["paging"]
    kind = paging["kind"]
    size = paging.get("size_param")
    extra = [f"{size}={paging['size']}"] if size and paging.get("size") else []
    rules: dict = {}
    if kind == "next_url":
        rules["AbsoluteUrl"] = _dotted(paging["next_field"])
    elif kind == "link_header":
        rules["supportRFC5988"] = "true"
    elif kind == "cursor":
        rules[f"QueryParameters.{paging['cursor_param']}"] = _dotted(paging["cursor_field"])
    elif kind in ("page", "offset"):
        word = "{page}" if kind == "page" else "{offset}"
        param = paging["page_param" if kind == "page" else "offset_param"]
        step = 1 if kind == "page" else paging["size"]
        first = paging.get("start", 1 if kind == "page" else 0)
        extra.append(f"{param}={word}")
        rules[f"AbsoluteUrl.{word}"] = f"RANGE:{first}::{step}"
        rules[f"EndCondition:{_dotted(endpoint['records'])}"] = "Empty"
    if paging.get("more_field") and kind != "none":
        rules[f"EndCondition:{_dotted(paging['more_field'])}"] = "Const:false"
    return rules, "&".join(extra)


def translator(spec: dict, endpoint: dict, config: dict, columns: list[str]) -> dict:
    """Bronze column from JSON path. Inside the collection reference a path has no $."""
    records = endpoint["records"]
    collection = records
    if spec["parent"]:
        collection = spec["array"]
    mappings = []
    for column in columns:
        if column == spec["link"]:
            parent = _spec(config, spec["parent"])[0]
            path = json_path(parent["columns"]["id"])
        elif column in spec["columns"]:
            keys = spec["columns"][column]
            path = json_path(keys, "" if collection else "$")
        else:
            continue
        mappings.append({"source": {"path": path}, "sink": {"name": column}})
    out: dict = {"type": "TabularTranslator", "mappings": mappings}
    if collection:
        out["collectionReference"] = json_path(collection)
    return out


def land(sv, s: STable) -> list[dict]:
    """The activities for one API table: a Copy, with a Lookup first for changes only."""
    from .pipelines import NO_DELETES, empties_bronze, expr, after, newest_lookup

    p = sv.p
    if cannot_copy(p, s):
        return []
    config = config_of(p, s.source)
    spec, endpoint = _spec(config, s.table)
    rules, extra = pagination(endpoint)
    url = endpoint["path"]
    if extra:
        url += ("&" if "?" in url else "?") + extra
    columns = [name for name, _, _ in s.bronze_columns]
    note = f"API path /{endpoint['path']}"
    auth = config["auth"].get("kind", "none")
    if sv.fabric:
        note += f". Create a REST connection to {config['base_url']} (sign-in: {auth})"
        if auth in ("api_key_header", "bearer"):
            note += (". If your connection type cannot send a secret header, run "
                     "sources/load_*.py instead")
    before: list[dict] = []
    full_chosen = s.source in p.extracts and s.extract == "full"
    since = endpoint.get("since_param")
    incremental = bool(since and not full_chosen and not spec["parent"]
                       and endpoint.get("since_field") in columns)
    params: dict = {}
    relative: str | dict = url
    empty = empties_bronze(p, s)
    if incremental and sv.d.target != "spark" and _is_time(s, endpoint["since_field"]):
        before = [newest_lookup(sv, s, endpoint["since_field"], p.output.copy_overlap_minutes)]
        value = (f"if(empty(pipeline().parameters.reload_from), activity('{before[0]['name']}')"
                 ".output.firstRow.since_value, pipeline().parameters.reload_from)")
        quoted = url.replace("'", "''")
        joiner = "&" if "?" in url else "?"
        name = urllib.parse.quote(since, safe="$")
        # An empty bronze gives year 0001: leave the parameter out and ask for everything.
        params = {"url": f"@if(startsWith({value}, '0001'), '{quoted}', "
                         f"concat('{quoted}{joiner}{name}=', {value}))"}
        relative = expr("@param.url")
        empty = False
        note += f". Asks only for rows changed since the newest {endpoint['since_field']}. " \
                f"{NO_DELETES}"
    elif incremental:
        empty = True
        note += ". Full copy: the newest value cannot be read here"
    if p.output.load_columns:
        note += ". The load columns (dw_*) stay empty for API tables"
    source: dict = {"type": "RestSource", "requestMethod": "GET"}
    if rules:
        source["paginationRules"] = rules
    ds = sv.dataset(f"ds_src_{s.bronze_name}", "RestResource",
                    {"relativeUrl": relative, "requestMethod": "GET"}, f"ls_src_{s.source}",
                    params or None)
    return before + [sv.copy(sv.unique(f"Copy {s.bronze_name}"), source, ds,
                             sv.sink(s.bronze_name, empty), sv.bronze(s.bronze_name),
                             after(*[a["name"] for a in before]), note=note,
                             extra={"translator": translator(spec, endpoint, config, columns)})]


def _is_time(s: STable, column: str) -> bool:
    return any(n == column and t.base in ("date", "datetime") for n, t, _ in s.bronze_columns)


# ---------------------------------------------------------------- the loader
def loader_config(d: Design, p: Project, source: str, only: list[str] | None) -> dict | None:
    config = config_of(p, source)
    if not config:
        return None
    mine = {s.table.lower(): s for s in d.silver if s.source == source}
    endpoints = []
    for endpoint in config["endpoints"]:
        tables = []
        for t in config["tables"]:
            s = mine.get(t["name"].lower())
            if t["endpoint"] != endpoint["name"] or s is None:
                continue
            types = {n: c.base for n, c, _ in s.bronze_columns}
            tables.append({**{k: t[k] for k in ("name", "parent", "array", "link", "made_id",
                                                "columns")},
                           "bronze": s.bronze_name, "types": types})
        # Children of a table that was left out have nothing to hang from.
        root = next((t for t in tables if not t["parent"]), None)
        if root is None:
            continue
        full = p.extracts.get(source) == "full"
        since = None
        if endpoint.get("since_param") and endpoint.get("since_field") in root["types"]:
            since = {"param": endpoint["since_param"], "table": root["bronze"],
                     "column": endpoint["since_field"]}
        elif p.extracts.get(source) != "changes":
            full = True         # no filter, so every run reads everything
        # A loader that only adds what a pipeline copy cannot (child rows) reads everything:
        # the newest row in bronze is the pipeline's, so it says nothing about the children.
        if only and root["name"] not in only:
            full, since = True, None
        endpoints.append({**{k: endpoint[k] for k in ("name", "path", "records", "paging")},
                          "full": full, "since": since, "all_tables": tables})
    if not endpoints:
        return None
    return {"base_url": config["base_url"], "auth": config["auth"],
            "env": env_name(source, config["auth"]), "target": d.target,
            "stamp": bool(d.load_columns), "overlap_minutes": p.output.copy_overlap_minutes,
            "only": only or [], "endpoints": endpoints}


def file_name(source: str) -> str:
    return f"sources/load_{re.sub(r'[^A-Za-z0-9_]', '_', source).lower()}.py"


def files(d: Design, p: Project) -> dict[str, str]:
    """sources/load_<name>.py. For pipelines, only when a copy cannot load something."""
    if d.target == "spark":
        return {}
    pipeline = p.output.output == "pipeline" and d.target != "duckdb"
    missed = skipped(d, p) if pipeline else []
    out = {}
    for source in sorted({s.source for s in d.silver if config_of(p, s.source)}):
        only = [s.table for s, _ in missed if s.source == source]
        if pipeline and not only:
            continue
        config = loader_config(d, p, source, only if pipeline else None)
        if config:
            text = TEMPLATE.read_text(encoding="utf-8")
            body = pprint.pformat(config, width=96, sort_dicts=False)
            out[file_name(source)] = text.replace(
                "CONFIG = None       # filled in by DW Wizard", f"CONFIG = {body}", 1)
    return out


def readme_lines(d: Design, p: Project, bundle: dict[str, str]) -> list[str]:
    sources = sorted({s.source for s in d.silver if config_of(p, s.source)})
    if not sources:
        return []
    lines = ["", "## API sources", ""]
    if d.target == "spark":
        lines += ["No loader is written for a Lakehouse: land these tables with a notebook or "
                  "the pipeline."]
    pipeline = p.output.output == "pipeline" and d.target != "duckdb"
    for source in sources:
        config = config_of(p, source)
        variable = env_name(source, config["auth"])
        if file_name(source) in bundle:
            lines += [f"- `{source}`: `python warehouse.py run --env dev {file_name(source)}`"
                      + (f" (set `{variable}` first)" if variable else "")]
    if not pipeline and any(k.startswith("sources/load_") for k in bundle):
        lines += ["", "`python warehouse.py load` runs these first, so the daily schedule keeps "
                      "them fresh."]
    if pipeline:
        missed = skipped(d, p)
        if missed:
            lines += ["", "**The pipeline does not load these tables.** Run the loader above "
                          "before each pipeline run (for example from the same scheduler):", ""]
            lines += [f"- `bronze.{s.bronze_name}`: {why}" for s, why in missed]
        lines += ["", "Check each REST copy once after import (paging and column mapping)."]
    return lines
