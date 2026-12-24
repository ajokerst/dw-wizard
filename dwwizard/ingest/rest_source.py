"""Read a live REST API: find the records, work out the paging, make bronze tables.

The HTTP and paging code is in dwwizard/bundle/load_rest.py, which the generated loader ships
as is, so the wizard and the warehouse read an API the same way.

Only GET is used (plus the OAuth token request). The secret is used for the calls and never
kept: what the project stores (`config`) holds names, addresses and paths only.
"""
from __future__ import annotations

import re
import urllib.parse
from typing import Any, Literal, Optional

from pydantic import BaseModel, SecretStr

from ..bundle.load_rest import (ApiError, Client, dig, extract, link_next, pages, records_of)
from ..models import Column, ForeignKey, Schema, Table
from ..naming import standardize, standardize_table
from .json_source import _merge, _scalar_type

__all__ = ["ApiError", "RestAuth", "Probe", "probe", "sample_records"]

PROBE_PAGES = 3
RECORD_KEYS = ("data", "items", "results", "value", "records", "rows", "entries", "content",
               "list", "objects", "elements")
NEXT_FIELDS = (["next"], ["next_url"], ["nextUrl"], ["nextLink"], ["@odata.nextLink"],
               ["next_page_url"], ["next_page"], ["paging", "next"], ["pagination", "next"],
               ["links", "next"], ["_links", "next", "href"], ["meta", "next"],
               ["pagination", "next_url"], ["meta", "next_page_url"])
CURSOR_FIELDS = (["next_cursor"], ["nextCursor"], ["cursor"], ["next_page_token"],
                 ["nextPageToken"], ["continuation_token"], ["continuationToken"],
                 ["meta", "next_cursor"], ["pagination", "next_cursor"],
                 ["response_metadata", "next_cursor"], ["paging", "cursors", "after"],
                 ["paging", "next_cursor"], ["next"], ["next_page"])
CURSOR_PARAMS = {"next_page_token": "page_token", "nextPageToken": "pageToken",
                 "continuation_token": "continuation_token",
                 "continuationToken": "continuationToken", "after": "after",
                 "next_page": "page"}
PAGE_PARAMS = ("page", "page_number", "pageNumber", "pagenumber", "pageIndex")
OFFSET_PARAMS = ("offset", "skip", "$skip", "start")
SIZE_PARAMS = ("limit", "per_page", "page_size", "pageSize", "perPage", "$top", "size", "count",
               "maxResults", "max_results")
MORE_FIELDS = (["has_more"], ["hasMore"], ["more"], ["meta", "has_more"],
               ["pagination", "has_more"])
SECRET_PARAM = re.compile(r"^(x-)?(api[-_]?key|apikey|key|token|access[-_]?token|secret|"
                          r"client[-_]?secret|password|pwd|sig|signature|auth|authorization|"
                          r"subscription[-_]?key)$", re.I)
SINCE_PARAM = re.compile(r"^((updated|modified|changed)[-_]?(since|after|from|min)|since|"
                         r"[a-z_]+_since|modifiedSince|updatedSince)$", re.I)
SINCE_FIELD = re.compile(r"^(last_)?(updated|modified|changed)", re.I)


class RestAuth(BaseModel):
    kind: Literal["none", "api_key_header", "api_key_query", "bearer", "basic",
                  "oauth2"] = "none"
    name: str = ""              # header or query parameter of an API key
    username: str = ""          # basic
    client_id: str = ""         # oauth2
    token_url: str = ""
    scope: str = ""
    secret: Optional[SecretStr] = None      # key, token, password or client secret

    def public(self) -> dict:
        return {k: v for k, v in self.model_dump(exclude={"secret"}).items() if v}

    def value(self) -> str:
        return self.secret.get_secret_value() if self.secret else ""


class Probe(BaseModel):
    url: str                                    # a full address, as pasted
    base_url: str = ""                          # or a base address, with `url` as a path
    name: str = ""                              # table name; default from the path
    source: str = "api"
    auth: RestAuth = RestAuth()
    records: Optional[str] = None               # where the list is; None: find it
    paging: Optional[dict[str, Any]] = None     # None: detect
    since_param: Optional[str] = None           # None: detect; "": none
    since_field: Optional[str] = None


# ---------------------------------------------------------------- the address
def split_url(url: str, base_url: str, auth: RestAuth) -> tuple[str, str, list, RestAuth, list]:
    """(base address, path, query pairs, sign-in, notes). Keys typed into the address are
    moved into the sign-in, so they are never stored as part of a path."""
    url = url.strip()
    if base_url and not re.match(r"[a-z][a-z0-9+.-]*://", url, re.I):
        url = base_url.rstrip("/") + "/" + url.lstrip("/")
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        raise ApiError("That is not a full address. Write it like "
                       "https://api.example.com/orders") from None
    if u.scheme.lower() not in ("http", "https"):
        raise ApiError("Only http and https addresses can be read. Start the address with "
                       "https://")
    if not u.hostname:
        raise ApiError("That is not a full address. Write it like https://api.example.com/orders")
    notes = []
    if u.username or u.password:
        if auth.kind != "none":
            raise ApiError("The address has a user name in it. Take it out and use Sign-in.")
        auth = RestAuth(kind="basic", username=urllib.parse.unquote(u.username or ""),
                        secret=SecretStr(urllib.parse.unquote(u.password or "")))
        notes.append("The user name and password were taken out of the address.")
    query = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    found = [(k, v) for k, v in query if SECRET_PARAM.match(k)]
    if found:
        if auth.kind == "api_key_query" and [k for k, _ in found] == [auth.name or "api_key"]:
            if not auth.value():        # trying the same address again
                auth = auth.model_copy(update={"secret": SecretStr(found[0][1])})
        elif auth.kind != "none" or len(found) > 1:
            raise ApiError(f"The address has a secret in it ({', '.join(k for k, _ in found)}). "
                           "Take it out of the address and use Sign-in.")
        else:
            auth = RestAuth(kind="api_key_query", name=found[0][0], secret=SecretStr(found[0][1]))
        query = [(k, v) for k, v in query if not SECRET_PARAM.match(k)]
        notes.append(f"The key ({found[0][0]}) was taken out of the address. It is not saved.")
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    base = f"{u.scheme.lower()}://{host}{f':{port}' if port else ''}"
    if u.scheme.lower() == "http" and auth.kind != "none" and \
            u.hostname not in ("localhost", "127.0.0.1", "::1"):
        notes.append("This address is http, so the key travels unencrypted. Use https if the "
                     "API has it.")
    return base, u.path.lstrip("/"), query, auth, notes


def _text(query: list) -> str:
    return urllib.parse.urlencode(query, safe="$[]:,")


# ---------------------------------------------------------------- finding the records
def record_lists(data: Any) -> list[list[str]]:
    """Places in the answer that hold a list of records, the likeliest first."""
    if isinstance(data, list):
        return [[]]
    found: list[tuple[tuple, list[str]]] = []

    def look(obj: dict, path: list[str]) -> None:
        for key, val in obj.items():
            if isinstance(val, list) and (not val or isinstance(val[0], dict)):
                named = key.lower() in RECORD_KEYS
                if val or named:
                    found.append(((not named, len(path), -len(val)), path + [key]))
            elif isinstance(val, dict) and len(path) < 2:
                look(val, path + [key])

    if isinstance(data, dict):
        look(data, [])
    return [p for _, p in sorted(found, key=lambda x: x[0])]


def pick_records(data: Any, choices: list[list[str]]) -> list[str]:
    if isinstance(data, list) or not choices:
        return []
    best = choices[0]
    scalars = [k for k, v in data.items() if not isinstance(v, (dict, list))]
    # {"id": 7, "lines": [...]} is one record with child rows, not an envelope around lines.
    if len(best) == 1 and best[0].lower() not in RECORD_KEYS and \
            ("id" in data or len(scalars) > 4):
        return []
    return best


def path_text(path: list[str]) -> str:
    return ".".join(path)


def path_of(text: str, data: Any) -> list[str]:
    """'a.b' as keys. A key with a dot in it (@odata.nextLink) is found first."""
    if not text:
        return []
    if isinstance(data, dict):
        if text in data:
            return [text]
        for key, val in data.items():
            if text.startswith(key + "."):
                return [key] + path_of(text[len(key) + 1:], val)
    return text.split(".")


# ---------------------------------------------------------------- paging
def detect_paging(data: Any, headers: Any, query: list, records: list) -> tuple[dict, list]:
    """(paging, notes). The query pairs the pager sets itself are named in the result."""
    q = dict(query)
    size_param = next((p for p in SIZE_PARAMS if p in q and q[p].isdigit()), "")
    size = int(q[size_param]) if size_param else 0
    out: dict = {"kind": "none"}
    if size_param:
        out |= {"size_param": size_param, "size": size}
    more = next((f for f in MORE_FIELDS if isinstance(dig(data, f), bool)), None)
    if more:
        out["more_field"] = more
    body = data if isinstance(data, dict) else {}
    if link_next(headers.get("Link", "")):
        return out | {"kind": "link_header"}, []
    for field in NEXT_FIELDS:
        value = dig(body, field)
        if isinstance(value, str) and re.match(r"(https?://|/|\?)", value):
            return out | {"kind": "next_url", "next_field": field}, []
    page = next((p for p in PAGE_PARAMS if p in q), "")
    offset = next((p for p in OFFSET_PARAMS if p in q and q[p].isdigit()), "")
    if page:
        return out | {"kind": "page", "page_param": page,
                      "start": int(q[page]) if q[page].isdigit() else 1}, []
    if offset:
        return out | {"kind": "offset", "offset_param": offset, "start": int(q[offset]),
                      "size": size or len(records)}, []
    for field in CURSOR_FIELDS:
        value = dig(body, field)
        if isinstance(value, str) and value and not value.isdigit():
            return out | {"kind": "cursor", "cursor_field": field,
                          "cursor_param": CURSOR_PARAMS.get(field[-1], "cursor")}, []
    totals = (["total_pages"], ["totalPages"], ["meta", "total_pages"],
              ["pagination", "total_pages"], ["meta", "last_page"], ["last_page"])
    if any(isinstance(dig(body, f), int) and dig(body, f) > 1 for f in totals):
        return out | {"kind": "page", "page_param": "page", "start": 1}, \
            ["Pages were guessed from the page count: check that 'page' is the right name."]
    if "offset" in body and ("limit" in body or "total" in body):
        return out | {"kind": "offset", "offset_param": "offset", "start": 0,
                      "size": size or len(records)}, []
    total = next((body[k] for k in ("total", "total_count", "totalCount", "@odata.count", "count")
                  if isinstance(body.get(k), int)), 0)
    if more and dig(body, more) and records and isinstance(records[-1], dict) \
            and "id" in records[-1]:
        return out | {"kind": "cursor", "cursor_field": ["@last", "id"],
                      "cursor_param": "starting_after"}, \
            ["Guessed that the next page starts after the last id (starting_after). Check it."]
    if (more and dig(body, more)) or total > len(records):
        return out, ["There is more data than one page, but the paging was not recognised. "
                     "Choose it below."]
    return out, []


def full_paging(paging: dict, data: Any) -> dict:
    """The user's correction, with field names as lists and every needed setting present."""
    out = {k: v for k, v in paging.items() if v not in (None, "", [])}
    for key in ("next_field", "cursor_field", "more_field"):
        if isinstance(out.get(key), str):
            text = out[key]
            out[key] = ["@last"] + text[6:].split(".") if text.startswith("@last.") \
                else path_of(text, data)
    for key in ("size", "start"):
        if key in out:
            out[key] = int(out[key])
    kind = out.setdefault("kind", "none")
    need = {"next_url": "next_field", "cursor": "cursor_field", "page": "page_param",
            "offset": "offset_param"}
    if kind in need and not out.get(need[kind]):
        raise ApiError(f"Paging '{kind}' needs: {need[kind].replace('_', ' ')}.")
    if kind == "cursor":
        out.setdefault("cursor_param", "cursor")
    return out


# ---------------------------------------------------------------- tables
def tables_of(name: str, records: list) -> list[dict]:
    """Bronze tables and where each column sits in a record. Parents come before children."""
    specs: dict[str, dict] = {}

    def walk(table: str, record: Any, prefix: list[str]) -> None:
        spec = specs[table]
        if not isinstance(record, dict):
            column(spec, "value", [], record)
            return
        for key, val in record.items():
            path = prefix + [key]
            if isinstance(val, dict):
                walk(table, val, path)
            elif isinstance(val, list):
                child = f"{table}_{standardize_table(key)}"
                if child not in specs:
                    specs[child] = {"name": child, "parent": table, "array": path, "paths": {},
                                    "types": {}, "sizes": {}, "nulls": set()}
                for item in val:
                    walk(child, item, [])
            else:
                column(spec, standardize("_".join(path)), path, val)

    def column(spec: dict, col: str, path: list, val: Any) -> None:
        spec["paths"].setdefault(col, path)
        if val is None:
            spec["types"].setdefault(col, None)
            spec["nulls"].add(col)
            return
        kind = _scalar_type(val)
        if kind == "bigint" and abs(val) >= 2 ** 63:
            kind = "decimal"
        spec["types"][col] = _merge(spec["types"].get(col), kind)
        spec["sizes"][col] = max(spec["sizes"].get(col, 0), len(str(val)))

    specs[name] = {"name": name, "parent": None, "array": [], "paths": {}, "types": {},
                   "sizes": {}, "nulls": set()}
    for record in records:
        walk(name, record, [])
    parents = {s["parent"] for s in specs.values() if s["parent"]}
    for spec in specs.values():
        spec["made_id"] = spec["name"] in parents and "id" not in spec["paths"]
        spec["link"] = f"{standardize_table(spec['parent'])}_id" if spec["parent"] else None
    return list(specs.values())


def _type(kind: Optional[str], size: int) -> str:
    if kind and kind != "varchar":
        return kind
    # Web text is unicode, and the next record may be longer than any seen.
    return "nvarchar(255)" if size <= 100 else "nvarchar(4000)" if size <= 2000 else \
        "nvarchar(max)"


def schema_of(source: str, specs: list[dict]) -> tuple[Schema, list[dict]]:
    """The schema for the wizard, and the table mapping the project keeps."""
    by_name = {s["name"]: s for s in specs}
    ids: dict[str, str] = {}
    tables, mapping, notes = [], [], []
    for spec in specs:
        name = spec["name"]
        cols: list[tuple[str, str, bool]] = []
        if spec["made_id"]:
            cols.append(("id", "bigint", False))
            notes.append(f"{name}: no id in the data, so one is made from the record.")
        if spec["link"]:
            cols.append((spec["link"], ids.get(spec["parent"], "bigint"), False))
        for col in spec["paths"]:
            if col == spec["link"] or (col == "id" and spec["made_id"]):
                continue
            cols.append((col, _type(spec["types"].get(col), spec["sizes"].get(col, 0)),
                         col in spec["nulls"]))
        ids[name] = next((t for c, t, _ in cols if c == "id"), "bigint")
        keys = {"id", f"{standardize_table(name)}_id"}
        columns = []
        for i, (col, typ, nullable) in enumerate(cols, 1):
            fk = ForeignKey(ref_table=spec["parent"], ref_column="id") \
                if col == spec["link"] else None
            columns.append(Column(name=col, data_type=typ, nullable=nullable, foreign_key=fk,
                                  is_primary_key=col in keys and fk is None, ordinal=i))
        if not columns:
            continue
        tables.append(Table(source=source, schema_name="api", name=name, columns=columns))
        mapping.append({
            "name": name, "parent": spec["parent"], "array": spec["array"],
            "link": spec["link"], "made_id": spec["made_id"],
            "columns": {c: p for c, p in spec["paths"].items()
                        if c != spec["link"] and not (c == "id" and spec["made_id"])}})
    kept = {m["name"] for m in mapping}
    mapping = [m for m in mapping if not m["parent"] or m["parent"] in kept
               or by_name[m["parent"]]["paths"]]
    return Schema(tables=tables, notes=notes), mapping


def rows_for(source: str, mapping: list[dict], records: list, limit: int,
             scrub) -> dict[str, dict]:
    """Sample rows for step 5, keyed like every other sample."""
    out = {}
    for spec, (name, rows) in zip(mapping, extract(mapping, records).items()):
        cols = (["id"] if spec["made_id"] else []) + ([spec["link"]] if spec["link"] else [])
        cols += [c for c in spec["columns"] if c not in cols]
        out[f"{source}.api.{name}".lower()] = {
            "columns": cols, "origin": "live",
            "rows": [[scrub(v) if isinstance(v := r.get(c), str) else v for c in cols]
                     for r in rows[:limit]]}
    return out


# ---------------------------------------------------------------- the test call
def probe(req: Probe, rows: int = 100, client: Optional[Client] = None) -> dict:
    """Try one path: at most a few pages. Returns what was found, and the settings to keep."""
    base, path, query, auth, notes = split_url(req.url, req.base_url, req.auth)
    client = client or Client(base, auth.public() | {"kind": auth.kind}, auth.value(),
                              retries=1, timeout=30)
    # The changed-since value in a pasted address is for today only: never keep it.
    since = req.since_param
    if since is None:
        since = next((k for k, _ in query if SINCE_PARAM.match(k)), "")
    query = [(k, v) for k, v in query if k != since]
    text = _text(query)
    data, headers, _ = client.get(f"{base}/{path}" + (f"?{text}" if text else ""))
    choices = record_lists(data)
    records_path = pick_records(data, choices) if req.records is None \
        else path_of(req.records, data)
    records = records_of(data, records_path)
    if req.paging is None:
        paging, more = detect_paging(data, headers, query, records)
        notes += more
    else:
        paging = full_paging(req.paging, data)
    taken = {paging.get(k) for k in ("size_param", "page_param", "offset_param", "cursor_param")}
    kept = _text([(k, v) for k, v in query if k not in taken])
    endpoint = {"path": path + (f"?{kept}" if kept else ""), "records": records_path,
                "paging": paging, "is_list": isinstance(data, list)}
    last = [p for p in path.split("/") if p and not re.fullmatch(r"v\d+|\d+|api", p, re.I)]
    endpoint["name"] = standardize(req.name or (last[-1].split(".")[0] if last else "records"))

    fetched: list = []
    count = asked = first_size = 0
    try:
        for n, (page, _, _) in enumerate(pages(client, endpoint, max_pages=PROBE_PAGES,
                                                partial=True)):
            if n == 0 and paging["kind"] in ("page", "offset", "next_url", "link_header"):
                asked = paging.get("size", 0)
                first_size = len(page)
            fetched += page
            count += 1
    except ApiError as error:
        if count == 0 and not records:
            raise
        fetched = fetched or records
        notes.append(f"Page {count + 1} did not work: {error} Check the paging.")
    if count > 1 and paging.get("size") and first_size < asked:
        paging["size"] = first_size
        notes.append(f"The API sends {first_size} records a page, not {asked}.")
    if not fetched:
        raise ApiError("The answer has no records yet, so the fields cannot be seen. Try an "
                       "address that returns some." if choices or isinstance(data, list)
                       else "No records were found in the answer.")
    schema, mapping = schema_of(req.source, tables_of(endpoint["name"], fetched))
    if not schema.tables:
        raise ApiError("The records have no fields to make columns from.")
    columns = [c.name for c in schema.tables[0].columns]
    field = req.since_field
    if field is None:
        field = next((c for c in columns if SINCE_FIELD.match(c)), "") if since else ""
    endpoint |= {"since_param": since if since and field else "",
                 "since_field": field if since else ""}
    if since and not field:
        notes.append(f"Choose the field that goes with '{since}' to copy only changes.")
    for m in mapping:
        m["endpoint"] = endpoint["name"]
    return {
        "config": {"base_url": base, "auth": auth.public() | {"kind": auth.kind},
                   "endpoints": [endpoint], "tables": mapping},
        "schema": schema.model_dump(),
        "record_choices": [path_text(p) for p in choices]
        + ([""] if isinstance(data, dict) and [] not in choices else []),
        "records": path_text(records_path),
        "paging": {k: (path_text(v) if isinstance(v, list) else v) for k, v in paging.items()},
        "since_param": since, "since_field": field,
        "pages": count, "rows": len(fetched),
        "samples": rows_for(req.source, mapping, fetched, rows, client.scrub),
        "notes": notes,
    }


def sample_records(source: str, config: dict, secret: str, rows: int = 100) -> dict[str, dict]:
    """Step 5: first rows from every saved path."""
    auth = config.get("auth") or {"kind": "none"}
    client = Client(config["base_url"], auth, secret, retries=1)
    out: dict[str, dict] = {}
    for endpoint in config["endpoints"]:
        mapping = [t for t in config["tables"] if t["endpoint"] == endpoint["name"]]
        records: list = []
        for page, _, _ in pages(client, endpoint, max_pages=PROBE_PAGES, partial=True):
            records += page
            if len(records) >= rows:
                break
        out |= rows_for(source, mapping, records[:rows], rows, client.scrub)
    return out
