"""The API is only for this computer, and typed or loaded text never becomes code."""
import ast
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from dwwizard.api import app, sample_schema
from dwwizard.design import build_design
from dwwizard.extras import missing_rows_script
from dwwizard.llm_detect import chat
from dwwizard.models import Column
from dwwizard.output import _dbt_sql, _notebook, build_bundle
from dwwizard.project import Check, Project, SourceInfo
from dwwizard.local_only import refusal
from dwwizard.sqlgen import finalize, gold_loads
from dwwizard.suggest import suggest


def demo(**kw) -> Project:
    schema = sample_schema()
    return Project(schema=schema, suggestions=suggest(schema), **kw)


@pytest.mark.parametrize("method,host,origin,ok", [
    ("GET", "localhost:8000", None, True),
    ("POST", "127.0.0.1:8000", "http://127.0.0.1:8000", True),
    ("POST", "[::1]:8000", "http://[::1]:8000", True),
    ("POST", "localhost:8000", "http://localhost:5173", True),
    ("GET", "evil.example:8000", None, False),                  # DNS rebinding
    ("POST", "localhost:8000", "https://evil.example", False),
    ("POST", "localhost:8000", "null", False),
])
def test_host_and_origin(method, host, origin, ok, monkeypatch):
    monkeypatch.delenv("DWW_ALLOWED_HOSTS", raising=False)
    assert (refusal(method, host, origin) is None) is ok


def test_cross_site_upload_is_refused():
    r = TestClient(app).post("/api/bronze/csv", files={"file": ("a.csv", b"x")},
                             headers={"Origin": "https://evil.example"})
    assert r.status_code == 403


def test_download_name_outside_latin_1():
    p = demo(output={"project_name": "plan \u2603"})
    r = TestClient(app).post("/api/output/zip",
                             json={"project": p.model_dump(by_alias=True, mode="json")})
    assert r.status_code == 200


def test_spark_notebook_sends_sql_unchanged():
    p = demo(target="spark", keys={"strategy": "hash"}, output={"output": "pipeline"})
    d = build_design(p)
    sent = []
    for cell in json.loads(_notebook(d, p))["cells"]:
        if cell["cell_type"] == "code":
            sent += [n.value.strip("\n") for n in ast.walk(ast.parse("".join(cell["source"])))
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    for _, statements in gold_loads(d):
        for s in statements:
            assert finalize(s.sql, "spark") in sent


def test_text_that_would_become_code_is_refused_or_flattened():
    with pytest.raises(ValidationError):
        Column(name="a\nDROP TABLE x", data_type="int")
    with pytest.raises(ValidationError):
        Check(id="../../x", table="gold.dim_date", kind="unique")
    c = Check(id="a", table="gold.dim_date", kind="unique", description="one\nimport os")
    assert c.description == "one import os"
    info = SourceInfo(kind="db", connection={"server": "s", "password": "hunter2"})
    assert info.connection == {"server": "s"}
    info = SourceInfo(kind="rest", connection={"server": "s\nDROP TABLE x", "auth": {
        "kind": "oauth2", "client_secret": "hunter2", "token_url": "https://a.example/t"}})
    assert info.connection == {"server": "s DROP TABLE x", "auth": {
        "kind": "oauth2", "token_url": "https://a.example/t"}}
    assert "{{ '{{' }}" in _dbt_sql("SELECT '{{ env_var(1) }}' AS x", "duckdb")


def test_zip_entries_stay_inside_the_folder():
    schema = sample_schema()
    for t in schema.tables:
        t.source = "../../up"
    p = Project(schema=schema, suggestions=suggest(schema), output={"output": "pipeline"})
    data, _ = build_bundle(p)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert not [n for n in z.namelist() if ".." in n.split("/")]


def test_missing_rows_script_keeps_names_and_compiles():
    schema = sample_schema()
    name = 'true """ false'
    for t in schema.tables:
        t.source = name
    p = Project(schema=schema, suggestions=suggest(schema),
                sources={name: {"kind": "db", "connection": {"kind": "sqlserver"}}})
    script = missing_rows_script(build_design(p), p)
    tree = ast.parse(script)
    tables = next(n.value for n in tree.body if isinstance(n, ast.Assign)
                  and n.targets[0].id == "TABLES")
    assert {t["source"] for t in ast.literal_eval(tables)} == {name}


def test_model_server_address_must_be_http():
    with pytest.raises(ValueError):
        chat("custom", "file:///etc/hostname", "m", "s", "u")
