"""Find the LLMs available to this machine and recommend one for the step 2 review.

Looks for:
  Ollama     OLLAMA_HOST or http://localhost:11434   (GET /api/tags, /api/ps)
  LM Studio  LMSTUDIO_HOST or http://localhost:1234  (GET /api/v0/models, else /v1/models)
  Custom     any OpenAI-compatible base URL the user types (GET <base>/v1/models)

Ranking is a built-in table of model families (editable in config.toml under
[llm.families]) plus model size and whether it fits in GPU memory or RAM.
Nothing here sends schema data; it only lists models. The review itself
(llm_refine.py) sends table and column metadata, never rows.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import platform
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from pydantic import BaseModel, Field

from .config import settings

# Quality for schema / structured reasoning, 0 to 10. Longest matching key wins.
# Override or extend in config.toml: [llm.families] qwen3 = 9
DEFAULT_FAMILIES: dict[str, float] = {
    "gpt-oss": 9, "qwen3": 9, "deepseek-v3": 9, "qwen2.5": 8, "llama4": 8, "llama3.3": 8,
    "deepseek-r1": 7, "llama3.1": 7, "gemma3": 7, "mistral-small": 7, "phi4": 7,
    "mistral-large": 8, "qwq": 7, "command-r": 6, "granite3": 6, "gemma2": 6,
    "mistral-nemo": 6, "qwen2.5-coder": 6, "qwen3-coder": 7, "llama3.2": 5, "llama3": 6,
    "mistral": 5, "phi3": 5, "qwen2": 6, "gemma": 4, "llama2": 3, "codellama": 3,
    "starcoder": 2, "tinyllama": 1,
}
NOT_CHAT = re.compile(r"embed|bge-|minilm|rerank|e5-|clip|whisper|tts|bert", re.I)
PARAMS = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[bB](?![a-zA-Z])")
# approximate GB per billion parameters for common quantizations
GB_PER_B = [("q2", 0.4), ("q3", 0.5), ("q4", 0.6), ("q5", 0.72), ("q6", 0.85),
            ("q8", 1.1), ("int8", 1.1), ("fp16", 2.1), ("f16", 2.1), ("bf16", 2.1),
            ("fp32", 4.2), ("f32", 4.2), ("mxfp4", 0.55), ("4bit", 0.6), ("8bit", 1.1)]


class Hardware(BaseModel):
    ram_gb: Optional[float] = None
    vram_gb: Optional[float] = None
    gpu: Optional[str] = None


class LlmModel(BaseModel):
    id: str                         # provider:model, unique
    provider: str                   # ollama | lmstudio | custom
    model: str                      # name the provider expects
    family: Optional[str] = None
    params_b: Optional[float] = None
    size_gb: Optional[float] = None
    quantization: Optional[str] = None
    context: Optional[int] = None
    loaded: bool = False
    fits: str = "unknown"           # gpu | ram | no | unknown
    score: float = 0
    reasons: list[str] = Field(default_factory=list)


class Provider(BaseModel):
    id: str
    name: str
    base_url: str
    reachable: bool = False
    error: Optional[str] = None
    models: list[LlmModel] = Field(default_factory=list)


class Detection(BaseModel):
    providers: list[Provider]
    hardware: Hardware
    recommended: Optional[str] = None       # LlmModel.id
    explanation: str = ""
    anthropic_key: bool = False


# ---------------------------------------------------------------- http
def http_json(url: str, data: Any = None, timeout: float = 2.0,
              api_key: Optional[str] = None) -> Any:
    """GET (or POST when data is given) and parse JSON. Raises on any failure."""
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body else "GET")
    req.add_header("Content-Type", "application/json")
    if api_key:
        req.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(req, timeout=timeout) as resp:      # noqa: S310 (local URLs)
        return json.loads(resp.read().decode("utf-8"))


def normalize_url(url: str, default_port: int = 0) -> str:
    """'0.0.0.0:11434', 'localhost', ':1234', 'http://box:1234/v1' -> full http(s) URL."""
    u = url.strip().rstrip("/")
    if u.startswith(":"):
        u = "localhost" + u
    if not re.match(r"^https?://", u):
        u = "http://" + u
    parts = urllib.parse.urlsplit(u)
    host = parts.hostname or "localhost"
    if host == "0.0.0.0":
        host = "localhost"
    port = parts.port or (default_port or None)
    netloc = f"{host}:{port}" if port else host
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def openai_base(url: str) -> str:
    """Base URL that ends in /v1 (accepts it with or without)."""
    u = url.rstrip("/")
    return u if u.endswith("/v1") else u + "/v1"


# ---------------------------------------------------------------- hardware
def hardware() -> Hardware:
    hw = Hardware()
    try:
        if platform.system() == "Windows":
            class MemoryStatus(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong),
                            ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong),
                            ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong),
                            ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MemoryStatus()
            m.dwLength = ctypes.sizeof(MemoryStatus)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))  # type: ignore[attr-defined]
            hw.ram_gb = round(m.ullTotalPhys / 1024 ** 3, 1)
        elif os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo") as f:
                kb = int(next(line for line in f if line.startswith("MemTotal")).split()[1])
            hw.ram_gb = round(kb / 1024 ** 2, 1)
        elif platform.system() == "Darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True,
                                 text=True, timeout=3).stdout
            hw.ram_gb = round(int(out) / 1024 ** 3, 1)
            hw.vram_gb = hw.ram_gb          # Apple silicon: unified memory
    except Exception:
        pass
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.run([smi, "--query-gpu=name,memory.total",
                                  "--format=csv,noheader,nounits"], capture_output=True,
                                 text=True, timeout=4).stdout.strip().splitlines()
            if out:
                names, mib = zip(*[(p.split(",")[0].strip(), float(p.split(",")[1]))
                                   for p in out if "," in p])
                hw.gpu = ", ".join(names)
                hw.vram_gb = round(max(mib) / 1024, 1)       # one model runs on one GPU
        except Exception:
            pass
    return hw


# ---------------------------------------------------------------- model facts
def families() -> dict[str, float]:
    table = dict(DEFAULT_FAMILIES)
    table.update({k.lower(): float(v) for k, v in
                  settings().get("llm", {}).get("families", {}).items()})
    return table


def family_of(name: str, hint: Optional[str] = None) -> Optional[str]:
    """Longest known family key found in the model name (or the provider's hint)."""
    text = (name + " " + (hint or "")).lower().replace("_", "-")
    flat = text.replace("-", "").replace(".", "")
    best = None
    for key in families():
        k_flat = key.replace("-", "").replace(".", "")
        if key in text or k_flat in flat:
            if best is None or len(key) > len(best):
                best = key
    return best


def params_from(text: str) -> Optional[float]:
    found = [float(m) for m in PARAMS.findall(text or "")]
    found = [f for f in found if 0.1 <= f <= 1000]
    return max(found) if found else None


def size_estimate(params_b: Optional[float], quant: Optional[str]) -> Optional[float]:
    if not params_b:
        return None
    q = (quant or "q4").lower()
    per = next((v for k, v in GB_PER_B if k in q), 0.6)
    return round(params_b * per, 1)


# ---------------------------------------------------------------- providers
def _ollama(base: str, timeout: float) -> Provider:
    p = Provider(id="ollama", name="Ollama", base_url=base)
    try:
        tags = http_json(f"{base}/api/tags", timeout=timeout)
        p.reachable = True
    except Exception as e:
        p.error = _why(e)
        return p
    loaded = set()
    try:
        loaded = {m.get("name") for m in http_json(f"{base}/api/ps", timeout=timeout)
                  .get("models", [])}
    except Exception:
        pass
    for m in tags.get("models", []):
        name = m.get("name") or m.get("model") or ""
        det = m.get("details") or {}
        if NOT_CHAT.search(name) or NOT_CHAT.search(det.get("family") or ""):
            continue
        p.models.append(LlmModel(
            id=f"ollama:{name}", provider="ollama", model=name,
            family=family_of(name, det.get("family")),
            params_b=params_from(det.get("parameter_size", "")) or params_from(name),
            size_gb=round(m["size"] / 1024 ** 3, 1) if m.get("size") else None,
            quantization=det.get("quantization_level"), loaded=name in loaded))
    return p


def _openai_models(p: Provider, base: str, timeout: float, api_key: Optional[str]) -> None:
    data = http_json(f"{openai_base(base)}/models", timeout=timeout, api_key=api_key)
    p.reachable = True
    for m in data.get("data", []):
        mid = m.get("id", "")
        if not mid or NOT_CHAT.search(mid):
            continue
        params = params_from(mid)
        quant = next((q for q, _ in GB_PER_B if q in mid.lower()), None)
        p.models.append(LlmModel(id=f"{p.id}:{mid}", provider=p.id, model=mid,
                                 family=family_of(mid), params_b=params, quantization=quant,
                                 size_gb=size_estimate(params, quant)))


def _lmstudio(base: str, timeout: float) -> Provider:
    p = Provider(id="lmstudio", name="LM Studio", base_url=base)
    try:            # native listing has type, quantization, context and load state
        data = http_json(f"{base}/api/v0/models", timeout=timeout)
        p.reachable = True
        for m in data.get("data", []):
            mid = m.get("id", "")
            if m.get("type") in ("embeddings", "embedding") or NOT_CHAT.search(mid):
                continue
            params = params_from(mid)
            quant = m.get("quantization")
            p.models.append(LlmModel(
                id=f"lmstudio:{mid}", provider="lmstudio", model=mid,
                family=family_of(mid, m.get("arch")), params_b=params, quantization=quant,
                size_gb=size_estimate(params, quant), context=m.get("max_context_length"),
                loaded=m.get("state") == "loaded"))
        return p
    except Exception:
        pass
    try:
        _openai_models(p, base, timeout, None)
    except Exception as e:
        p.error = _why(e)
    return p


def _custom(base: str, timeout: float, api_key: Optional[str]) -> Provider:
    p = Provider(id="custom", name="OpenAI-compatible server", base_url=base)
    try:
        _openai_models(p, base, timeout, api_key)
    except Exception as e:
        p.error = _why(e)
    return p


def _why(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError, OSError)):
        return "not running or not reachable"
    return f"{type(e).__name__}: {str(e)[:120]}"


# ---------------------------------------------------------------- ranking
def rank(models: list[LlmModel], hw: Hardware, prompt_tokens: int = 0) -> None:
    """Score each model in place. Higher is better; 'no' fit is never recommended."""
    table = families()
    for m in models:
        reasons = []
        quality = table.get(m.family or "", 5.0)
        reasons.append(f"{m.family or 'unknown family'}: {quality:g}/10 for structured "
                       "schema reasoning")
        score = quality * 10
        if m.params_b:
            score += min(math.log2(max(m.params_b, 1)), math.log2(72)) * 5
            reasons.append(f"{m.params_b:g}B parameters")
        need = (m.size_gb or size_estimate(m.params_b, m.quantization) or 0) * 1.2
        if need and hw.vram_gb and need <= hw.vram_gb:
            m.fits = "gpu"
            score += 15
            reasons.append(f"fits in GPU memory (~{need:.0f} of {hw.vram_gb:g} GB)")
        elif need and hw.ram_gb and need <= (hw.vram_gb or 0) + hw.ram_gb * 0.6:
            m.fits = "ram"      # split between GPU and system RAM, or CPU only
            where = "partly from system RAM" if hw.vram_gb else "from system RAM"
            reasons.append(f"runs {where} (~{need:.0f} GB); slower")
        elif need and (hw.vram_gb or hw.ram_gb):
            m.fits = "no"
            score -= 100
            reasons.append(f"needs ~{need:.0f} GB, more than this machine has")
        if m.loaded:
            score += 3
            reasons.append("already loaded")
        if m.context and prompt_tokens and m.context < prompt_tokens:
            score -= 30
            reasons.append(f"context {m.context} tokens is smaller than the prompt "
                           f"(~{prompt_tokens})")
        if re.search(r"(^|[-:_])base([-:_]|$)", m.model.lower()):
            score -= 20
            reasons.append("base model (not instruction tuned)")
        m.score = round(score, 1)
        m.reasons = reasons


def detect(custom_url: Optional[str] = None, custom_key: Optional[str] = None,
           prompt_tokens: int = 0, timeout: float = 2.0) -> Detection:
    providers = [
        _ollama(normalize_url(os.getenv("OLLAMA_HOST", "http://localhost:11434"), 11434),
                timeout),
        _lmstudio(normalize_url(os.getenv("LMSTUDIO_HOST", "http://localhost:1234"), 1234),
                  timeout),
    ]
    if custom_url:
        providers.append(_custom(normalize_url(custom_url, 0), timeout, custom_key))
    hw = hardware()
    every = [m for p in providers for m in p.models]
    rank(every, hw, prompt_tokens)
    for p in providers:
        p.models.sort(key=lambda m: -m.score)
    best = max((m for m in every if m.fits != "no"), key=lambda m: m.score, default=None)
    explanation = ""
    if best:
        explanation = f"{best.model} on {best.provider}: " + "; ".join(best.reasons)
    elif every:
        explanation = "Models were found, but none fits in this machine's memory."
    else:
        explanation = "No local LLM found. The rules-based suggestions are unchanged."
    return Detection(providers=providers, hardware=hw, recommended=best.id if best else None,
                     explanation=explanation,
                     anthropic_key=bool(os.getenv("ANTHROPIC_API_KEY")))


# ---------------------------------------------------------------- the call
MAX_REPLY_TOKENS = 4096
def chat(provider: str, base_url: str, model: str, system: str, user: str,
         api_key: Optional[str] = None, timeout: float = 600.0) -> str:
    """One chat completion; returns the reply text.

    Ollama uses its native /api/chat so the context window can be sized to the
    prompt (its default is small and silently cuts long prompts). LM Studio and
    custom servers use the OpenAI-compatible /v1/chat/completions.
    """
    if urllib.parse.urlsplit(base_url).scheme.lower() not in ("http", "https"):
        raise ValueError("the model server address must start with http:// or https://")
    if provider == "ollama":
        need = (len(system) + len(user)) // 3 + 2048
        num_ctx = min(max(8192, 1 << math.ceil(math.log2(need))), 131072)
        body = {
            "model": model, "stream": False, "format": "json",
            # think=False: thinking models (qwen3, deepseek-r1...) combined with a forced
            # JSON format can run on for many minutes. num_predict caps the reply.
            "think": False,
            "options": {"num_ctx": num_ctx, "temperature": 0.1, "num_predict": MAX_REPLY_TOKENS},
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}]}
        url = f"{base_url.rstrip('/')}/api/chat"
        try:
            data = http_json(url, timeout=timeout, data=body)
        except urllib.error.HTTPError as e:
            if e.code != 400:
                raise
            body.pop("think")        # older Ollama, or a model that rejects the flag
            data = http_json(url, timeout=timeout, data=body)
        return strip_thinking((data.get("message") or {}).get("content", ""))
    data = http_json(f"{openai_base(base_url)}/chat/completions", timeout=timeout,
                     api_key=api_key, data={
                         "model": model, "temperature": 0.1, "stream": False,
                         "max_tokens": MAX_REPLY_TOKENS,
                         "messages": [{"role": "system", "content": system},
                                      {"role": "user", "content": user}]})
    choices = data.get("choices") or [{}]
    return strip_thinking((choices[0].get("message") or {}).get("content", ""))


def strip_thinking(text: str) -> str:
    """Drop <think>...</think> blocks some models put before the answer."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I)
    if "<think>" in text.lower():                 # cut off mid-thought: nothing usable
        text = text[:text.lower().index("<think>")]
    return text.strip()
