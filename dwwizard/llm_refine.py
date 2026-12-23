"""Optional LLM review of the rules engine output (step 2).

The rules engine always runs first. The review only sends table and column
METADATA (names, types, keys) plus the proposal, never row data.

Where it runs:
  a detected local model (Ollama, LM Studio) or an OpenAI-compatible server,
  picked in step 2 (see llm_detect.py), or
  Anthropic, when ANTHROPIC_API_KEY is set on the server and no local model is picked.
"""
from __future__ import annotations

import json
import os
from typing import Optional

from pydantic import BaseModel

from . import llm_detect
from .models import Schema, Suggestions
from .suggest import is_audit

MODEL = os.getenv("DW_WIZARD_MODEL", "claude-sonnet-5-5")
KINDS = {"fact", "dimension", "lookup", "bridge", "exclude"}
GRAINS = {"line", "allocate", "header", "both", "separate"}

SYSTEM = (
    "You are a Kimball dimensional modeling reviewer. You receive bronze table "
    "metadata, the CURRENT design and header/line table pairs. Columns are written "
    "name:type, with 'pk' for primary key and '->table' for a foreign key. "
    "Table kinds: fact, dimension, lookup, bridge, or exclude (not business data, "
    "e.g. application settings or raw sensor feeds). For each header/line pair the "
    "grain is one of: line (one fact row per line, header dimensions copied onto lines), "
    "allocate (like line, plus header-only amounts shared out across the lines), "
    "header (one row per header, line amounts summed), both (two facts), separate "
    "(two facts, no copying). Return JSON only: "
    '{"changes":[{"table":str,"kind":str,"reason":str}],'
    '"grain":[{"line":str,"choice":str,"reason":str}],"questions":[str]}. '
    "Only list a change when it DIFFERS from the current kind or grain; an empty list is a "
    "good answer. Give a concrete reason tied to the columns. Put anything you cannot "
    "decide from metadata alone in questions, and do not ask what the metadata already shows."
)


class LlmTarget(BaseModel):
    """Which model to use, as picked in step 2. The API key is never stored."""
    provider: str                   # ollama | lmstudio | custom
    model: str
    base_url: str
    api_key: Optional[str] = None


def current_kinds(suggestions: Suggestions, overrides: Optional[dict] = None) -> dict[str, str]:
    """Kind per table key, with the user's step 2 changes applied."""
    out = {}
    for s in suggestions.tables:
        k = (overrides or {}).get(s.key) or s.kind
        out[s.key] = k.value if hasattr(k, "value") else str(k)
    return out


def build_prompt(schema: Schema, suggestions: Suggestions, overrides: Optional[dict] = None,
                 grain_choices: Optional[dict] = None) -> str:
    """Compact metadata: audit columns and history copies are left out."""
    by_table = {s.key: s for s in suggestions.tables}
    kinds = current_kinds(suggestions, overrides)
    skip = {s.key for s in suggestions.tables if s.history_of}
    meta = []
    for t in schema.tables:
        key = f"{t.source}.{t.schema_name}.{t.name}".lower()
        if key in skip:
            continue
        cols = []
        for c in t.columns:
            if is_audit(c):
                continue
            tag = c.name + ":" + c.data_type + (" pk" if c.is_primary_key else "") + \
                (f" ->{c.foreign_key.ref_table}" if c.foreign_key else "")
            cols.append(tag)
        meta.append({"table": t.name, "columns": cols})
    current = [{"table": s.table, "kind": kinds[k], "confidence": s.confidence,
                "why": s.reasons[:3]} for k, s in by_table.items() if k not in skip]
    pairs = [{"header": hl.header_table, "line": hl.line_table,
              "grain": (grain_choices or {}).get(hl.line, "line"),
              "header_only_amounts": hl.header_measures}
             for hl in suggestions.header_lines
             if kinds.get(hl.header) == "fact" and kinds.get(hl.line) == "fact"]
    notes = [n for n in suggestions.notes
             if not n.startswith(("Left out", "Inferred")) and "line table of" not in n]
    return json.dumps({"metadata": meta, "current": current, "header_line_pairs": pairs,
                       "notes": notes}, separators=(",", ":"))


def prompt_tokens(schema: Schema, suggestions: Suggestions) -> int:
    """Rough token count (about 3.5 characters per token for this kind of JSON)."""
    return int((len(SYSTEM) + len(build_prompt(schema, suggestions))) / 3.5)


def parse_reply(text: str, known_tables: set[str], current: Optional[dict[str, str]] = None,
                pair_lines: Optional[dict[str, str]] = None) -> dict:
    """Keep only valid changes that differ from the current design.

    current: lowercase table name -> current kind. pair_lines: lowercase line table
    name -> current grain choice.
    """
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("model reply did not contain a JSON object")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model reply was not a JSON object")
    changes, grain, dropped, same = [], [], 0, 0
    for c in data.get("changes") or []:
        if not isinstance(c, dict):
            dropped += 1
            continue
        kind = str(c.get("kind", "")).lower().strip()
        table = str(c.get("table", "")).strip()
        if kind not in KINDS or table.lower() not in known_tables:
            dropped += 1          # invented tables or kinds are not passed on
            continue
        if current and current.get(table.lower()) == kind:
            same += 1             # already so: not a change
            continue
        changes.append({"table": table, "kind": kind, "reason": str(c.get("reason", ""))})
    for g in data.get("grain") or []:
        if not isinstance(g, dict):
            continue
        line = str(g.get("line", "")).strip()
        choice = str(g.get("choice", "")).lower().strip()
        if choice not in GRAINS or line.lower() not in (pair_lines or {}):
            dropped += 1
            continue
        if pair_lines[line.lower()] == choice:
            same += 1
            continue
        grain.append({"line": line, "choice": choice, "reason": str(g.get("reason", ""))})
    questions = [str(q) for q in (data.get("questions") or []) if str(q).strip()]
    if dropped:
        questions.append(f"({dropped} proposed change(s) named a table, type or grain that "
                         "does not exist and were ignored.)")
    return {"changes": changes, "grain": grain, "questions": questions, "unchanged": same}


def refine(schema: Schema, suggestions: Suggestions,
           target: Optional[LlmTarget] = None, overrides: Optional[dict] = None,
           grain_choices: Optional[dict] = None) -> dict:
    known = {t.name.lower() for t in schema.tables}
    kinds = current_kinds(suggestions, overrides)
    current = {s.table.lower(): kinds[s.key] for s in suggestions.tables}
    pair_lines = {hl.line_table.lower(): (grain_choices or {}).get(hl.line, "line")
                  for hl in suggestions.header_lines
                  if kinds.get(hl.header) == "fact" and kinds.get(hl.line) == "fact"}
    prompt = build_prompt(schema, suggestions, overrides, grain_choices)
    used = None
    try:
        if target is not None:
            used = f"{target.model} ({target.provider})"
            text = llm_detect.chat(target.provider, target.base_url, target.model, SYSTEM,
                                   prompt, api_key=target.api_key)
        elif os.getenv("ANTHROPIC_API_KEY"):
            used = f"{MODEL} (Anthropic)"
            import anthropic  # imported lazily so the package works without it

            client = anthropic.Anthropic()
            msg = client.messages.create(model=MODEL, max_tokens=2000, system=SYSTEM,
                                         messages=[{"role": "user", "content": prompt}])
            text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        else:
            return {"enabled": False, "changes": [], "grain": [], "questions": [], "model": None}
        result = parse_reply(text, known, current, pair_lines)
    except Exception as e:  # runtime or parsing failure: keep the rules result and say why
        return {"enabled": True, "changes": [], "grain": [], "questions": [], "model": used,
                "error": f"{type(e).__name__}: {str(e)[:300]}"}
    return {"enabled": True, "model": used, **result}
