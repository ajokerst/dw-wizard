"""LLM detection, ranking and review, against fake Ollama / LM Studio servers."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dwwizard import llm_detect, llm_refine
from dwwizard.api import app
from dwwizard.ingest.csv_schema import parse_csv_file
from dwwizard.llm_detect import Hardware, LlmModel, rank
from dwwizard.models import Schema
from dwwizard.suggest import suggest

ROOT = Path(__file__).parent.parent
GB = 1024 ** 3


class FakeRuntime:
    """Tiny HTTP server that answers like Ollama or LM Studio and records requests."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.requests: list[tuple[str, str, dict]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                outer.requests.append((self.command, self.path, body, dict(self.headers)))
                route = outer.routes.get((self.command, self.path))
                if route is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                status, payload = route(body) if callable(route) else (200, route)
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _reply

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


REVIEW = {"changes": [{"table": "Invoices", "kind": "dimension", "reason": "test"},
                      {"table": "NoSuchTable", "kind": "fact", "reason": "invented"}],
          "questions": ["Is Loads one row per trip?"]}


@pytest.fixture
def ollama():
    rt = FakeRuntime({
        ("GET", "/api/tags"): {"models": [
            {"name": "qwen3:14b", "size": int(9.3 * GB),
             "details": {"family": "qwen3", "parameter_size": "14.8B",
                         "quantization_level": "Q4_K_M"}},
            {"name": "llama3.2:3b", "size": int(2.0 * GB),
             "details": {"family": "llama", "parameter_size": "3.2B",
                         "quantization_level": "Q4_K_M"}},
            {"name": "nomic-embed-text:latest", "size": int(0.3 * GB),
             "details": {"family": "nomic-bert", "parameter_size": "137M"}},
            {"name": "llama3.3:70b", "size": int(43 * GB),
             "details": {"family": "llama", "parameter_size": "70.6B",
                         "quantization_level": "Q4_K_M"}}]},
        ("GET", "/api/ps"): {"models": [{"name": "llama3.2:3b"}]},
        ("POST", "/api/chat"): {"message": {"role": "assistant", "content": json.dumps(REVIEW)}},
    })
    yield rt
    rt.close()


@pytest.fixture
def lmstudio():
    rt = FakeRuntime({
        ("GET", "/api/v0/models"): {"data": [
            {"id": "qwen2.5-7b-instruct", "type": "llm", "arch": "qwen2",
             "quantization": "Q4_K_M", "state": "loaded", "max_context_length": 32768},
            {"id": "text-embedding-nomic-embed-text-v1.5", "type": "embeddings"}]},
        ("POST", "/v1/chat/completions"): {"choices": [{"message": {
            "role": "assistant", "content": "Here you go:\n" + json.dumps(REVIEW)}}]},
    })
    yield rt
    rt.close()


@pytest.fixture
def machine(monkeypatch):
    """16 GB GPU, 32 GB RAM."""
    monkeypatch.setattr(llm_detect, "hardware",
                        lambda: Hardware(ram_gb=32, vram_gb=16, gpu="Test GPU"))


def _closed_port() -> str:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def demo():
    schema = parse_csv_file(str(ROOT / "dwwizard" / "samples" / "logistics_schema.csv"), "tms")
    return schema, suggest(parse_csv_file(str(ROOT / "dwwizard" / "samples" / "logistics_schema.csv"), "tms"))


# ---------------------------------------------------------------- detection
def test_detects_both_runtimes_and_recommends(monkeypatch, ollama, lmstudio, machine):
    monkeypatch.setenv("OLLAMA_HOST", ollama.url)
    monkeypatch.setenv("LMSTUDIO_HOST", lmstudio.url)
    d = llm_detect.detect()
    by = {p.id: p for p in d.providers}
    assert by["ollama"].reachable and by["lmstudio"].reachable
    names = [m.model for m in by["ollama"].models]
    assert "nomic-embed-text:latest" not in names                    # embeddings skipped
    assert [m.model for m in by["lmstudio"].models] == ["qwen2.5-7b-instruct"]
    big = next(m for m in by["ollama"].models if m.model == "llama3.3:70b")
    assert big.fits == "no"                                          # 43 GB on a 32 GB box
    assert d.recommended == "ollama:qwen3:14b"
    assert "fits in GPU memory" in d.explanation and "qwen3" in d.explanation


def test_no_llm_found(monkeypatch, machine):
    monkeypatch.setenv("OLLAMA_HOST", _closed_port())
    monkeypatch.setenv("LMSTUDIO_HOST", _closed_port())
    d = llm_detect.detect(timeout=0.5)
    assert d.recommended is None
    assert all(not p.reachable and p.error for p in d.providers)
    assert "No local LLM found" in d.explanation


def test_custom_openai_server_with_key(monkeypatch, machine):
    rt = FakeRuntime({("GET", "/v1/models"): {"data": [{"id": "gpt-oss-20b"},
                                                        {"id": "bge-small-en"}]}})
    try:
        monkeypatch.setenv("OLLAMA_HOST", _closed_port())
        monkeypatch.setenv("LMSTUDIO_HOST", _closed_port())
        d = llm_detect.detect(custom_url=rt.url, custom_key="sk-test", timeout=0.5)
        custom = next(p for p in d.providers if p.id == "custom")
        assert [m.model for m in custom.models] == ["gpt-oss-20b"]
        assert rt.requests[0][3].get("Authorization") == "Bearer sk-test"
        assert d.recommended == "custom:gpt-oss-20b"
    finally:
        rt.close()


def test_lmstudio_falls_back_to_openai_listing(monkeypatch, machine):
    rt = FakeRuntime({("GET", "/v1/models"): {"data": [{"id": "mistral-small-24b-instruct"}]}})
    try:
        monkeypatch.setenv("OLLAMA_HOST", _closed_port())
        monkeypatch.setenv("LMSTUDIO_HOST", rt.url)
        d = llm_detect.detect(timeout=0.5)
        lm = next(p for p in d.providers if p.id == "lmstudio")
        assert lm.reachable and lm.models[0].family == "mistral-small"
        assert lm.models[0].params_b == 24
    finally:
        rt.close()


# ---------------------------------------------------------------- ranking
def test_ranking_prefers_quality_and_fit():
    hw = Hardware(ram_gb=32, vram_gb=12)
    models = [LlmModel(id="a", provider="ollama", model="qwen3:14b", family="qwen3",
                       params_b=14.8, size_gb=9.3),
              LlmModel(id="b", provider="ollama", model="llama3.2:3b", family="llama3.2",
                       params_b=3.2, size_gb=2.0, loaded=True),
              LlmModel(id="c", provider="ollama", model="qwen3:32b", family="qwen3",
                       params_b=32, size_gb=20)]
    rank(models, hw)
    by = {m.id: m for m in models}
    assert by["a"].fits == "gpu" and by["c"].fits == "ram"
    assert by["a"].score > by["c"].score > by["b"].score   # GPU fit beats a slower bigger one


def test_small_context_is_penalized():
    hw = Hardware(ram_gb=32, vram_gb=16)
    m = [LlmModel(id="a", provider="lmstudio", model="qwen2.5-7b", family="qwen2.5",
                  params_b=7, size_gb=4.5, context=4096),
         LlmModel(id="b", provider="lmstudio", model="qwen2.5-7b-32k", family="qwen2.5",
                  params_b=7, size_gb=4.5, context=32768)]
    rank(m, hw, prompt_tokens=9000)
    assert m[1].score > m[0].score and "smaller than the prompt" in " ".join(m[0].reasons)


def test_family_table_is_editable(monkeypatch):
    from dwwizard import config
    base = config.settings()
    monkeypatch.setattr(llm_detect, "settings",
                        lambda: {**base, "llm": {"families": {"mymodel": 10}}})
    assert llm_detect.family_of("mymodel-7b") == "mymodel"
    assert llm_detect.families()["mymodel"] == 10


# ---------------------------------------------------------------- the review
def test_review_through_ollama_sizes_context_and_filters_reply(ollama):
    schema, sugg = demo()
    target = llm_refine.LlmTarget(provider="ollama", model="qwen3:14b", base_url=ollama.url)
    out = llm_refine.refine(schema, sugg, target)
    assert out["enabled"] and out["model"] == "qwen3:14b (ollama)"
    assert out["changes"] == [{"table": "Invoices", "kind": "dimension", "reason": "test"}]
    assert any("ignored" in q for q in out["questions"])           # invented table dropped
    call = next(r for r in ollama.requests if r[1] == "/api/chat")[2]
    assert call["format"] == "json" and call["options"]["num_ctx"] >= 8192
    assert call["stream"] is False
    assert call["think"] is False and call["options"]["num_predict"] == llm_detect.MAX_REPLY_TOKENS


def test_old_ollama_rejecting_think_flag_is_retried_without_it():
    def chat(body):
        if "think" in body:
            return 400, {"error": 'invalid request: unknown field "think"'}
        return 200, {"message": {"role": "assistant", "content": json.dumps(REVIEW)}}
    rt = FakeRuntime({("POST", "/api/chat"): chat})
    try:
        schema, sugg = demo()
        out = llm_refine.refine(schema, sugg, llm_refine.LlmTarget(
            provider="ollama", model="qwen3:8b", base_url=rt.url))
        assert "error" not in out and out["changes"][0]["table"] == "Invoices"
        assert ["think" in r[2] for r in rt.requests] == [True, False]
    finally:
        rt.close()


def test_thinking_text_is_stripped_before_parsing():
    thought = '<think>Maybe {"changes": [{"table": "Orders", "kind": "lookup"}]}? No.</think>\n'
    rt = FakeRuntime({("POST", "/v1/chat/completions"): {"choices": [{"message": {
        "role": "assistant", "content": thought + json.dumps(REVIEW)}}]}})
    try:
        schema, sugg = demo()
        out = llm_refine.refine(schema, sugg, llm_refine.LlmTarget(
            provider="lmstudio", model="qwen3-8b", base_url=rt.url))
        assert [c["table"] for c in out["changes"]] == ["Invoices"]
        assert rt.requests[0][2]["max_tokens"] == llm_detect.MAX_REPLY_TOKENS
    finally:
        rt.close()
    assert llm_detect.strip_thinking("<think>never finished {") == ""


def test_review_through_lmstudio(lmstudio):
    schema, sugg = demo()
    out = llm_refine.refine(schema, sugg, llm_refine.LlmTarget(
        provider="lmstudio", model="qwen2.5-7b-instruct", base_url=lmstudio.url))
    assert out["changes"][0]["kind"] == "dimension" and "error" not in out


def test_review_runtime_down_keeps_rules():
    schema, sugg = demo()
    out = llm_refine.refine(schema, sugg, llm_refine.LlmTarget(
        provider="ollama", model="x", base_url=_closed_port()))
    assert out["enabled"] and out["changes"] == [] and out["error"]


def test_prompt_is_metadata_only_and_compact():
    raw = json.loads((ROOT / "tests" / "fixtures" / "wwi_schema.json").read_text())
    schema = Schema(**raw["schema"])
    sugg = suggest(Schema(**raw["schema"]))
    prompt = llm_refine.build_prompt(schema, sugg)
    data = json.loads(prompt)
    tables = {t["table"] for t in data["metadata"]}
    assert not any(t.endswith("_Archive") for t in tables)          # history copies out
    assert "LastEditedBy" not in prompt and "ValidFrom" not in prompt   # audit out
    assert set(data) == {"metadata", "current", "header_line_pairs", "notes"}   # no rows, ever
    assert llm_refine.prompt_tokens(schema, sugg) < 12000


# ---------------------------------------------------------------- API
def test_api_detect_and_review(monkeypatch, ollama, machine):
    monkeypatch.setenv("OLLAMA_HOST", ollama.url)
    monkeypatch.setenv("LMSTUDIO_HOST", _closed_port())
    c = TestClient(app)
    schema, sugg = demo()
    body = {"schema": json.loads(schema.model_dump_json()),
            "suggestions": json.loads(sugg.model_dump_json())}
    d = c.post("/api/llm/detect", json=body).json()
    assert d["recommended"] == "ollama:qwen3:14b"
    r = c.post("/api/llm/review", json={**body, "target": {
        "provider": "ollama", "model": "qwen3:14b", "base_url": ollama.url}}).json()
    assert r["changes"][0]["table"] == "Invoices"
    off = c.post("/api/llm/review", json=body).json()           # no target, no Anthropic key
    if not __import__("os").getenv("ANTHROPIC_API_KEY"):
        assert off["enabled"] is False


# ---------------------------------------------------------------- current picks and grain
def test_review_sees_current_picks_and_drops_no_op_changes():
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from test_grain import CSV
    from dwwizard.ingest.csv_schema import parse_csv_text
    schema = parse_csv_text(CSV)
    sugg = suggest(parse_csv_text(CSV))
    reply = {"changes": [{"table": "invoice_lines", "kind": "fact", "reason": "already"},
                         {"table": "app_settings", "kind": "exclude", "reason": "settings"},
                         {"table": "customers", "kind": "dimension", "reason": "now dim"}],
             "grain": [{"line": "invoice_lines", "choice": "line", "reason": "already"},
                       {"line": "invoice_lines", "choice": "both", "reason": "keep freight"},
                       {"line": "payments", "choice": "header", "reason": "not a pair"}],
             "questions": []}
    seen = {}

    def chat(body):
        seen["prompt"] = json.loads(body["messages"][1]["content"])
        return 200, {"message": {"role": "assistant", "content": json.dumps(reply)}}
    rt = FakeRuntime({("POST", "/api/chat"): chat})
    try:
        out = llm_refine.refine(
            schema, sugg, llm_refine.LlmTarget(provider="ollama", model="m", base_url=rt.url),
            overrides={"erp.dbo.customers": "lookup"})
    finally:
        rt.close()
    cur = {c["table"]: c["kind"] for c in seen["prompt"]["current"]}
    assert cur["customers"] == "lookup"                                  # your change was sent
    assert seen["prompt"]["header_line_pairs"] == [
        {"header": "invoices", "line": "invoice_lines", "grain": "line",
         "header_only_amounts": ["freight_amount"]}]
    assert [(c["table"], c["kind"]) for c in out["changes"]] == [
        ("app_settings", "exclude"), ("customers", "dimension")]
    assert [(g["line"], g["choice"]) for g in out["grain"]] == [("invoice_lines", "both")]
    assert out["unchanged"] == 2
    assert any("ignored" in q for q in out["questions"])                 # payments is no pair


def test_api_review_passes_overrides_and_grain(monkeypatch):
    got = {}

    def fake_refine(schema, suggestions, target, overrides, grain_choices):
        got.update(overrides=overrides, grain=grain_choices)
        return {"enabled": False, "changes": [], "grain": [], "questions": []}
    monkeypatch.setattr(llm_refine, "refine", fake_refine)
    schema, sugg = demo()
    r = TestClient(app).post("/api/llm/review", json={
        "schema": schema.model_dump(by_alias=True), "suggestions": sugg.model_dump(),
        "kind_overrides": {"tms.dbo.tags": "dimension"}, "grain_choices": {"x": "both"}})
    assert r.status_code == 200
    assert got == {"overrides": {"tms.dbo.tags": "dimension"}, "grain": {"x": "both"}}
