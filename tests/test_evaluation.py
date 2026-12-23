"""The evaluation harness runs, and the WideWorldImporters score does not drop."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "evaluation"))
import score  # noqa: E402

# 2026-12-20: 0.893 with lookup folding and audit dates off date roles.
# 2026-12-21: 0.887 on purpose: PurchaseOrders.IsOrderFinalized plus
# PurchaseOrderLines.IsOrderLineFinalized now form a junk dimension
# (dim_purchase_order_line_flags), which the reference counts as an extra dimension
# (WideWorldImportersDW keeps the flag on Fact.Purchase). Raise it when it improves.
BASELINE = 0.887


def test_wwi_score_does_not_drop(tmp_path):
    assert score.main(["--out", str(tmp_path)]) == 0
    res = json.loads((tmp_path / "wide_world_importers_score.json").read_text())
    assert res["schema_validity"]["valid"] is True
    assert res["auto_score"] >= BASELINE - 0.001, res["auto_score"]
    assert res["fact_table_identification"]["recall"] == 1.0
    assert res["dimension_identification"]["recall"] == 1.0


def test_fixture_is_valid_and_names_real_columns():
    import jsonschema
    exp = json.loads((ROOT / "evaluation/reference/wide_world_importers/expected_model_v1_1.json").read_text())
    jsonschema.validate(exp, json.loads((ROOT / "evaluation/reference/dimensional_model.schema.json").read_text()))
    wwi = json.loads((ROOT / "tests/fixtures/wwi_schema.json").read_text())["schema"]["tables"]
    cols = {f"{t['schema_name']}.{t['name']}": {c["name"] for c in t["columns"]} for t in wwi}
    for f in exp["facts"]:
        pool = set().union(*(cols[s] for s in f["source_tables"]))
        assert {m["name"] for m in f["measures"]} <= pool, f["name"]
        assert set(f["date_roles"]) <= pool, f["name"]
