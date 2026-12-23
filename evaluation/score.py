"""Score DW Wizard's rules engine against an evaluation fixture.

    python evaluation/score.py                      # WideWorldImporters, writes evaluation/results/
    python evaluation/score.py --grain separate     # try another header/line choice

The prediction is converted to the evaluation set's model format
(evaluation/reference/dimensional_model.schema.json) and compared table by table. Metrics that need an
expert (grain meaning, SCD policy, evidence quality) are listed but not scored.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from dwwizard import __version__  # noqa: E402
from dwwizard.design import build_design  # noqa: E402
from dwwizard.models import Schema  # noqa: E402
from dwwizard.naming import standardize_schema_names  # noqa: E402
from dwwizard.project import Naming, Project  # noqa: E402
from dwwizard.suggest import suggest  # noqa: E402

DATASETS = {
    "wide_world_importers": {
        "schema": ROOT / "tests" / "fixtures" / "wwi_schema.json",
        "expected": HERE / "reference" / "wide_world_importers" / "expected_model_v1_1.json",
    },
}
# Rubric metrics this script can measure without an expert.
AUTO = ["fact_table_identification", "dimension_identification", "measure_identification",
        "measure_additivity", "date_role_accuracy", "schema_validity"]


def load_schema(path: Path) -> Schema:
    data = json.loads(path.read_text())
    return Schema(**(data.get("schema") or data))


def predict(schema_path: Path, grain: str | None = None) -> dict:
    """Run the rules engine with default choices; return the model in the eval format."""
    schema = load_schema(schema_path)
    sugg = suggest(load_schema(schema_path))
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    p = Project(schema=schema, suggestions=sugg, naming=Naming(**naming), target="duckdb")
    if grain:
        p.grain_choices = {hl.line: grain for hl in sugg.header_lines}
    d = build_design(p)
    silver = {s.name: s for s in d.silver}
    by_key = {t.key: t for t in sugg.tables}
    view_key = {s.name: s.key for s in d.silver}

    def additivity(view: str, col: str) -> str:
        t = by_key.get(view_key[view])
        return (getattr(t, "measure_additivity", None) or {}).get(col, "unknown") if t else "unknown"

    def src(view: str) -> str:
        s = silver[view]
        return f"{s.schema_name}.{s.table}"

    def bronze(view: str, col: str) -> str:
        return next((c.bronze for c in silver[view].columns if c.name == col and c.bronze), col)

    facts, dims, bridges = [], [], []
    for g in d.gold:
        if g.is_dim:
            dims.append({"name": g.name, "source_tables": [src(g.silver)],
                         "scd_type": g.scd_type if g.scd_type in (0, 1, 2, 3) else "unknown"})
            continue
        if g.kind == "bridge":
            bridges.append({"name": g.name, "source_tables": [src(g.silver)]})
            continue
        views = {"s": g.silver} | {j.alias: j.silver for j in g.joins}
        measures = []
        for c in g.columns:
            if c.role != "measure":
                continue
            if c.src == "l":
                name, add = f"summed lines ({c.silver})", "additive"
            else:
                name = bronze(views[c.src], c.silver)
                add = additivity(views[c.src], name)
            measures.append({"name": name, "additivity": add})
        dates = [bronze(views[a], col) for a, col in g.date_src.values()]
        grain_cols = [bronze(g.silver, k) for k in g.grain]
        facts.append({
            "name": g.name,
            "grain": "One row per " + (", ".join(grain_cols) or "row (no key)"),
            "fact_type": g.fact_type or "transaction",
            "source_tables": [src(g.silver)] + [src(j.silver) for j in g.joins],
            "measures": measures, "date_roles": dates})
    return {"business_process": "predicted by DW Wizard rules engine " + __version__,
            "facts": facts, "dimensions": dims, "bridges": bridges,
            "warnings": d.warnings + d.notes}


def prf(tp: int, fp: int, fn: int) -> dict:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3),
            "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0, "tp": tp, "fp": fp, "fn": fn}


def score(pred: dict, exp: dict, rubric: dict, schema: dict) -> dict:
    out: dict = {"details": {}}
    # ---- facts: a predicted fact matches an expected one when its own (first) source
    # table is one of the expected fact's source tables.
    fact_map: dict[str, list[dict]] = {e["name"]: [] for e in exp["facts"]}
    extra_facts = []
    for f in pred["facts"]:
        hit = next((e for e in exp["facts"] if f["source_tables"][0] in e["source_tables"]), None)
        (fact_map[hit["name"]].append(f) if hit else extra_facts.append(f["name"]))
    tp = sum(1 for v in fact_map.values() if v)
    split = {k: [f["name"] for f in v] for k, v in fact_map.items() if len(v) > 1}
    out["fact_table_identification"] = prf(tp, len(extra_facts) + sum(len(v) - 1 for v in
                                                                      fact_map.values() if v),
                                           len(exp["facts"]) - tp)
    out["details"]["facts"] = {
        "matched": {k: [f["name"] for f in v] for k, v in fact_map.items() if v},
        "missed": [k for k, v in fact_map.items() if not v],
        "extra (not in the reference warehouse)": extra_facts,
        "split into several facts (reference has one)": split}
    # Fact type agreement, reported but not weighted (the reference often models a process
    # as a transaction fact where Kimball would allow an accumulating snapshot).
    ft = [(e["name"], f["name"], e.get("fact_type"), f["fact_type"])
          for e in exp["facts"] for f in fact_map[e["name"]] if e.get("fact_type")]
    out["details"]["fact_types"] = {
        "agree": sum(1 for _, _, a_, b_ in ft if a_ == b_), "of": len(ft),
        "differ": [f"{p_}: predicted {b_}, reference {a_}" for e_, p_, a_, b_ in ft if a_ != b_]}

    # ---- dimensions: exact when the predicted dim's table is the expected dim's first
    # source; "not flattened" when it is a secondary source (an outrigger/lookup the
    # reference folds into its parent dimension).
    exp_dims = [e for e in exp["dimensions"] if e["source_tables"]]
    found, not_flat, extra_dims = set(), [], []
    for dm in pred["dimensions"]:
        t = dm["source_tables"][0]
        primary = next((e for e in exp_dims if e["source_tables"][0] == t), None)
        secondary = next((e for e in exp_dims if t in e["source_tables"][1:]), None)
        if primary:
            found.add(primary["name"])
        elif secondary:
            not_flat.append(f"{dm['name']} (fold into {secondary['name']})")
        else:
            extra_dims.append(dm["name"])
    out["dimension_identification"] = prf(len(found), len(not_flat) + len(extra_dims),
                                          len(exp_dims) - len(found))
    out["details"]["dimensions"] = {
        "matched": sorted(found), "missed": sorted({e["name"] for e in exp_dims} - found),
        "not flattened into parent": not_flat, "extra": extra_dims,
        "date dimension": "generated" if any(f["date_roles"] for f in pred["facts"]) else "none"}

    # ---- measures, additivity and date roles inside matched facts
    mtp = mfp = mfn = dtp = dfp = dfn = add_ok = add_n = 0
    per_fact = {}
    for e in exp["facts"]:
        preds = fact_map[e["name"]]
        if not preds:
            continue
        pm = {m["name"]: m for f in preds for m in f["measures"]}
        em = {m["name"]: m for m in e.get("measures", [])}
        pd_ = {x for f in preds for x in f["date_roles"]}
        ed = set(e.get("date_roles", []))
        mtp += len(pm.keys() & em.keys())
        mfp += len(pm.keys() - em.keys())
        mfn += len(em.keys() - pm.keys())
        dtp += len(pd_ & ed)
        dfp += len(pd_ - ed)
        dfn += len(ed - pd_)
        for k in em.keys() & pm.keys():
            if em[k]["additivity"] != "unknown":
                add_n += 1
                add_ok += pm[k]["additivity"] == em[k]["additivity"]
        per_fact[e["name"]] = {
            "predicted grain": [f["grain"] for f in preds], "expected grain": e["grain"],
            "measures missed": sorted(em.keys() - pm.keys()),
            "measures extra": sorted(pm.keys() - em.keys()),
            "date roles missed": sorted(ed - pd_), "date roles extra": sorted(pd_ - ed)}
    out["measure_identification"] = prf(mtp, mfp, mfn)
    out["measure_additivity"] = {"accuracy": round(add_ok / add_n, 3) if add_n else 0.0,
                                 "n": add_n}
    out["date_role_accuracy"] = prf(dtp, dfp, dfn)
    out["details"]["per_fact"] = per_fact

    # ---- schema validity
    try:
        import jsonschema
        jsonschema.validate(pred, schema)
        out["schema_validity"] = {"valid": True}
    except ImportError:
        out["schema_validity"] = {"valid": None, "note": "pip install jsonschema"}
    except Exception as ex:  # noqa: BLE001
        out["schema_validity"] = {"valid": False, "error": str(ex)[:300]}

    # ---- weighted score over the automatic metrics only (weights renormalised)
    w = rubric["weights"]

    def value(k):
        v = out[k]
        return v.get("f1", v.get("accuracy", 1.0 if v.get("valid") else 0.0))
    total_w = sum(w[k] for k in AUTO)
    out["auto_score"] = round(sum(w[k] * value(k) for k in AUTO) / total_w, 3)
    out["not_scored"] = [k for k in w if k not in AUTO]
    return out


def report_md(name: str, res: dict, grain: str | None) -> str:
    rows = []
    for k in AUTO:
        v = res[k]
        if "f1" in v:
            cell = f"F1 {v['f1']} (P {v['precision']}, R {v['recall']}; tp {v['tp']}, " \
                   f"fp {v['fp']}, fn {v['fn']})"
        elif "accuracy" in v:
            cell = f"accuracy {v['accuracy']} on {v['n']} measures"
        else:
            cell = "valid" if v.get("valid") else f"invalid: {v.get('error', v.get('note'))}"
        rows.append(f"| {k} | {cell} |")
    det = res["details"]
    lines = [f"# DW Wizard score: {name}", "",
             f"Engine {__version__}, rules only, default choices"
             + (f", header/line grain '{grain}'" if grain else "") + ".", "",
             f"**Score on the automatic metrics: {res['auto_score']}** (0 to 1, rubric weights "
             f"renormalised over {len(AUTO)} metrics).", "",
             "| Metric | Result |", "|---|---|", *rows, "",
             "Not scored here (need an expert): " + ", ".join(res["not_scored"]) + ".", "",
             "## Facts", "",
             *[f"- {k}: {', '.join(v)}" for k, v in det["facts"]["matched"].items()],
             f"- Missed: {', '.join(det['facts']['missed']) or 'none'}",
             f"- Extra: {', '.join(det['facts']['extra (not in the reference warehouse)']) or 'none'}",
             f"- Split: {json.dumps(det['facts']['split into several facts (reference has one)'])}",
             f"- Fact type agrees with the reference: {det['fact_types']['agree']} of "
             f"{det['fact_types']['of']}" + "".join(f"; {x}" for x in det["fact_types"]["differ"]),
             "", "## Dimensions", "",
             f"- Matched: {', '.join(det['dimensions']['matched'])}",
             f"- Missed: {', '.join(det['dimensions']['missed']) or 'none'}",
             f"- Not flattened: {', '.join(det['dimensions']['not flattened into parent']) or 'none'}",
             f"- Extra: {', '.join(det['dimensions']['extra']) or 'none'}", "",
             "## Per fact", ""]
    for k, v in det["per_fact"].items():
        lines += [f"### {k}", "", f"- Expected grain: {v['expected grain']}",
                  f"- Predicted grain: {'; '.join(v['predicted grain'])}",
                  f"- Measures missed: {', '.join(v['measures missed']) or 'none'}",
                  f"- Measures extra: {', '.join(v['measures extra']) or 'none'}",
                  f"- Date roles missed: {', '.join(v['date roles missed']) or 'none'}",
                  f"- Date roles extra: {', '.join(v['date roles extra']) or 'none'}", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dataset", default="wide_world_importers", choices=sorted(DATASETS))
    ap.add_argument("--grain", choices=["line", "header", "both", "separate"])
    ap.add_argument("--out", default=str(HERE / "results"))
    a = ap.parse_args(argv)
    ds = DATASETS[a.dataset]
    pred = predict(ds["schema"], a.grain)
    exp = json.loads(ds["expected"].read_text())
    res = score(pred, exp, json.loads((HERE / "reference" / "scoring_rubric.json").read_text()),
                json.loads((HERE / "reference" / "dimensional_model.schema.json").read_text()))
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    tag = a.dataset + (f"_{a.grain}" if a.grain else "")
    (out / f"{tag}_predicted.json").write_text(json.dumps(pred, indent=1))
    (out / f"{tag}_score.json").write_text(json.dumps(res, indent=1))
    (out / f"{tag}_report.md").write_text(report_md(a.dataset, res, a.grain))
    print(f"{a.dataset}: auto score {res['auto_score']}  (report: {out / (tag + '_report.md')})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
