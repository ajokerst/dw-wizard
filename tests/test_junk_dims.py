"""Junk dimensions: a fact's flags and one-letter codes as one dimension of combinations."""
import pytest

import test_fact_types as T
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.sample import SampleTable, run_test
from dwwizard.sqlgen import finalize, silver_views

FLAGS = ("wms,dbo,receipts,is_damaged,bit,Y,N,,\n"
         "wms,dbo,receipts,returned_flag,char(1),Y,N,,\n"
         "wms,dbo,receipts,priority_code,char(1),Y,N,,\n")
COLS = ["receipt_id", "product_id", "received_date", "quantity", "is_damaged",
        "returned_flag", "priority_code"]


@pytest.fixture
def flagged(monkeypatch):
    monkeypatch.setattr(T, "CSV", T.CSV + FLAGS)


def samples(rows):
    sm = T.samples()
    sm["wms.dbo.receipts"] = SampleTable(columns=COLS, rows=rows)
    return sm


ROWS = [[1, 1, "2026-03-01", 5, True, "Y", "A"],
        [2, 1, "2026-03-02", 3, False, "n", " A "],
        [3, 1, "2026-03-02", 3, True, "Y", "A"],
        [4, 1, "2026-03-03", 1, None, None, None]]


def test_flags_become_one_junk_dimension(flagged):
    d = build_design(T.project())
    g = next(g for g in d.gold if g.name == "dim_receipt_flags")
    assert g.natural_key == ["is_damaged", "returned_flag", "priority_code"]
    f = next(g for g in d.gold if g.name == "fact_receipt")
    names = [c.name for c in f.columns]
    assert "receipt_flags_key" in names and "is_damaged" not in names
    assert not any(n.endswith("_label") for n in names)


def test_labels_are_readable_and_combinations_distinct(flagged):
    p = T.project()
    d, con = T.fresh(p)
    T.build(p, d, con, samples(ROWS))
    T.build(p, d, con, samples(ROWS))               # reload adds nothing
    dim = con.execute("SELECT is_damaged, returned_flag, priority_code FROM "
                      "gold.dim_receipt_flags WHERE receipt_flags_key <> -1 "
                      "AND is_damaged <> '-1' ORDER BY 1, 2, 3").fetchall()
    assert dim == [("No", "No", "A"), ("Unknown", "Unknown", "Unknown"), ("Yes", "Yes", "A")]
    rows = con.execute("SELECT f.receipt_id, j.is_damaged FROM gold.fact_receipt f JOIN "
                       "gold.dim_receipt_flags j USING (receipt_flags_key) ORDER BY 1").fetchall()
    assert rows == [(1, "Yes"), (2, "No"), (3, "Yes"), (4, "Unknown")]
    assert con.execute("SELECT COUNT(*) FROM gold.fact_receipt").fetchone()[0] == 4


def test_one_flag_is_not_enough(monkeypatch):
    monkeypatch.setattr(T, "CSV", T.CSV + FLAGS.splitlines(True)[0])
    d = build_design(T.project())
    assert not [g for g in d.gold if g.name.endswith("_flags")]
    assert "is_damaged" in [c.name for c in next(g for g in d.gold
                                                  if g.name == "fact_receipt").columns]


def test_switch_off_keeps_flags_on_the_fact(flagged):
    p = T.project()
    p.keys.junk_dims = False
    d = build_design(p)
    assert not [g for g in d.gold if g.name.endswith("_flags")]
    assert "is_damaged" in [c.name for c in next(g for g in d.gold
                                                  if g.name == "fact_receipt").columns]


def test_sample_test_runs_clean(flagged):
    p = T.project()
    rep = run_test(p, build_design(p), samples(ROWS))
    assert not [s.error for s in rep.steps if not s.ok], [s.error for s in rep.steps if not s.ok]


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "sql"), ("spark", "sql"),
                                           ("duckdb", "sql"), ("tsql", "dbt"),
                                           ("fabric", "pipeline")])
def test_junk_renders_everywhere(flagged, target, output):
    p = T.project(target)
    p.output.output = output
    text = "\n".join(v for k, v in bundle_files(p).items()
                     if k.endswith((".sql", ".py", ".ipynb")))
    assert "dim_receipt_flags" in text and "is_damaged_label" in text
    assert "SELECT DISTINCT" in text.upper().replace("\n", " ") or "DISTINCT" in text
    if target in ("tsql", "fabric"):
        view = next(finalize(v.sql, target, pretty=False) for v in silver_views(
            build_design(p), p)[0] if v.label == "silver.receipt")
        assert "WHEN [b].[is_damaged] = 1 THEN 'Yes'" in view      # BIT compares to 1


# ---------------------------------------------------------------- header flags on line facts
HDR_FLAGS = ("erp,dbo,invoices,is_credit_note,bit,Y,N,,\n"
             "erp,dbo,invoices,is_rush,bit,Y,N,,\n")


@pytest.fixture
def header_flags(monkeypatch):
    import test_grain as G
    monkeypatch.setattr(G, "CSV", G.CSV + HDR_FLAGS)
    sm = {k: SampleTable(columns=list(v.columns), rows=[list(r) for r in v.rows])
          for k, v in G.SAMPLES.items()}
    inv = sm[G.HEADER]
    inv.columns += ["is_credit_note", "is_rush"]
    for r, flags in zip(inv.rows, [(False, True), (True, None), (False, False)]):
        r.extend(flags)
    return G, sm


@pytest.mark.parametrize("choice", ["line", "allocate"])
def test_header_flags_reach_the_line_fact(header_flags, choice):
    G, sm = header_flags
    p = G.project(choice)
    d, con = G.load(p, sm)
    g = d.gold_by_name("dim_invoice_line_flags")
    assert g.natural_key == ["is_credit_note", "is_rush"]
    assert any("invoice flags (is_credit_note, is_rush)" in n for n in d.notes)
    rows = con.execute("SELECT f.invoice_line_id, j.is_credit_note, j.is_rush FROM "
                       "gold.fact_invoice_line f JOIN gold.dim_invoice_line_flags j "
                       "USING (invoice_line_flags_key) ORDER BY 1").fetchall()
    assert rows == [(100, "No", "Yes"), (101, "No", "Yes"), (102, "Yes", "Unknown"),
                    (103, "Unknown", "Unknown")]            # 103 has no header
    assert not [s.error for s in run_test(p, d, sm).steps if not s.ok]


def test_header_flags_with_both_facts(header_flags):
    G, sm = header_flags
    p = G.project("both")
    d, con = G.load(p, sm)
    assert d.gold_by_name("dim_invoice_flags") and d.gold_by_name("dim_invoice_line_flags")
    for target in ("tsql", "spark"):
        p2 = G.project("both", target=target)
        p2.output.output = "dbt" if target == "tsql" else "sql"
        assert bundle_files(p2)


def test_one_header_flag_and_one_line_flag_make_a_pair(monkeypatch):
    import test_grain as G
    monkeypatch.setattr(G, "CSV", G.CSV + "erp,dbo,invoices,is_rush,bit,Y,N,,\n"
                        "erp,dbo,invoice_lines,is_backordered,bit,Y,N,,\n")
    d = build_design(G.project("line"))
    assert d.gold_by_name("dim_invoice_line_flags").natural_key == ["is_backordered", "is_rush"]
