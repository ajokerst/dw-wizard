"""Evaluation harness: baseline scores for the rules engine on the reference pairs."""
from __future__ import annotations

import json
from pathlib import Path

from dwwizard.evaluate import evaluate_case, evaluate_cases, format_markdown, load_case
from dwwizard.suggest import measure_additivity

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "evaluation"


def _by_name():
    return {r["name"]: r for r in evaluate_cases(CASES)}


def test_evaluation_set_loads_both_reference_pairs():
    results = evaluate_cases(CASES)
    assert len(results) == 2
    names = {r["name"] for r in results}
    assert "WideWorldImporters -> WideWorldImportersDW" in names
    assert "AdventureWorks2022 -> AdventureWorksDW2022" in names
    for r in results:
        assert r["table_type"]["total"] > 0
        assert r["grain"]["total"] > 0
        assert r["measure_additivity"]["total"] > 0
        assert r["links"]["expected"] > 0
        assert r["conformed_dimensions"]["total"] > 0
        assert 0 <= r["overall"] <= 1


def test_wwi_matches_the_microsoft_reference_on_every_metric():
    r = _by_name()["WideWorldImporters -> WideWorldImportersDW"]
    assert r["table_type"]["accuracy"] == 1.0
    assert r["grain"]["accuracy"] == 1.0
    assert r["measure_additivity"]["accuracy"] == 1.0
    assert r["links"]["recall"] == 1.0
    assert r["links"]["precision"] == 1.0
    assert r["conformed_dimensions"]["accuracy"] == 1.0
    assert r["header_lines"]["recall"] == 1.0
    assert r["header_lines"]["extras"] == []


def test_adventureworks_baseline_scores_and_known_gaps():
    r = _by_name()["AdventureWorks2022 -> AdventureWorksDW2022"]
    # Snapshot: update these numbers deliberately when the rules improve.
    assert r["table_type"]["correct"] == 57 and r["table_type"]["total"] == 63
    assert r["grain"]["correct"] == 11 and r["grain"]["total"] == 11
    assert r["measure_additivity"]["correct"] == 25 and r["measure_additivity"]["total"] == 25
    assert r["links"]["matched"] == 23 and r["links"]["expected"] == 25
    assert r["conformed_dimensions"]["matched"] == 11
    assert r["conformed_dimensions"]["total"] == 12
    assert r["header_lines"]["matched"] == 2 and r["header_lines"]["extras"] == []
    missed = {(m["table"], m["expected"], m["got"]) for m in r["table_type"]["misses"]}
    assert ("SpecialOffer", "dim", "unknown") in missed
    assert ("TransactionHistoryArchive", "exclude", "fact") in missed
    link_misses = {(m["fact"], m["dimension"]) for m in r["links"]["misses"]}
    assert ("SalesOrderDetail", "product") in link_misses
    assert ("SalesOrderDetail", "specialoffer") in link_misses


def test_evaluate_case_does_not_mutate_the_loaded_schema():
    case = load_case(CASES / "wwi.json")
    before = json.dumps(case["_schema"].model_dump(mode="json"), sort_keys=True)
    evaluate_case(case)
    after = json.dumps(case["_schema"].model_dump(mode="json"), sort_keys=True)
    assert before == after


def test_measure_additivity_classifies_rates_balances_and_line_amounts():
    assert measure_additivity("InvoiceLines", "UnitPrice") == "non_additive"
    assert measure_additivity("InvoiceLines", "ExtendedPrice") == "additive"
    assert measure_additivity("InvoiceLines", "Quantity") == "additive"
    assert measure_additivity("StockItemHoldings", "QuantityOnHand") == "semi_additive"
    assert measure_additivity("StockItemHoldings", "LastCostPrice") == "non_additive"
    assert measure_additivity("CustomerTransactions", "OutstandingBalance") == "semi_additive"
    assert measure_additivity("ProductInventory", "Quantity") == "semi_additive"
    assert measure_additivity("TransactionHistory", "Quantity") == "additive"
    assert measure_additivity("WorkOrder", "OrderQty") == "additive"


def test_markdown_report_has_a_row_per_pair():
    text = format_markdown(evaluate_cases(CASES))
    assert "WideWorldImporters" in text
    assert "AdventureWorks" in text
    assert text.count("\n") >= 3
