"""Header/line grain choices, fact-to-fact links, excluded tables, the sample grain check."""
import duckdb
import pytest

from dwwizard import dq
from dwwizard.design import build_design
from dwwizard.ingest.csv_schema import parse_csv_text
from dwwizard.models import TableKind
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import Naming, Project, ScdChoice
from dwwizard.sample import SampleTable, load_bronze, run_test
from dwwizard.sqlgen import finalize, gold_ddl, gold_loads, qt, schema_ddl, silver_views
from dwwizard.suggest import suggest

CSV = (
    "source,schema_name,table_name,column_name,data_type,is_nullable,is_primary_key,"
    "references_table,references_column\n"
    "erp,dbo,customers,customer_id,int,N,Y,,\n"
    "erp,dbo,customers,customer_name,varchar(50),Y,N,,\n"
    "erp,dbo,customers,city,varchar(50),Y,N,,\n"
    "erp,dbo,invoices,invoice_id,int,N,Y,,\n"
    "erp,dbo,invoices,customer_id,int,N,N,customers,customer_id\n"
    "erp,dbo,invoices,invoice_date,date,N,N,,\n"
    "erp,dbo,invoices,po_number,varchar(20),Y,N,,\n"
    "erp,dbo,invoices,freight_amount,\"decimal(10,2)\",Y,N,,\n"
    "erp,dbo,invoices,last_edited_when,datetime,Y,N,,\n"
    "erp,dbo,invoice_lines,invoice_line_id,int,N,Y,,\n"
    "erp,dbo,invoice_lines,invoice_id,int,N,N,invoices,invoice_id\n"
    "erp,dbo,invoice_lines,quantity,int,N,N,,\n"
    "erp,dbo,invoice_lines,unit_price,\"decimal(10,2)\",N,N,,\n"
    "erp,dbo,invoice_lines,extended_price,\"decimal(12,2)\",N,N,,\n"
    "erp,dbo,invoice_lines,last_edited_when,datetime,Y,N,,\n"
    "erp,dbo,payments,payment_id,int,N,Y,,\n"
    "erp,dbo,payments,invoice_id,int,N,N,invoices,invoice_id\n"
    "erp,dbo,payments,paid_amount,\"decimal(10,2)\",N,N,,\n"
    "erp,dbo,payments,paid_date,date,N,N,,\n"
    "erp,dbo,app_settings,setting_name,varchar(50),N,Y,,\n"
    "erp,dbo,app_settings,setting_value,varchar(200),Y,N,,\n"
)

SAMPLES = {
    "erp.dbo.customers": SampleTable(
        columns=["customer_id", "customer_name", "city"],
        rows=[[1, "Acme", "Columbus"], [2, "Bolt", "Dayton"]]),
    "erp.dbo.invoices": SampleTable(
        columns=["invoice_id", "customer_id", "invoice_date", "po_number", "freight_amount",
                 "last_edited_when"],
        rows=[[10, 1, "2026-01-05", "PO-1", "5.00", "2026-01-06 08:00:00"],
              [11, 2, "2026-01-07", "PO-2", "7.50", "2026-01-08 08:00:00"],
              [12, 1, "2026-01-09", None, "1.00", "2026-01-10 08:00:00"]]),     # no lines
    "erp.dbo.invoice_lines": SampleTable(
        columns=["invoice_line_id", "invoice_id", "quantity", "unit_price", "extended_price",
                 "last_edited_when"],
        rows=[[100, 10, 2, "3.00", "6.00", "2026-01-06 08:00:00"],
              [101, 10, 1, "4.00", "4.00", "2026-01-06 08:00:00"],
              [102, 11, 5, "1.00", "5.00", "2026-01-08 08:00:00"],
              [103, 99, 1, "9.00", "9.00", "2026-01-08 08:00:00"]]),           # no header
    "erp.dbo.payments": SampleTable(
        columns=["payment_id", "invoice_id", "paid_amount", "paid_date"],
        rows=[[1, 10, "10.00", "2026-01-20"], [2, 11, "5.00", "2026-01-21"]]),
    "erp.dbo.app_settings": SampleTable(columns=["setting_name", "setting_value"],
                                        rows=[["theme", "dark"]]),
}

LINES, HEADER = "erp.dbo.invoice_lines", "erp.dbo.invoices"


def project(choice=None, target="duckdb", **kw):
    schema = parse_csv_text(CSV)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    p = Project(schema=schema, suggestions=suggest(parse_csv_text(CSV)),
                naming=Naming(**naming), target=target, **kw)
    if choice:
        p.grain_choices = {LINES: choice}
    return p


def load(p, samples=SAMPLES):
    """Build bronze, silver and gold in DuckDB and return the open connection."""
    d = build_design(p)
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, samples, [], [])
    views, _ = silver_views(d, p)
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    return d, con


def facts(d):
    return sorted(g.name for g in d.gold if g.kind == "fact")


# ---------------------------------------------------------------- detection
def test_pair_and_degenerate_links_detected():
    s = suggest(parse_csv_text(CSV))
    assert [(h.header_table, h.line_table, h.line_column) for h in s.header_lines] == \
        [("invoices", "invoice_lines", "invoice_id")]
    assert s.header_lines[0].header_measures == ["freight_amount"]
    by = {t.table: t for t in s.tables}
    assert "invoice_id" in by["payments"].degenerate_dims          # not a join
    assert "invoice_id" in by["invoice_lines"].degenerate_dims
    assert any("payments.invoice_id points at fact invoices" in n for n in s.notes)
    assert "fact_invoice" not in s.bus_matrix                     # folded by default
    assert "dim_customer" in s.bus_matrix["fact_invoice_line"]    # from the header


def test_composite_key_line_table_is_a_pair_without_a_line_word():
    csv = CSV.replace("invoice_lines", "invoice_parts").replace(
        "erp,dbo,invoice_parts,invoice_id,int,N,N", "erp,dbo,invoice_parts,invoice_id,int,N,Y")
    s = suggest(parse_csv_text(csv))
    assert [h.line_table for h in s.header_lines] == ["invoice_parts"]


def test_unrelated_fact_link_is_not_a_pair():
    csv = CSV.replace("invoice_lines", "shipments")
    s = suggest(parse_csv_text(csv))
    assert s.header_lines == []


# ---------------------------------------------------------------- line grain (default)
def test_line_grain_copies_header_onto_lines():
    p = project()
    p.scd = {"erp.dbo.customers": ScdChoice(type=2, tracked=["city"])}
    d, con = load(p)
    assert facts(d) == ["fact_invoice_line", "fact_payment"]
    g = d.gold_by_name("fact_invoice_line")
    cols = {c.name: (c.role, c.src) for c in g.columns}
    assert cols["invoice_date_key"] == ("date_key", "h")
    assert cols["po_number"] == ("degenerate", "h")
    assert cols["invoice_id"] == ("degenerate", "s")
    assert "freight_amount" not in cols                               # header amount left off
    assert cols["last_edited_when"] == ("attribute", "s")              # audit: no date key
    assert "last_edited_when_key" not in cols and "invoices_last_edited_when" not in cols
    assert (g.asof_src, g.asof) == ("h", "invoice_date")              # business date, not audit
    rows = con.execute(
        "SELECT f.invoice_line_id, c.customer_id, f.invoice_date_key, f.po_number "
        "FROM gold.fact_invoice_line f JOIN gold.dim_customer c "
        "ON c.customer_key = f.customer_key ORDER BY 1").fetchall()
    assert rows == [(100, 1, 20260105, "PO-1"), (101, 1, 20260105, "PO-1"),
                    (102, 2, 20260107, "PO-2"), (103, -1, -1, None)]   # orphan line: unknown
    assert any("freight_amount" in n and "left off" in n for n in d.notes), d.notes


def test_line_grain_sample_report():
    p = project()
    rep = run_test(p, build_design(p), SAMPLES)
    assert rep.ok, [s.error for s in rep.steps if not s.ok]
    line = next(t for t in rep.tables if t.name == "gold.fact_invoice_line")
    assert "grain (invoice_line_id) is unique in the sample" in line.notes
    assert any("1 line(s) have no invoice header" in n for n in line.notes), line.notes


def test_header_key_repeating_shows_up_as_a_grain_problem():
    p = project()
    p.keys.dedupe_silver = False
    samples = dict(SAMPLES)
    inv = samples["erp.dbo.invoices"]
    samples["erp.dbo.invoices"] = SampleTable(columns=inv.columns,
                                              rows=inv.rows + [inv.rows[0]])
    rep = run_test(p, build_design(p), samples)
    line = next(t for t in rep.tables if t.name == "gold.fact_invoice_line")
    assert any("is not unique" in n and "header key repeats" in n for n in line.notes), line.notes


# ---------------------------------------------------------------- other choices
def test_header_grain_sums_lines():
    d, con = load(project("header"))
    assert facts(d) == ["fact_invoice", "fact_payment"]
    g = d.gold_by_name("fact_invoice")
    names = [c.name for c in g.columns]
    assert "total_quantity" in names and "total_extended_price" in names
    assert "total_unit_price" not in names                           # prices do not add up
    rows = con.execute("SELECT invoice_id, total_quantity, total_extended_price, "
                       "invoice_line_count, freight_amount FROM gold.fact_invoice "
                       "ORDER BY 1").fetchall()
    assert [(r[0], r[1], float(r[2]) if r[2] is not None else None, r[3], float(r[4]))
            for r in rows] == [(10, 3, 10.0, 2, 5.0), (11, 5, 5.0, 1, 7.5),
                               (12, None, None, None, 1.0)]
    assert any("unit_price not summed" in n for n in d.notes), d.notes


def test_both_facts():
    d, con = load(project("both"))
    assert facts(d) == ["fact_invoice", "fact_invoice_line", "fact_payment"]
    assert con.execute("SELECT COUNT(*) FROM gold.fact_invoice").fetchone()[0] == 3
    assert con.execute("SELECT COUNT(*) FROM gold.fact_invoice_line "
                       "WHERE customer_key IS NOT NULL").fetchone()[0] == 4
    assert not any("left off" in n for n in d.notes)                # header fact keeps them


def test_separate_facts_keep_their_own_columns():
    d, _ = load(project("separate"))
    assert facts(d) == ["fact_invoice", "fact_invoice_line", "fact_payment"]
    line = d.gold_by_name("fact_invoice_line")
    assert line.links == [] and line.joins == []


def test_pair_ignored_when_header_is_not_a_fact():
    p = project()
    p.kind_overrides = {HEADER: TableKind.DIMENSION}
    d = build_design(p)
    line = d.gold_by_name("fact_invoice_line")
    assert line.joins == [] and [lk.dim for lk in line.links] == ["dim_invoice"]


# ---------------------------------------------------------------- exclude
def test_excluded_table_is_not_loaded():
    p = project()
    p.kind_overrides = {"erp.dbo.app_settings": TableKind.EXCLUDE}
    d = build_design(p)
    assert not any(s.table == "app_settings" for s in d.silver)
    assert any("app_settings" in n and "Excluded" in n for n in d.notes)
    rep = run_test(p, d, SAMPLES)
    assert rep.ok


# ---------------------------------------------------------------- checks and other targets
def test_header_links_checked_on_the_header_view():
    d = build_design(project())
    checks = dq.suggest_checks(d)
    assert any(c.table == "silver.invoice" and c.kind == "relationship"
               and c.columns == ["customer_id"] for c in checks)
    assert not any(c.table == "silver.invoice_line" and c.columns == ["customer_id"]
                   for c in checks)


@pytest.mark.parametrize("target", ["tsql", "fabric", "spark", "duckdb"])
@pytest.mark.parametrize("choice", ["line", "header"])
def test_bundles_build_for_every_target(target, choice):
    p = project(choice, target=target)
    for style in ("sql", "dbt"):
        p.output.output = style
        files = bundle_files(p)
        text = "\n".join(v for k, v in files.items() if k.endswith(".sql"))
        if choice == "line":
            assert "invoice_date_key" in text and 'AS "h"' in text.replace("[h]", '"h"') or \
                "AS h" in text or "AS `h`" in text
        else:
            assert "SUM(" in text.upper()
    doc = files.get("docs/design.md") or next(v for k, v in files.items() if k.endswith("design.md"))
    assert "Design notes" in doc


def test_header_totals_refresh_when_a_line_arrives_late():
    p = project("header")
    d, con = load(p)
    con.execute("INSERT INTO bronze.erp__dbo__invoice_lines VALUES "
                "(104, 11, 3, 2.00, 6.00, '2026-01-09 08:00:00')")
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    assert con.execute("SELECT total_quantity, invoice_line_count FROM gold.fact_invoice "
                       "WHERE invoice_id = 11").fetchone() == (8, 2)
    assert con.execute("SELECT COUNT(*) FROM gold.fact_invoice").fetchone()[0] == 3
    for target in ("tsql", "fabric", "spark"):
        sql = [st.sql for _, stmts in gold_loads(d) for st in stmts if "update changed" in st.label]
        assert sql and all(finalize(x, target) for x in sql)


# ---------------------------------------------------------------- allocate header amounts
def test_allocate_shares_header_amounts_by_line_amount():
    d, con = load(project("allocate"))
    assert facts(d) == ["fact_invoice_line", "fact_payment"]
    g = next(g for g in d.gold if g.name == "fact_invoice_line")
    assert g.load_mode == "upsert" and g.allocated == {"allocated_freight_amount": "freight_amount"}
    rows = con.execute("SELECT invoice_line_id, CAST(allocated_freight_amount AS DOUBLE) "
                       "FROM gold.fact_invoice_line ORDER BY 1").fetchall()
    assert rows == [(100, 3.0), (101, 2.0), (102, 7.5), (103, None)]
    assert any("shared out across lines by extended_price" in n for n in d.notes)


def test_allocate_late_line_reshares_existing_rows():
    p = project("allocate")
    d, con = load(p)
    late = {k: SampleTable(columns=v.columns, rows=[list(r) for r in v.rows])
            for k, v in SAMPLES.items()}
    late[LINES].rows.append([104, 10, 1, "10.00", "10.00", "2026-01-09 08:00:00"])
    for x in d.silver:
        con.execute(f"DELETE FROM {qt('bronze', x.bronze_name)}")
    load_bronze(con, d, late, [], [])
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    rows = con.execute("SELECT invoice_line_id, CAST(allocated_freight_amount AS DOUBLE) "
                       "FROM gold.fact_invoice_line WHERE invoice_id = 10 ORDER BY 1").fetchall()
    assert rows == [(100, 1.5), (101, 1.0), (104, 2.5)]       # 6:4:10 of 5.00


def test_allocate_by_quantity_when_lines_have_no_amount():
    p = project("allocate")
    p.suggestions.tables = [t.model_copy(update={"measures": ["quantity"]})
                            if t.key == LINES else t for t in p.suggestions.tables]
    d, con = load(p)
    rows = con.execute("SELECT invoice_line_id, ROUND(CAST(allocated_freight_amount AS DOUBLE), "
                       "4) FROM gold.fact_invoice_line WHERE invoice_id = 10 ORDER BY 1").fetchall()
    assert rows == [(100, 3.3333), (101, 1.6667)]             # by quantity 2:1


def test_allocate_splits_equally_with_no_line_numbers():
    p = project("allocate")
    p.suggestions.tables = [t.model_copy(update={"measures": []})
                            if t.key == LINES else t for t in p.suggestions.tables]
    d, con = load(p)
    rows = con.execute("SELECT invoice_line_id, CAST(allocated_freight_amount AS DOUBLE) "
                       "FROM gold.fact_invoice_line WHERE invoice_id = 10 ORDER BY 1").fetchall()
    assert rows == [(100, 2.5), (101, 2.5)]


def test_allocate_sample_test_reports_headers_without_lines_and_totals():
    p = project("allocate")
    rep = run_test(p, build_design(p), SAMPLES)
    assert not [s.error for s in rep.steps if not s.ok]
    notes = next(t for t in rep.tables if t.name == "gold.fact_invoice_line").notes
    assert any("1 invoice row(s) have no lines" in n for n in notes), notes
    assert any("adds back up to invoice freight_amount" in n for n in notes), notes


@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "sql"),
                                           ("spark", "sql"), ("duckdb", "sql"),
                                           ("tsql", "dbt"), ("fabric", "pipeline")])
def test_allocate_renders_for_every_target(target, output):
    p = project("allocate", target=target)
    p.output.output = output
    files = bundle_files(p)
    text = "\n".join(v for k, v in files.items() if k.endswith((".sql", ".py", ".ipynb")))
    assert "allocated_freight_amount" in text and "allocation_basis_total" in text


def test_llm_review_may_propose_allocate():
    from dwwizard.llm_refine import GRAINS
    assert "allocate" in GRAINS
