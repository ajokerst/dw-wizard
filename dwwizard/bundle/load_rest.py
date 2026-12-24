#!/usr/bin/env python3
"""Load a REST API into bronze. GET only.

    python warehouse.py run --env dev sources/<this file>        with failure alerts
    python sources/<this file> --env dev [table ...]             on its own

Secrets come from environment variables (named under "env" in CONFIG below). They are never
stored or printed. It reads every page first and only then writes, one endpoint per
transaction. An empty or failed answer never empties bronze. It ends with code 1 on any
failure. Busy answers (429) and server errors (5xx) are tried again with a growing wait.

The warehouse is the one in settings/<env>.toml. Without --env: DW_WAREHOUSE (an ODBC string
for SQL Server and Fabric, a file path for DuckDB).

Standard library only, plus duckdb or pyodbc for the warehouse. DW Wizard itself uses the
same code to try an API, so what you saw there is what runs here.
"""
from __future__ import annotations

import base64
import datetime as dt
import decimal
import gzip
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

CONFIG = None       # filled in by DW Wizard

MAX_BYTES = 50 * 1024 * 1024
MAX_PAGES = 100_000
RETRY = (429, 500, 502, 503, 504)


class ApiError(Exception):
    """A message that is safe to show: no key, no password, no response body."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):    # followed by hand, see Client.get
        return None


def _parts(url: str):
    u = urllib.parse.urlsplit(url)
    if u.scheme.lower() not in ("http", "https"):
        raise ApiError("Only http and https addresses can be read.")
    if not u.hostname:
        raise ApiError("That is not a full address. Write it like https://api.example.com/orders")
    try:
        port = u.port
    except ValueError:
        raise ApiError("The port in the address is not a number.") from None
    return u.scheme.lower(), u.hostname.lower(), port or (443 if u.scheme.lower() == "https"
                                                          else 80)


def same_site(base: str, url: str) -> bool:
    """May `url` get the key? Same server, or the same server upgraded to https."""
    a, b = _parts(base), _parts(url)
    return a == b or (a[0] == "http" and b[0] == "https" and a[1] == b[1]
                      and a[2] == 80 and b[2] == 443)


def set_query(url: str, values: dict) -> str:
    u = urllib.parse.urlsplit(url)
    pairs = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True)
             if k not in values]
    pairs += [(k, str(v)) for k, v in values.items() if v is not None]
    return urllib.parse.urlunsplit((u.scheme, u.netloc, u.path,
                                    urllib.parse.urlencode(pairs, safe="$[]:,"), ""))


class Client:
    def __init__(self, base_url: str, auth: dict | None = None, secret: str = "",
                 retries: int = 4, timeout: float = 30, sleep=time.sleep):
        self.base, self.auth = base_url, auth or {"kind": "none"}
        self.secret, self.token = secret or "", ""
        self.retries, self.timeout, self.sleep = retries, timeout, sleep
        self.opener = urllib.request.build_opener(_NoRedirect)
        _parts(base_url)
        if self.auth.get("kind", "none") != "none" and not self.secret:
            raise ApiError("Type the key, token or password first.")
        if any(c in self.secret for c in "\r\n\0"):
            raise ApiError("The key has a line break in it. Copy it again.")

    # ---- keeping secrets out of messages
    def hidden(self) -> list[str]:
        basic = base64.b64encode(f"{self.auth.get('username', '')}:{self.secret}".encode()).decode()
        found = [self.secret, self.token, urllib.parse.quote(self.secret, safe=""),
                 urllib.parse.quote_plus(self.secret), basic if self.secret else ""]
        return sorted({x for x in found if len(x) >= 3}, key=len, reverse=True)

    def scrub(self, text: str) -> str:
        for x in self.hidden():
            text = text.replace(x, "***")
        return text

    def place(self, url: str) -> str:
        """The address without its query string, for messages."""
        u = urllib.parse.urlsplit(url)
        return self.scrub(f"{u.scheme}://{u.netloc.rsplit('@', 1)[-1]}{u.path}")

    # ---- signing in
    def _signed(self, url: str) -> tuple[str, dict]:
        headers = {"Accept": "application/json", "Accept-Encoding": "identity",
                   "User-Agent": "dw-wizard"}
        kind = self.auth.get("kind", "none")
        name = self.auth.get("name") or ""
        if not same_site(self.base, url):       # never hand the key to another server
            if kind == "api_key_query" and name:
                url = set_query(url, {name: None})
            return url, headers
        if kind == "api_key_header":
            headers[name or "X-API-Key"] = self.secret
        elif kind == "api_key_query":
            url = set_query(url, {name or "api_key": self.secret})
        elif kind == "bearer":
            headers["Authorization"] = f"Bearer {self.secret}"
        elif kind == "basic":
            pair = f"{self.auth.get('username', '')}:{self.secret}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        elif kind == "oauth2":
            headers["Authorization"] = f"Bearer {self._token()}"
        return url, headers

    def _token(self) -> str:
        """OAuth 2 client credentials. The only POST this file ever sends."""
        if self.token:
            return self.token
        url = self.auth.get("token_url") or ""
        _parts(url)
        client = self.auth.get("client_id") or ""
        form = {"grant_type": "client_credentials"}
        if self.auth.get("scope"):
            form["scope"] = self.auth["scope"]
        in_body = form | {"client_id": client, "client_secret": self.secret}
        basic = base64.b64encode(f"{urllib.parse.quote(client)}:"
                                 f"{urllib.parse.quote(self.secret)}".encode()).decode()
        for body, extra in ((in_body, {}), (form, {"Authorization": f"Basic {basic}"})):
            request = urllib.request.Request(
                url, data=urllib.parse.urlencode(body).encode(), method="POST",
                headers={"Accept": "application/json", "User-Agent": "dw-wizard", **extra})
            status, _, raw = self._send(request, url)
            if status == 200:
                try:
                    self.token = str(json.loads(raw)["access_token"])
                except (ValueError, KeyError, TypeError):
                    raise ApiError("The token address did not send back an access_token.") \
                        from None
                return self.token
            if status not in (400, 401):
                break
        raise ApiError(f"The sign-in was refused by {self.place(url)} ({status}). Check the "
                       "client ID, client secret, scope and token address.")

    # ---- one request
    def _send(self, request: urllib.request.Request, url: str):
        """(status, headers, body). Errors become ApiError without any detail that could
        carry a secret."""
        try:
            try:
                answer = self.opener.open(request, timeout=self.timeout)
            except urllib.error.HTTPError as error:
                status, headers = error.code, error.headers
                error.close()
                return status, headers, b""
            with answer:
                started, chunks, size = time.monotonic(), [], 0
                while chunk := answer.read(65536):
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise ApiError(f"The answer is larger than {MAX_BYTES // 1048576} MB. "
                                       "Ask for smaller pages.")
                    if time.monotonic() - started > max(self.timeout * 10, 60):
                        raise ApiError("The answer took too long to arrive.")
                raw = b"".join(chunks)
                if answer.headers.get("Content-Encoding", "").lower() == "gzip":
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as z:
                        raw = z.read(MAX_BYTES + 1)
                    if len(raw) > MAX_BYTES:
                        raise ApiError("The answer is too large when unpacked.")
                return answer.status, answer.headers, raw
        except ApiError:
            raise
        except (socket.timeout, TimeoutError):
            raise ApiError(f"No answer from {self.place(url)} within {self.timeout:g} seconds.") \
                from None
        except urllib.error.URLError as error:
            why = "no answer in time" if isinstance(error.reason, TimeoutError) else \
                self.scrub(str(error.reason))[:200]
            raise ApiError(f"Could not reach {self.place(url)}: {why}") from None
        except (OSError, http.client.HTTPException, ValueError, EOFError) as error:
            raise ApiError(f"Could not read {self.place(url)} ({type(error).__name__}).") from None

    def get(self, url: str) -> tuple[object, object, str]:
        """(JSON, headers, the address that answered). Follows redirects and retries."""
        tries, hops, renewed = 0, 0, False
        while True:
            signed, headers = self._signed(url)
            try:
                request = urllib.request.Request(signed, headers=headers, method="GET")
            except ValueError:
                raise ApiError("That address cannot be used.") from None
            try:
                status, got, raw = self._send(request, url)
            except ApiError as error:
                if not str(error).startswith(("Could not", "No answer")) or tries >= self.retries:
                    raise
                status, got, raw = 0, {}, b""
            except (UnicodeError, TypeError):
                raise ApiError("The key or header name has characters that cannot be sent.") \
                    from None
            if status in (301, 302, 303, 307, 308):
                hops += 1
                if hops > 5 or not got.get("Location"):
                    raise ApiError(f"{self.place(url)} keeps redirecting.")
                url = urllib.parse.urljoin(url, got["Location"])
                _parts(url)
                continue
            if (status == 0 or status in RETRY) and tries < self.retries:
                wait = str(got.get("Retry-After") or "")
                self.sleep(min(float(wait), 60) if wait.isdigit() else 2 ** tries)
                tries += 1
                continue
            if status == 401 and self.auth.get("kind") == "oauth2" and not renewed:
                self.token, renewed = "", True      # a token that ran out
                continue
            break
        place = self.place(url)
        if status == 401:
            raise ApiError("The key was refused (401 Unauthorized). Check the key and the "
                           "sign-in type." + ("" if same_site(self.base, url) else
                                              " The API sent us to another server, which does "
                                              "not get the key."))
        if status == 403:
            raise ApiError("Access was refused (403). The key may not be allowed to read this.")
        if status == 404:
            raise ApiError(f"Nothing at {place} (404). Check the address.")
        if status == 429:
            raise ApiError("Too many requests (429). Wait a while and try again.")
        if status >= 500:
            raise ApiError(f"The API had an error of its own ({status}).")
        if status == 204:
            return [], got, url
        if status != 200:
            raise ApiError(f"{place} answered {status}.")
        start = raw.lstrip()[:200].lower()
        if "html" in str(got.get("Content-Type", "")).lower() or start.startswith(b"<!doctype") \
                or start.startswith(b"<html"):
            raise ApiError("That address answered with a web page (HTML), not JSON. Use the API "
                           "address, not the page you see in a browser.")
        try:
            return json.loads(raw.decode("utf-8-sig")), got, url
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ApiError("The answer is not JSON.") from None


# ---------------------------------------------------------------- pages
def dig(value, path: list):
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def records_of(data, path: list, first: bool = True) -> list:
    if not path:
        return data if isinstance(data, list) else [data] if data else []
    found = dig(data, path)
    if isinstance(found, list):
        return found
    if found is None and (not first or (isinstance(data, dict) and path[-1] in
                                        (dig(data, path[:-1]) or {}))):
        return []
    raise ApiError(f"The answer has no list called '{'.'.join(path)}'.")


def link_next(header: str) -> str:
    for url, rest in re.findall(r"<([^>]*)>([^<]*)", header or ""):
        if re.search(r"\brel\s*=\s*\"?[^\";,]*\bnext\b", rest):
            return url
    return ""


def pages(client: Client, endpoint: dict, params: dict | None = None,
          max_pages: int = MAX_PAGES, partial: bool = False):
    """(records, answer, headers) for every page. partial: stop quietly after max_pages;
    otherwise a list that does not end is an error, so half a table is never loaded."""
    paging = endpoint.get("paging") or {"kind": "none"}
    kind, path = paging.get("kind", "none"), endpoint.get("records") or []
    first = urllib.parse.urljoin(client.base.rstrip("/") + "/", endpoint["path"].lstrip("/"))
    if not same_site(client.base, first):
        raise ApiError("Every path must be on the same server as the base address.")
    start = dict(params or {})
    if paging.get("size_param") and paging.get("size"):
        start[paging["size_param"]] = paging["size"]
    first = set_query(first, start) if start else first
    at = int(paging.get("start", 1 if kind == "page" else 0))
    url = first
    if kind in ("page", "offset"):
        url = set_query(first, {paging["page_param" if kind == "page" else "offset_param"]: at})
    seen, last = {url}, None
    for n in range(1, max_pages + 1):
        data, headers, answered = client.get(url)
        records = records_of(data, path, first=n == 1)
        mark = hashlib.sha1(json.dumps(records, sort_keys=True).encode()).hexdigest()
        if records and mark == last:
            raise ApiError("Two pages in a row are the same: the paging setting is not right.")
        last = mark
        if kind in ("page", "offset") and n > 1 and not records:
            return
        yield records, data, headers
        more = paging.get("more_field")
        if kind == "none" or (more and dig(data, more) is False):
            return
        if kind in ("next_url", "link_header"):
            next_ = link_next(headers.get("Link", "")) if kind == "link_header" \
                else dig(data, paging["next_field"])
            if not next_:
                return
            url = urllib.parse.urljoin(answered, str(next_))
        elif kind == "cursor":
            field = paging["cursor_field"]
            if field[:1] == ["@last"]:      # the id of the last record is the cursor
                value = dig(records[-1], field[1:]) if records else None
            else:
                value = dig(data, field)
            if value in (None, "", False):
                return
            url = set_query(first, {paging["cursor_param"]: value})
        elif not records:
            return
        elif kind == "page":
            at += 1
            url = set_query(first, {paging["page_param"]: at})
        else:
            at += len(records)      # what came, not what was asked for: an API may send less
            url = set_query(first, {paging["offset_param"]: at})
        if url in seen:
            raise ApiError("The paging goes round in circles: check the paging setting.")
        seen.add(url)
    if not partial:
        raise ApiError(f"More than {max_pages:,} pages: stopped, nothing was loaded.")


# ---------------------------------------------------------------- rows
def _made_id(record, parent) -> int:
    """A stable number for a record that has no id, so its child rows can point at it."""
    text = json.dumps([parent, record], sort_keys=True, default=str)
    return int(hashlib.sha1(text.encode()).hexdigest()[:15], 16)


def extract(tables: list[dict], records: list) -> dict[str, list[dict]]:
    """{table: rows} for one endpoint's records, following each table's column paths."""
    out: dict[str, list[dict]] = {t["name"]: [] for t in tables}

    def add(table: dict, record, parent) -> None:
        row = {}
        for column, path in table["columns"].items():
            if not path:
                value = record
            else:
                value = dig(record, path)
            row[column] = json.dumps(value) if isinstance(value, (dict, list)) else value
        if table.get("link"):
            row[table["link"]] = parent
        if table.get("made_id"):
            row["id"] = _made_id(record, parent)
        out[table["name"]].append(row)
        for child in tables:
            if child.get("parent") == table["name"]:
                for item in dig(record, child["array"]) or []:
                    add(child, item, row.get("id"))

    for record in records:
        for root in tables:
            if not root.get("parent"):
                add(root, record, None)
    return out


def convert(value, kind: str):
    """A JSON value as the Python value its bronze column takes."""
    if value is None or (value == "" and kind not in ("varchar",)):
        return None
    if kind in ("int", "bigint", "smallint"):
        number = decimal.Decimal(str(int(value) if isinstance(value, bool) else value))
        if number != number.to_integral_value():
            raise ValueError("not a whole number")
        return int(number)
    if kind == "decimal":
        return decimal.Decimal(str(value))
    if kind == "float":
        return float(value)
    if kind == "boolean":
        text = str(value).strip().lower()
        if text not in ("true", "false", "1", "0"):
            raise ValueError("not true or false")
        return text in ("true", "1")
    if kind == "date":
        return dt.date.fromisoformat(str(value)[:10])
    if kind == "datetime":
        when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return when.astimezone(dt.timezone.utc).replace(tzinfo=None) if when.tzinfo else when
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


# ---------------------------------------------------------------- the warehouse
class Bronze:
    def __init__(self, target: str, env: str, root: pathlib.Path):
        self.duck = target == "duckdb"
        text, cfg = "", {}
        path = root / "settings" / f"{env}.toml"
        if env and path.exists():       # a named environment always means its own file
            import tomllib
            cfg = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("warehouse") or {}
        elif not env and os.environ.get("DW_WAREHOUSE"):
            text = os.environ["DW_WAREHOUSE"]
        else:
            raise ApiError(f"There is no settings/{env}.toml." if env else
                           "Say where the warehouse is: --env <name> (settings/<name>.toml) "
                           "or the DW_WAREHOUSE variable.")
        if self.duck:
            import duckdb
            where = pathlib.Path(text or cfg.get("path") or "warehouse.duckdb")
            self.con = duckdb.connect(str(where if where.is_absolute() else root / where))
        else:
            import pyodbc
            self.con = pyodbc.connect(text or _odbc(cfg), autocommit=False, timeout=60)

    def name(self, table: str) -> str:
        return f'"bronze"."{_dq(table)}"' if self.duck else f"[bronze].[{_br(table)}]"

    def column(self, name: str) -> str:
        return f'"{_dq(name)}"' if self.duck else f"[{_br(name)}]"

    def run(self, sql: str, values=()):
        cur = self.con.cursor()
        cur.execute(sql, list(values))
        return cur

    def insert(self, table: str, columns: list[str], rows: list[list]) -> None:
        if not rows:
            return
        sql = (f"INSERT INTO {self.name(table)} ({', '.join(map(self.column, columns))}) "
               f"VALUES ({', '.join('?' * len(columns))})")
        cur = self.con.cursor()
        if not self.duck:
            cur.fast_executemany = True
        cur.executemany(sql, rows)

    def begin(self) -> None:
        if self.duck:
            self.con.execute("BEGIN")

    def commit(self) -> None:
        self.con.execute("COMMIT") if self.duck else self.con.commit()

    def rollback(self) -> None:
        try:
            self.con.execute("ROLLBACK") if self.duck else self.con.rollback()
        except Exception:       # nothing was open
            pass


def _dq(name: str) -> str:
    return name.replace('"', '""')


def _br(name: str) -> str:
    return name.replace("]", "]]")


def _odbc(w: dict) -> str:
    def brace(value) -> str:
        return "{" + str(value).replace("}", "}}") + "}"
    if not w.get("server") or not w.get("database"):
        raise ApiError("[warehouse] needs server and database in the settings file.")
    parts = [f"Driver={brace(w.get('driver', 'ODBC Driver 18 for SQL Server'))}",
             f"Server={w['server']}", f"Database={brace(w['database'])}", "Encrypt=yes"]
    if w.get("trust_server_certificate"):
        parts.append("TrustServerCertificate=yes")
    login = w.get("login", "windows")
    if login == "windows":
        parts.append("Trusted_Connection=yes")
    elif login == "entra":
        parts.append("Authentication=ActiveDirectoryInteractive")
    elif login == "managed_identity":
        parts.append("Authentication=ActiveDirectoryMsi")
    else:
        kind, _, name = str(w.get("password_from", "")).partition(":")
        if kind != "env" or not os.environ.get(name):
            raise ApiError("Set password_from = \"env:NAME\" in the settings file and set that "
                           "variable, or set DW_WAREHOUSE.")
        parts += [f"UID={brace(w.get('user', ''))}", f"PWD={brace(os.environ[name])}"]
        if login == "service_principal":
            parts.append("Authentication=ActiveDirectoryServicePrincipal")
    return ";".join(parts) + ";"


# ---------------------------------------------------------------- the load
def since_value(db: Bronze, since: dict, overlap: int) -> str | None:
    """The newest value in bronze less the overlap, as ISO text. None: ask for everything."""
    newest = db.run(f"SELECT MAX({db.column(since['column'])}) FROM "
                    f"{db.name(since['table'])}").fetchone()[0]
    if newest is None:
        return None
    if isinstance(newest, str):
        newest = dt.datetime.fromisoformat(newest.replace("Z", "+00:00"))
    if not isinstance(newest, dt.datetime):
        return (newest - dt.timedelta(days=-(-overlap // 1440))).isoformat()    # rounded up
    return (newest - dt.timedelta(minutes=overlap)).replace(microsecond=0).isoformat()


def write(db: Bronze, config: dict, endpoint: dict, tables: list[dict], rows: dict,
          run_id: str) -> None:
    """One endpoint in one transaction: full tables are replaced, others are added to."""
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    by_name = {t["name"]: t for t in endpoint["all_tables"]}
    root = next(t for t in endpoint["all_tables"] if not t.get("parent"))

    def old_children(table: dict, ids: list) -> tuple[str, list]:
        """A condition for the child rows that belong to records read again now."""
        parent = by_name[table["parent"]]
        if not parent.get("parent"):
            return f"{db.column(table['link'])} IN ({', '.join('?' * len(ids))})", ids
        inner, values = old_children(parent, ids)
        return (f"{db.column(table['link'])} IN (SELECT {db.column('id')} FROM "
                f"{db.name(parent['bronze'])} WHERE {inner})"), values

    db.begin()
    try:
        parents = [r.get("id") for r in rows.get(root["name"], []) if r.get("id") is not None]
        if not endpoint["full"]:        # lines removed from a changed order must not stay
            for table in reversed(tables):
                if table.get("parent") and table.get("link"):
                    for at in range(0, len(parents), 500):
                        where, values = old_children(table, parents[at:at + 500])
                        db.run(f"DELETE FROM {db.name(table['bronze'])} WHERE {where}", values)
        for table in tables:
            types = table["types"]
            columns = list(types)
            out = []
            for row in rows[table["name"]]:
                values = []
                for column in columns:
                    try:
                        values.append(convert(row.get(column), types[column]))
                    except (ValueError, ArithmeticError, TypeError):
                        raise ApiError(f"{table['name']}.{column}: a value from the API does not "
                                       f"fit the column type {types[column]}.") from None
                out.append(values)
            if config.get("stamp"):
                columns = columns + ["dw_run_id", "dw_source_file", "dw_loaded_at"]
                out = [v + [run_id, endpoint["name"], now] for v in out]
            if endpoint["full"]:
                db.run(f"DELETE FROM {db.name(table['bronze'])}")
            db.insert(table["bronze"], columns, out)
        db.commit()
    except BaseException:
        db.rollback()
        raise


def load(config: dict, env: str, wanted: list[str], root: pathlib.Path,
         client: Client | None = None, say=print) -> int:
    """0 when every endpoint loaded, 1 otherwise."""
    wanted = [w.lower() for w in wanted] or [w.lower() for w in config.get("only") or []]
    failed: list[str] = []
    secret = ""
    if config["auth"].get("kind", "none") != "none":
        variable = config["env"]
        secret = os.environ.get(variable, "")
        if not secret:
            say(f"FAILED: set the environment variable {variable} first.")
            return 1
    client = client or Client(config["base_url"], config["auth"], secret)
    db = Bronze(config["target"], env, root)
    run_id = str(uuid.uuid4())
    for endpoint in config["endpoints"]:
        mine = [t for t in endpoint["all_tables"] if not wanted or t["name"].lower() in wanted]
        if not mine:
            continue
        name = endpoint["name"]
        try:
            params = {}
            since = endpoint.get("since")
            if since and not endpoint["full"]:
                value = since_value(db, since, config.get("overlap_minutes", 10))
                if value is not None:
                    params[since["param"]] = value
            records = []
            for page, _, _ in pages(client, endpoint, params):
                records += page
            if not records:
                if endpoint["full"]:
                    raise ApiError("The API sent no records. Bronze was left as it was.")
                say(f"  {name}: nothing new")
                continue
            rows = extract(endpoint["all_tables"], records)
            write(db, config, endpoint, mine, rows, run_id)
            say(f"  {name}: " + ", ".join(f"{len(rows[t['name']]):,} into bronze.{t['bronze']}"
                                          for t in mine))
        except Exception as error:      # one endpoint failing must not stop the others
            text = str(error) if isinstance(error, ApiError) else \
                f"{type(error).__name__}: {client.scrub(str(error))[:500]}"
            say(f"  FAILED {name}: {text}")
            failed.append(name)
    if failed:
        say(f"FAILED: {', '.join(failed)}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Load a REST API into bronze")
    ap.add_argument("--env", default=os.environ.get("DW_ENV", ""))
    ap.add_argument("tables", nargs="*", help="only these tables (default: all it covers)")
    args = ap.parse_args(argv)
    if CONFIG is None:
        print("This copy has no API in it. Use the file from the DW Wizard zip.")
        return 1
    try:
        return load(CONFIG, args.env, args.tables, pathlib.Path(__file__).resolve().parents[1])
    except Exception as error:
        print(f"FAILED: {error if isinstance(error, ApiError) else type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
