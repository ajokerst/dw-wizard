"""REST API sources against a real local web server, and the generated loader run for real."""
import base64
import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import threading
import urllib.parse
import zipfile

import duckdb
import pytest
from fastapi.testclient import TestClient

from dwwizard.api import app
from dwwizard.bundle.load_rest import ApiError, Client, pages
from dwwizard.ingest.rest_source import Probe, RestAuth, probe, sample_records
from dwwizard.models import Schema
from dwwizard.output import build_bundle
from dwwizard.project import Project

KEY = "s3cr3t-KEY+/9f"
client_app = TestClient(app)


def orders(n=7):
    return [{"id": i, "total": i * 10.5, "status": "open",
             "customer": {"id": 100 + i, "name": f"Zoë {i}"},
             "updated_at": f"2026-03-{i:02d}T10:00:00Z",
             "lines": [{"sku": f"A{i}", "qty": 1}, {"sku": f"B{i}", "qty": 2}]}
            for i in range(1, n + 1)]


class Api:
    """What the fake server does; tests change it while it runs."""

    def __init__(self):
        self.orders, self.seen, self.auth, self.mode = orders(), [], "none", "page"
        self.fail: list[int] = []       # status codes to answer with, one per request
        self.redirect_to = ""


class Handler(http.server.BaseHTTPRequestHandler):
    api: Api

    def log_message(self, *args):
        pass

    def send(self, status, body=b"", kind="application/json", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, query):
        a, h = self.api.auth, self.headers
        return {"none": True,
                "api_key_header": h.get("X-Api-Key") == KEY,
                "api_key_query": query.get("api_key") == KEY,
                "bearer": h.get("Authorization") == f"Bearer {KEY}",
                "basic": h.get("Authorization") == "Basic "
                + base64.b64encode(f"ann:{KEY}".encode()).decode(),
                "oauth2": h.get("Authorization") == "Bearer tok-123"}[a]

    def do_POST(self):
        form = dict(urllib.parse.parse_qsl(
            self.rfile.read(int(self.headers["Content-Length"])).decode()))
        self.api.seen.append(("POST", self.path, dict(self.headers)))
        if self.path == "/token" and form.get("client_secret") == KEY \
                and form.get("grant_type") == "client_credentials":
            return self.send(200, b'{"access_token": "tok-123"}')
        self.send(400, b'{"error": "bad ' + KEY.encode() + b'"}')

    def do_GET(self):
        api = self.api
        url = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(url.query))
        api.seen.append(("GET", self.path, dict(self.headers)))
        if api.fail:
            status = api.fail.pop(0)
            return self.send(status, f"no {KEY}".encode(), headers=[("Retry-After", "3")])
        if url.path == "/moved":
            return self.send(302, headers=[("Location", api.redirect_to)])
        if url.path == "/html":
            return self.send(200, b"<!DOCTYPE html><p>Sign in</p>", "text/html")
        if url.path == "/text":
            return self.send(200, b"not json at all", "text/plain")
        if not self.allowed(q):
            return self.send(401, f"bad key {KEY}".encode())
        rows = api.orders
        if "updated_since" in q:
            rows = [r for r in rows if r["updated_at"][:19] >= q["updated_since"][:19]]
        host = f"http://{self.headers['Host']}"
        size = min(int(q.get("limit", 3)), api.cap if hasattr(api, "cap") else 3)
        if url.path == "/list":                     # a plain list, paged by the Link header
            at = int(q.get("p", 0))
            more = [("Link", f'<{host}/list?p={at + size}>; rel="next"')] \
                if at + size < len(rows) else []
            return self.send(200, json.dumps(rows[at:at + size]).encode(), headers=more)
        if url.path == "/one":
            return self.send(200, json.dumps(rows[0]).encode())
        at, body = 0, {}
        if api.mode == "page":
            at = (int(q.get("page", 1)) - 1) * size
        elif api.mode == "offset":
            at = int(q.get("offset", 0))
        elif api.mode == "cursor":
            at = int(q.get("cursor", "c0")[1:])
            body["meta"] = {"next_cursor": f"c{at + size}" if at + size < len(rows) else None}
        elif api.mode == "next_url":
            at = int(q.get("from", 0))
            body["next"] = f"/orders?from={at + size}" if at + size < len(rows) else None
        elif api.mode == "last_id":
            at = next((i + 1 for i, r in enumerate(rows)
                       if str(r["id"]) == q.get("starting_after")), 0)
            body["has_more"] = at + size < len(rows)
        body["data"] = rows[at:at + size]
        self.send(200, json.dumps(body).encode())


@contextlib.contextmanager
def serving(api):
    handler = type("H", (Handler,), {"api": api})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def web():
    api = Api()
    with serving(api) as base:
        yield api, base


def auth_of(kind, base=""):
    return {"none": RestAuth(),
            "api_key_header": RestAuth(kind=kind, name="X-Api-Key", secret=KEY),
            "api_key_query": RestAuth(kind=kind, name="api_key", secret=KEY),
            "bearer": RestAuth(kind=kind, secret=KEY),
            "basic": RestAuth(kind=kind, username="ann", secret=KEY),
            "oauth2": RestAuth(kind=kind, client_id="me", token_url=base + "/token",
                               secret=KEY)}[kind]


def project(found, target="duckdb", output="sql", extracts=None) -> Project:
    return Project(name="shop", schema=Schema.model_validate(found["schema"]),
                   sources={"api": {"kind": "rest", "rest": found["config"]}},
                   target=target, output={"output": output}, extracts=extracts or {})


def bundle(p) -> dict[str, str]:
    data, _ = build_bundle(p)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n.split("/", 1)[1]: z.read(n).decode() for n in z.namelist()}


def write(folder, files):
    for path, text in files.items():
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        (folder / path).write_text(text, encoding="utf-8")


def run(folder, *args, **env):
    done = subprocess.run([sys.executable, *args], cwd=folder, capture_output=True, text=True,
                          env={**os.environ, **env})
    return done.returncode, done.stdout + done.stderr


def ask(folder, sql):
    con = duckdb.connect(str(folder / "dev.duckdb"))
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


SETTINGS = 'protected = false\n[warehouse]\npath = "dev.duckdb"\n[alerts]\n'


# ---------------------------------------------------------------- sign-in
@pytest.mark.parametrize("kind", ["none", "api_key_header", "api_key_query", "bearer", "basic",
                                  "oauth2"])
def test_every_sign_in_reads_and_the_secret_is_never_kept(web, kind):
    api, base = web
    api.auth = kind
    found = probe(Probe(url=base + "/orders?page=1", auth=auth_of(kind, base)))
    assert found["rows"] == 7 and found["records"] == "data"
    kept = json.dumps(found, default=str)
    assert KEY not in kept and urllib.parse.quote(KEY, safe="") not in kept
    files = bundle(project(found))
    assert all(KEY not in text for text in files.values())
    assert [m for m, _, _ in api.seen if m == "POST"] == (["POST"] if kind == "oauth2" else [])
    rows = sample_records("api", found["config"], KEY if kind != "none" else "")
    assert len(rows["api.api.orders"]["rows"]) == 7


def test_wrong_key_says_so_without_repeating_it(web):
    api, base = web
    api.auth = "bearer"
    for body in ({"url": base + "/orders", "auth": {"kind": "bearer", "secret": "wrong-" + KEY}},
                 {"url": base + "/orders", "auth": {"kind": "oauth2", "client_id": "x",
                  "token_url": base + "/token", "secret": "wrong-" + KEY}}):
        answer = client_app.post("/api/rest/test", json=body)
        assert answer.status_code == 400 and "refused" in answer.json()["detail"]
        assert KEY not in answer.text
    bad = client_app.post("/api/rest/test", json={"auth": {"kind": "bearer", "secret": KEY}})
    assert bad.status_code == 422 and KEY not in bad.text      # FastAPI would echo the body


def test_key_pasted_in_the_address_moves_to_the_sign_in(web):
    api, base = web
    api.auth = "api_key_query"
    found = probe(Probe(url=f"{base}/orders?api_key={urllib.parse.quote(KEY, safe='')}&limit=3"))
    assert found["config"]["auth"] == {"kind": "api_key_query", "name": "api_key"}
    assert found["config"]["endpoints"][0]["path"] == "orders"
    assert KEY not in json.dumps(found) and "9f" not in json.dumps(found["config"])
    again = probe(Probe(url=f"{base}/orders?api_key={urllib.parse.quote(KEY, safe='')}",
                        auth=RestAuth(**found["config"]["auth"])))      # the screen's "Try again"
    assert again["rows"] == 3 and again["config"]["endpoints"][0]["path"] == "orders"
    with pytest.raises(ApiError, match="secret in it"):
        probe(Probe(url=base + "/orders?token=abc", auth=auth_of("bearer")))


# ---------------------------------------------------------------- redirects, retries, answers
def test_redirect_to_another_server_gets_no_key(web):
    api, base = web
    other = Api()
    with serving(other) as elsewhere:
        api.redirect_to = elsewhere + "/orders"
        for kind, header in (("bearer", "Authorization"), ("api_key_header", "X-Api-Key")):
            other.seen.clear()
            api.auth = kind
            Client(base, auth_of(kind).public(), KEY).get(base + "/moved")
            assert other.seen and header not in other.seen[0][2]
            assert KEY not in other.seen[0][1]
        api.redirect_to = "/orders"         # the same server still gets it
        api.auth = "bearer"
        data, _, _ = Client(base, {"kind": "bearer"}, KEY).get(base + "/moved")
        assert data["data"]


def test_busy_answers_are_retried_then_reported(web):
    api, base = web
    waits = []
    api.fail = [429, 503]
    client = Client(base, sleep=waits.append)
    assert client.get(base + "/orders")[0]["data"] and waits == [3, 3]
    api.fail = [429] * 9
    with pytest.raises(ApiError, match="Too many requests"):
        Client(base, sleep=waits.append).get(base + "/orders")


@pytest.mark.parametrize("path, message", [("/html", "web page"), ("/text", "not JSON")])
def test_answers_that_are_not_json(web, path, message):
    with pytest.raises(ApiError, match=message):
        probe(Probe(url=web[1] + path))


def test_only_web_addresses_and_a_size_limit(web, monkeypatch):
    for url in ("file:///etc/passwd", "ftp://x/y", "orders"):
        with pytest.raises(ApiError, match="http"):
            probe(Probe(url=url))
    monkeypatch.setattr("dwwizard.bundle.load_rest.MAX_BYTES", 100)
    with pytest.raises(ApiError, match="larger than"):
        probe(Probe(url=web[1] + "/orders"))


# ---------------------------------------------------------------- records and paging
@pytest.mark.parametrize("mode, address, kind", [
    ("page", "/orders?page=1&limit=3", "page"), ("offset", "/orders?offset=0&limit=3", "offset"),
    ("cursor", "/orders", "cursor"), ("next_url", "/orders", "next_url"),
    ("last_id", "/orders", "cursor"), ("link", "/list", "link_header")])
def test_paging_is_detected_and_every_row_is_read(web, mode, address, kind):
    api, base = web
    api.mode = mode
    found = probe(Probe(url=base + address))
    assert found["paging"]["kind"] == kind and found["rows"] == 7 and found["pages"] == 3
    endpoint = found["config"]["endpoints"][0]
    got = [r["id"] for page, _, _ in pages(Client(base), endpoint) for r in page]
    assert got == list(range(1, 8))
    assert [t["name"] for t in found["schema"]["tables"]][1].endswith("_line")


def test_a_capped_page_size_does_not_skip_rows(web):
    api, base = web
    api.mode = "offset"
    found = probe(Probe(url=base + "/orders?offset=0&limit=500"))
    assert found["paging"]["size"] == 3 and found["rows"] == 7


def test_correcting_paging_and_records(web):
    api, base = web
    api.mode = "cursor"
    none = probe(Probe(url=base + "/orders", paging={"kind": "none"}))
    assert none["rows"] == 3
    fixed = probe(Probe(url=base + "/orders", records="data", paging={
        "kind": "cursor", "cursor_field": "meta.next_cursor", "cursor_param": "cursor"}))
    assert fixed["rows"] == 7
    one = probe(Probe(url=base + "/one"))
    assert one["records"] == "" and one["rows"] == 1
    assert [t["name"] for t in one["schema"]["tables"]] == ["one", "one_line"]


def test_tables_types_and_child_links(web):
    found = probe(Probe(url=web[1] + "/orders?page=1", name="Orders"))
    main, lines = found["schema"]["tables"]
    types = {c["name"]: c["data_type"] for c in main["columns"]}
    assert types["id"] == "bigint" and types["updated_at"] == "datetime"
    assert types["total"] == "decimal" and types["customer_name"] == "nvarchar(255)"
    link = next(c for c in lines["columns"] if c["name"] == "order_id")
    assert link["foreign_key"] == {"ref_table": "orders", "ref_column": "id", "inferred": False,
                                   "role": None}
    api_answer = client_app.post("/api/rest/test", json={"url": web[1] + "/orders?page=1"})
    assert api_answer.status_code == 200 and api_answer.json()["rows"] == 7


# ---------------------------------------------------------------- the loader, for real
def test_loader_fills_duckdb_and_never_empties_it(web, tmp_path):
    api, base = web
    api.auth = "bearer"
    found = probe(Probe(url=base + "/orders?page=1", auth=auth_of("bearer")))
    write(tmp_path, bundle(project(found)))
    (tmp_path / "settings" / "dev.toml").write_text(SETTINGS)
    code, said = run(tmp_path, "warehouse.py", "deploy", "--env", "dev", "--yes")
    assert code == 0, said
    main, child = "bronze.api__api__orders", "bronze.api__api__orders_line"

    code, said = run(tmp_path, "warehouse.py", "load", "--env", "dev", DW_API_TOKEN=KEY)
    assert code == 0, said
    assert ask(tmp_path, f"SELECT COUNT(*), SUM(total), MAX(customer_name) FROM {main}")[0][0] == 7
    assert ask(tmp_path, f"SELECT COUNT(*) FROM {child}") == [(14,)]
    assert ask(tmp_path, f"SELECT SUM(quantity) FROM {child} WHERE order_id = 3") == [(3,)]
    loader = next((tmp_path / "sources").glob("load_*.py")).relative_to(tmp_path).as_posix()

    api.orders = api.orders[:5]             # a full copy follows the source
    api.fail = [429]
    code, said = run(tmp_path, loader, "--env", "dev", DW_API_TOKEN=KEY)
    assert code == 0, said
    assert ask(tmp_path, f"SELECT COUNT(*) FROM {main}") == [(5,)]

    for status, token, message in ((None, "wrong", "refused"), (400, KEY, "answered 400"),
                                   (None, "", "set the environment variable DW_API_TOKEN")):
        api.fail = [status] if status else []
        code, said = run(tmp_path, loader, "--env", "dev", DW_API_TOKEN=token)
        assert code == 1 and message in said and KEY not in said, said
        assert ask(tmp_path, f"SELECT COUNT(*) FROM {main}") == [(5,)]

    api.orders = []                         # an empty answer is not an empty source
    code, said = run(tmp_path, "warehouse.py", "load", "--env", "dev", DW_API_TOKEN=KEY)
    assert code == 1 and "no records" in said and "gold was not loaded" in said, said
    assert KEY not in said
    assert ask(tmp_path, f"SELECT COUNT(*) FROM {main}") == [(5,)]

    api.orders = [{**orders(1)[0], "id": "not a number"}]      # fails: nothing half written
    code, said = run(tmp_path, loader, "--env", "dev", DW_API_TOKEN=KEY)
    assert code == 1 and "does not fit" in said, said
    assert ask(tmp_path, f"SELECT COUNT(*) FROM {child}") == [(10,)]


def test_changes_only_asks_from_the_newest_row(web, tmp_path):
    api, base = web
    found = probe(Probe(url=base + "/orders?page=1&updated_since=2020-01-01"))
    endpoint = found["config"]["endpoints"][0]
    assert endpoint["since_param"] == "updated_since" and endpoint["since_field"] == "updated_at"
    assert "2020" not in json.dumps(found["config"])
    p = project(found, extracts={"api": "changes"})
    write(tmp_path, bundle(p))
    (tmp_path / "settings" / "dev.toml").write_text(SETTINGS)
    assert run(tmp_path, "warehouse.py", "deploy", "--env", "dev", "--yes")[0] == 0
    api.seen.clear()
    code, said = run(tmp_path, "warehouse.py", "load", "--env", "dev")
    assert code == 0, said
    assert "updated_since" not in api.seen[0][1]            # empty bronze: everything

    changed = {**api.orders[6], "status": "closed", "updated_at": "2026-03-20T08:00:00Z",
               "lines": [{"sku": "Z", "qty": 9}]}
    api.orders = api.orders[:6] + [changed]
    api.seen.clear()
    code, said = run(tmp_path, "warehouse.py", "load", "--env", "dev")
    assert code == 0, said
    assert "updated_since=2026-03-07T09:50:00" in api.seen[0][1]        # 10 minutes of overlap
    main, child = "bronze.api__api__orders", "bronze.api__api__orders_line"
    assert ask(tmp_path, f"SELECT COUNT(DISTINCT id) FROM {main}") == [(7,)]
    # the removed line is gone, the others are untouched
    assert ask(tmp_path, f"SELECT sku FROM {child} WHERE order_id = 7") == [("Z",)]
    assert ask(tmp_path, f"SELECT COUNT(*) FROM {child}") == [(13,)]


# ---------------------------------------------------------------- pipelines
def activities(files, fabric=False):
    name = "pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json" if fabric \
        else "pipeline/adf/pipeline/pl_load_warehouse.json"
    return {a["name"]: a for a in json.loads(files[name])["properties"]["activities"]}


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_pipeline_copy_paging_and_mapping(web, target):
    api, base = web
    api.auth = "api_key_header"
    found = probe(Probe(url=base + "/orders?page=1&limit=3&updated_since=x",
                        auth=auth_of("api_key_header")))
    files = bundle(project(found, target, "pipeline", {"api": "changes"}))
    acts = activities(files, target == "fabric")
    copy = next(a for n, a in acts.items() if n.startswith("Copy") and n.endswith("__orders"))
    source = copy["typeProperties"]["source"]
    assert source["type"] == "RestSource" and source["requestMethod"] == "GET"
    assert source["paginationRules"] == {"AbsoluteUrl.{page}": "RANGE:1::1",
                                         "EndCondition:$.data": "Empty"}
    mapping = copy["typeProperties"]["translator"]
    assert mapping["collectionReference"] == "$['data']"
    assert {"source": {"path": "['customer']['name']"}, "sink": {"name": "customer_name"}} \
        in mapping["mappings"]
    assert "preCopyScript" not in copy["typeProperties"]["sink"]    # changes are added
    assert any(n.startswith("Newest in") for n in acts)
    everything = json.dumps(files)
    assert "updated_since=" in everything and "limit=3&page={page}" in everything
    assert KEY not in everything
    if target == "fabric":
        assert "@param" not in everything
    # The lines sit inside each order: no copy, and the zip says so and ships the loader.
    assert not any(n.endswith("orders_line") for n in acts)
    assert "The pipeline does not load these tables" in files["README.md"]
    assert "sources/load_api.py" in files and "'only': ['orders_line']" in files["sources/load_api.py"]
    if target == "tsql":
        linked = json.loads(files["pipeline/adf/linkedService/ls_src_api.json"])["properties"]
        assert linked["type"] == "RestService"
        key = linked["typeProperties"]["authHeaders"]["X-Api-Key"]
        assert key["type"] == "AzureKeyVaultSecret" and key["secretName"] == "{{src_api_api_key_secret}}"


def test_child_loader_beside_a_pipeline_reads_everything(web):
    found = probe(Probe(url=web[1] + "/orders?page=1&updated_since=x"))
    files = bundle(project(found, "tsql", "pipeline", {"api": "changes"}))
    assert "'full': True, 'since': None" in " ".join(files["sources/load_api.py"].split())


def test_cursor_paging_with_a_page_size(web):
    web[0].mode = "cursor"
    found = probe(Probe(url=web[1] + "/orders?limit=3"))
    assert found["rows"] == 7 and found["paging"]["size"] == 3


def test_pipeline_lines_of_a_single_record_are_copied(web):
    found = probe(Probe(url=web[1] + "/one"))
    files = bundle(project(found, "tsql", "pipeline"))
    acts = activities(files)
    lines = next(a for n, a in acts.items() if n.endswith("one_line"))
    mapping = lines["typeProperties"]["translator"]
    assert mapping["collectionReference"] == "$['lines']"
    assert {"source": {"path": "$['id']"}, "sink": {"name": "one_id"}} in mapping["mappings"]
    assert "sources/load_api.py" not in files


def test_step_5_tests_the_design_on_live_rows(web):
    api, base = web
    api.auth = "bearer"
    found = probe(Probe(url=base + "/orders?page=1", auth=auth_of("bearer")))
    got = client_app.post("/api/sample/rest", json={"source": "api", "config": found["config"],
                                                    "secret": KEY})
    assert got.status_code == 200 and KEY not in got.text
    rows = got.json()
    assert len(rows["api.api.orders_line"]["rows"]) == 14
    report = client_app.post("/api/test", json={
        "project": project(found).model_dump(by_alias=True, mode="json"), "samples": rows})
    assert report.status_code == 200, report.text
    silver = {t["name"]: t["rows"] for t in report.json()["tables"] if t["layer"] == "silver"}
    assert sorted(silver.values()) == [7, 14], report.json()["issues"]
    assert all(s["ok"] for s in report.json()["steps"])
