"""Evaluation harness for the fact and dimension suggestions.

Each case under ``evaluation/`` has a source schema fixture and a small answer key
written from the reference warehouse (or from a reviewed design where no public target
exists).  The harness scores the rules engine with the metrics a dimensional-modelling review
proposal tracks:

* table type accuracy (fact / dimension / bridge / exclude)
* fact grain match
* measure additivity accuracy
* link recall (fact to dimension, including dimensions folded down from a header)
* conformed dimension match

Run it from the project root::

    python -m dwwizard.evaluate
    python -m dwwizard.evaluate --json --cases evaluation
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Optional

from .models import Schema, Suggestions, TableKind, TableSuggestion
from .suggest import suggest

KIND_MAP = {
    "fact": "fact",
    "dimension": "dim",
    "dim": "dim",
    "lookup": "dim",
    "bridge": "bridge",
    "unknown": "unknown",
    "exclude": "exclude",
}


def _norm_kind(kind: Any) -> str:
    value = kind.value if isinstance(kind, TableKind) else str(kind or "").lower()
    return KIND_MAP.get(value, value)


def load_schema(path: Path) -> Schema:
    data = json.loads(path.read_text(encoding="utf-8"))
    payload = data.get("schema", data)
    return Schema(**payload)


def load_case(path: Path) -> dict[str, Any]:
    case = json.loads(path.read_text(encoding="utf-8"))
    schema_path = Path(case["schema"])
    if not schema_path.is_absolute():
        schema_path = (path.parent / schema_path).resolve()
    case["_path"] = str(path)
    case["_schema_path"] = str(schema_path)
    case["_schema"] = load_schema(schema_path)
    return case


def _table_name(s: TableSuggestion) -> str:
    return s.table.lower()


def _link_target_name(link: Any) -> str:
    if link.dimension_key:
        return link.dimension_key.split(".")[-1].lower()
    return str(link.dimension or "").lower()


def effective_fact_links(sugg: Suggestions,
                         by_name: Optional[dict[str, TableSuggestion]] = None
                         ) -> dict[str, Counter[str]]:
    """Dimension links per fact table, with header links folded onto line facts.

    Only links whose target is a dimension or lookup are counted; links to other facts
    (headers, backorders) stay on the fact as degenerate dimensions and are not joins.
    A line table in a detected header/line pair inherits the header's dimension links,
    matching the default "one fact row per line, header folded in" grain.
    """
    by_name = by_name or {_table_name(t): t for t in sugg.tables}
    header_by_line = {p.line_table.lower(): p.header_table.lower()
                      for p in sugg.header_lines}

    def dim_links(s: TableSuggestion) -> Counter[str]:
        out: Counter[str] = Counter()
        for link in s.dimension_links:
            target = by_name.get(_link_target_name(link))
            if target is not None and _norm_kind(target.kind) == "dim":
                out[_table_name(target)] += 1
        return out

    result: dict[str, Counter[str]] = {}
    for s in sugg.tables:
        if _norm_kind(s.kind) != "fact":
            continue
        links = dim_links(s)
        header_name = header_by_line.get(_table_name(s))
        if header_name and header_name in by_name:
            links.update(dim_links(by_name[header_name]))
        result[_table_name(s)] = links
    return result


def _split_tables(sugg: Suggestions) -> dict[str, TableSuggestion]:
    return {_table_name(t): t for t in sugg.tables if not t.history_of}


def _rate(matched: int, total: int) -> float:
    return round(matched / total, 4) if total else 1.0


def evaluate_case(case: dict[str, Any], schema: Optional[Schema] = None) -> dict[str, Any]:
    schema = schema or case.get("_schema")
    if schema is None:
        raise ValueError("case has no loaded schema")
    # Suggestions mutate the schema (inferred keys/links), so use a fresh copy per run.
    schema = Schema(**schema.model_dump())
    sugg = suggest(schema)
    tables = _split_tables(sugg)
    by_name = {_table_name(t): t for t in sugg.tables}

    # ---- table type accuracy
    tt_total = tt_correct = 0
    tt_misses: list[dict[str, Any]] = []
    for table, spec in (case.get("tables") or {}).items():
        expected = _norm_kind(spec if isinstance(spec, str) else spec.get("kind"))
        if expected in ("ignore", "skip"):
            continue
        # archive/history copies are intentionally not labelled; if they are in the
        # key, compare their kind as exclude/unknown like any other table.
        got_s = tables.get(table.lower())
        got = _norm_kind(got_s.kind) if got_s is not None else "missing"
        tt_total += 1
        if got == expected:
            tt_correct += 1
        else:
            miss: dict[str, Any] = {"table": table, "expected": expected, "got": got}
            if isinstance(spec, dict) and spec.get("dw_table"):
                miss["dw_table"] = spec["dw_table"]
            tt_misses.append(miss)

    # ---- fact grain and measure additivity
    grain_total = grain_correct = 0
    grain_misses: list[dict[str, Any]] = []
    add_total = add_correct = 0
    add_misses: list[dict[str, Any]] = []
    facts = case.get("facts") or {}
    for table, spec in facts.items():
        if not isinstance(spec, dict):
            continue
        s = tables.get(table.lower())
        if "grain" in spec:
            expected_grain = sorted(str(c).lower() for c in spec["grain"])
            got_grain = sorted(str(c).lower() for c in (s.grain if s else []))
            grain_total += 1
            if got_grain == expected_grain:
                grain_correct += 1
            else:
                grain_misses.append({"table": table, "expected": spec["grain"],
                                     "got": (s.grain if s else [])})
        for measure, expected in (spec.get("measures_additivity") or {}).items():
            got = (s.measure_additivity.get(measure) if s else None)
            add_total += 1
            if got == expected:
                add_correct += 1
            else:
                add_misses.append({"table": table, "measure": measure,
                                   "expected": expected, "got": got})

    # ---- fact-to-dimension link recall
    actual_links = effective_fact_links(sugg, by_name)
    link_expected = link_matched = link_actual_total = 0
    link_misses: list[dict[str, Any]] = []
    link_extras: list[dict[str, Any]] = []
    for table, spec in facts.items():
        if not isinstance(spec, dict) or "links" not in spec:
            continue
        expected_links = {str(k).lower(): int(v) for k, v in spec["links"].items()}
        got_links = actual_links.get(table.lower(), Counter())
        for dim, count in expected_links.items():
            link_expected += count
            matched = min(count, got_links.get(dim, 0))
            link_matched += matched
            if matched < count:
                link_misses.append({"fact": table, "dimension": dim,
                                    "expected": count, "got": got_links.get(dim, 0)})
        for dim, count in got_links.items():
            link_actual_total += count
            if count > expected_links.get(dim, 0):
                link_extras.append({"fact": table, "dimension": dim,
                                    "expected": expected_links.get(dim, 0), "got": count})

    # ---- conformed dimensions (a dimension used by every listed process)
    conformed = case.get("conformed_dimensions") or {}
    conf_total = conf_matched = 0
    conf_misses: list[dict[str, Any]] = []
    for dim, expected_facts in conformed.items():
        dim_name = str(dim).lower()
        for fact in expected_facts:
            conf_total += 1
            got = actual_links.get(str(fact).lower(), Counter()).get(dim_name, 0)
            if got:
                conf_matched += 1
            else:
                conf_misses.append({"dimension": dim, "fact": fact})

    # ---- header/line pair detection (supporting detail, default line grain)
    expected_pairs = case.get("header_lines") or []
    actual_pairs = {(p.header_table.lower(), p.line_table.lower())
                    for p in sugg.header_lines}
    pair_total = len(expected_pairs)
    pair_matched = 0
    pair_misses = []
    for pair in expected_pairs:
        want = (str(pair[0]).lower(), str(pair[1]).lower())
        if want in actual_pairs:
            pair_matched += 1
        else:
            pair_misses.append({"expected": list(pair)})
    expected_pair_set = {(str(p[0]).lower(), str(p[1]).lower()) for p in expected_pairs}
    pair_extras = [{"header": h, "line": l}
                   for h, l in sorted(actual_pairs - expected_pair_set)]

    result: dict[str, Any] = {
        "name": case.get("name") or Path(case.get("_path", "case")).stem,
        "domain": case.get("domain"),
        "notes": case.get("notes"),
        "table_type": {
            "correct": tt_correct, "total": tt_total,
            "accuracy": _rate(tt_correct, tt_total), "misses": tt_misses,
        },
        "grain": {
            "correct": grain_correct, "total": grain_total,
            "accuracy": _rate(grain_correct, grain_total), "misses": grain_misses,
        },
        "measure_additivity": {
            "correct": add_correct, "total": add_total,
            "accuracy": _rate(add_correct, add_total), "misses": add_misses,
        },
        "links": {
            "matched": link_matched, "expected": link_expected,
            "actual": link_actual_total,
            "recall": _rate(link_matched, link_expected),
            "precision": _rate(link_matched, link_actual_total),
            "misses": link_misses, "extras": link_extras,
        },
        "conformed_dimensions": {
            "matched": conf_matched, "total": conf_total,
            "accuracy": _rate(conf_matched, conf_total), "misses": conf_misses,
        },
        "header_lines": {
            "matched": pair_matched, "total": pair_total,
            "recall": _rate(pair_matched, pair_total), "misses": pair_misses,
            "extras": pair_extras,
        },
    }
    metrics = [
        result["table_type"]["accuracy"],
        result["grain"]["accuracy"],
        result["measure_additivity"]["accuracy"],
        result["links"]["recall"],
        result["conformed_dimensions"]["accuracy"],
    ]
    result["overall"] = round(sum(metrics) / len(metrics), 4)
    return result


def evaluate_cases(cases_dir: Path) -> list[dict[str, Any]]:
    cases_dir = Path(cases_dir)
    paths = sorted(p for p in cases_dir.glob("*.json") if not p.name.startswith("_"))
    if not paths:
        raise FileNotFoundError(f"no evaluation cases found in {cases_dir}")
    return [evaluate_case(load_case(path)) for path in paths]


def format_markdown(results: list[dict[str, Any]]) -> str:
    lines = [
        "| Pair | Table type | Grain | Additivity | Link recall | Conformed dims | Overall |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        def pct(key: str) -> str:
            block = r[key]
            hit = block.get("correct", block.get("matched", 0))
            return f"{block['accuracy'] * 100:.1f}% ({hit}/{block['total']})"
        links = r["links"]
        lines.append(
            f"| {r['name']} | {pct('table_type')} | {pct('grain')} | "
            f"{pct('measure_additivity')} | "
            f"{links['recall'] * 100:.1f}% ({links['matched']}/{links['expected']}) | "
            f"{pct('conformed_dimensions')} | {r['overall'] * 100:.1f}% |"
        )
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Score the DW Wizard suggestions on the "
                                                 "evaluation set.")
    parser.add_argument("--cases", default="evaluation",
                        help="folder holding the answer-key JSON files (default: evaluation)")
    parser.add_argument("--json", action="store_true", help="print full JSON results")
    args = parser.parse_args(argv)
    cases_dir = Path(args.cases)
    if not cases_dir.is_absolute() and not cases_dir.exists():
        # Allow running from a subfolder of the project.
        root_candidate = Path(__file__).resolve().parent.parent / args.cases
        if root_candidate.exists():
            cases_dir = root_candidate
    try:
        results = evaluate_cases(cases_dir)
    except (FileNotFoundError, KeyError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(results, indent=2))
    else:
        print(format_markdown(results))
        for r in results:
            print()
            print(f"## {r['name']}")
            for title, key in (("Table type misses", "table_type"),
                               ("Grain misses", "grain"),
                               ("Additivity misses", "measure_additivity")):
                misses = r[key]["misses"]
                if misses:
                    print(f"- {title}: {len(misses)}")
                    for miss in misses[:12]:
                        print(f"  - {miss}")
                    if len(misses) > 12:
                        print(f"  - ... {len(misses) - 12} more")
            if r["links"]["misses"]:
                print(f"- Link misses: {len(r['links']['misses'])}")
                for miss in r["links"]["misses"][:12]:
                    print(f"  - {miss}")
            if r["header_lines"]["extras"]:
                print(f"- Extra header/line pairs: {r['header_lines']['extras']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
