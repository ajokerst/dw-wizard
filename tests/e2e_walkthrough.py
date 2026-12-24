"""Browser walk-through of every wizard step with screenshots.

Run the API first (uvicorn dwwizard.api:app --port 8000), then:
    python tests/e2e_walkthrough.py [out_dir] [--pg-socket /tmp --pg-port 5433]
Not collected by pytest (file name does not start with test_).
"""
import io
import json
import re
import sys
import zipfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = "http://localhost:8000"
OUT = Path(sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("--")
           else "screenshots")
PG = "--pg-socket" in sys.argv
OUT.mkdir(parents=True, exist_ok=True)

PAYLOAD = {"data": [{"id": 1, "invoiceNo": "INV-1", "invoiceDt": "2026-01-05",
                     "amount": 120.5, "lines": [{"sku": "A", "qty": 2, "price": 10}]}]}


def card(page, title, cls=".table-card"):
    """Card whose title is exactly `title` (case-sensitive)."""
    return page.locator(cls).filter(
        has=page.locator(".tname", has_text=re.compile(f"^{re.escape(title)}$")))


def shot(page, name):
    page.screenshot(path=str(OUT / f"{name}.png"), full_page=True)
    print("screenshot", name)


def step(page, label):
    page.get_by_role("button", name=re.compile(f"^Step {re.escape(label)}:")).click()


with sync_playwright() as p:
    browser = p.chromium.launch(executable_path="/usr/bin/google-chrome", args=["--no-sandbox"])
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, accept_downloads=True)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(BASE)

    # Start screen: light and dark, then the demo in a separate browser context
    expect(page.get_by_role("heading", name=re.compile("^Design a data warehouse"))).to_be_visible()
    expect(page.locator(".brand .version")).to_have_text(re.compile(r"^v\d+\.\d+"))
    shot(page, "00_welcome")
    dark = browser.new_context(viewport={"width": 1280, "height": 900}, color_scheme="dark")
    dpage = dark.new_page()
    dpage.on("pageerror", lambda e: errors.append(str(e)))
    dpage.goto(BASE)
    expect(dpage.get_by_role("button", name=re.compile("^Try the demo"))).to_be_visible()
    bg = dpage.evaluate("getComputedStyle(document.documentElement).backgroundColor")
    assert bg == "rgb(18, 21, 23)", bg
    shot(dpage, "00_welcome_dark")
    dpage.get_by_role("button", name=re.compile("^Try the demo")).click()
    expect(dpage.get_by_role("heading", name=re.compile(r"^2\. "))).to_be_visible()
    shot(dpage, "00b_demo_model_dark")
    dark.close()
    page.get_by_role("button", name=re.compile("^Start a new project")).click()

    # Step 1: sample CSV schema
    expect(page.get_by_role("heading", name="1. Bronze sources")).to_be_visible()
    shot(page, "01_sources_empty")
    page.get_by_role("button", name="Load sample schema").click()
    expect(page.get_by_role("heading", name="Loaded tables (9)")).to_be_visible()
    shot(page, "02_sources_csv_loaded")

    # Step 1: JSON API sample
    page.get_by_role("tab", name="REST API").click()
    page.get_by_role("button", name="Paste a JSON sample instead").click()
    page.get_by_label("Source name").fill("billing_api")
    page.get_by_label("Entity name").fill("invoices")
    page.get_by_label("Sample response").fill(json.dumps(PAYLOAD))
    page.get_by_role("button", name="Infer tables").click()
    expect(page.get_by_role("heading", name="Loaded tables (11)")).to_be_visible()

    # Step 1: live database
    if PG:
        sock = sys.argv[sys.argv.index("--pg-socket") + 1]
        port = sys.argv[sys.argv.index("--pg-port") + 1]
        page.get_by_role("tab", name="Postgres").click()
        page.get_by_label("Source name").fill("fleet_pg")
        page.get_by_label("Server", exact=True).fill(sock)
        page.get_by_label("Port", exact=True).fill(port)
        page.get_by_label("Database", exact=True).fill("postgres")
        page.get_by_label("Username", exact=True).fill("postgres")
        page.get_by_label("Schemas (optional)").fill("tms")
        shot(page, "03_sources_db_form")
        page.get_by_role("button", name="Read metadata").click()
        expect(page.get_by_role("heading", name="Loaded tables (14)")).to_be_visible()
    shot(page, "04_sources_all_loaded")

    # Step 2: facts and dims
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="Bus matrix")).to_be_visible()
    shot(page, "05_model_suggestions")
    if PG:
        expect(card(page, "trucks").locator("select").first).to_have_value("dimension")
    expect(page.get_by_text("'invoice' comes from 2 tables")).to_be_visible()
    # Fact type: the rules' pick, changeable per fact
    ft = card(page, "Loads").get_by_label("Fact type of Loads")
    expect(ft).to_have_value("accumulating_snapshot")
    expect(card(page, "Loads").get_by_text(re.compile("updated as its milestone dates"))).to_be_visible()
    ft.scroll_into_view_if_needed()
    shot(page, "05e_fact_type")
    ft.select_option("transaction")
    expect(card(page, "Loads").get_by_text(re.compile("the fact follows"))).to_be_visible()
    ft.select_option("accumulating_snapshot")

    # LLM review panel: detection runs by itself
    panel = page.get_by_test_id("llm-panel")
    expect(panel.get_by_text(re.compile("Ollama:"))).to_be_visible(timeout=15000)
    if panel.get_by_label("LLM model").count():              # a runtime is available
        expect(panel.get_by_text("Recommended.", exact=False)).to_be_visible()
        panel.get_by_role("button", name=re.compile("^Review with")).click()
        expect(panel.get_by_role("heading", name=re.compile("^Review by"))).to_be_visible(timeout=120000)
        apply_btn = panel.get_by_role("button", name=re.compile("^Apply selected"))
        expect(apply_btn).to_be_disabled()                      # nothing ticked by default
        if panel.get_by_label("Apply Tags to dimension").count():
            expect(panel.get_by_label("Apply Invoices to fact")).to_have_count(0)   # no-op dropped
            expect(panel.get_by_text(re.compile("matched your current picks"))).to_be_visible()
            panel.get_by_label("Apply Tags to dimension").check()
            expect(apply_btn).to_have_text("Apply selected (1)")
            shot(page, "05b_llm_review")
            apply_btn.click()
            expect(card(page, "Tags").locator("select").first).to_have_value("dimension")
            expect(card(page, "Customers").locator("select").first).to_have_value("dimension")
            expect(panel.get_by_label("Apply Tags to dimension")).to_be_disabled()
            card(page, "Tags").locator("select").first.select_option("lookup")   # back to the rules pick
            # Grain suggestion from the model
            if PG:
                g = panel.get_by_label("Apply invoices_line grain both")
                expect(g).to_be_enabled()
                g.check()
                panel.get_by_role("button", name=re.compile("^Apply selected")).click()
                grain = page.get_by_test_id("grain-panel")
                expect(grain.get_by_label(re.compile("^Grain for invoices and invoices_line"))) \
                    .to_have_value("both")
                shot(page, "05c_grain_panel")
                grain.get_by_label(re.compile("^Grain for invoices and invoices_line")) \
                    .select_option("allocate")
                expect(grain.get_by_text(re.compile("shared out across its lines"))).to_be_visible()
                shot(page, "05f_grain_allocate")
                grain.get_by_label(re.compile("^Grain for invoices and invoices_line")) \
                    .select_option("line")
                expect(grain.get_by_text(re.compile("^One fact row per line"))).to_be_visible()
        else:
            shot(page, "05b_llm_review")
    else:
        expect(panel.get_by_text("No local LLM found")).to_be_visible()
        shot(page, "05b_llm_none")
    # Filter, search and exclude
    tb = page.get_by_role("toolbar", name="Filter tables")
    tb.get_by_role("button", name=re.compile("^fact")).click()
    expect(card(page, "Customers")).to_have_count(0)
    expect(card(page, "Orders")).to_be_visible()
    tb.get_by_role("button", name=re.compile("^all")).click()
    tb.get_by_label("Search tables").fill("tag")
    expect(card(page, "Customers")).to_have_count(0)
    expect(card(page, "Tags")).to_be_visible()
    card(page, "Tags").locator("select").first.select_option("exclude")
    expect(card(page, "Tags").get_by_text("Left out of the warehouse")).to_be_visible()
    shot(page, "05d_filter_exclude")
    card(page, "Tags").locator("select").first.select_option("lookup")
    tb.get_by_label("Search tables").fill("")
    inv = card(page, "Invoices")
    inv.locator("select").first.select_option("dimension")
    expect(inv.get_by_text("changed by you")).to_be_visible()
    inv.locator("select").first.select_option("fact")

    # Step 3: naming
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="3. Standardize names")).to_be_visible()
    cust = page.locator("details", has_text="Customers").first
    cust.locator("summary").click()
    expect(page.get_by_label("Naming standard")).to_have_value("house")
    expect(cust.get_by_label("Name for CustName")).to_have_value("customer_nm")
    expect(cust.get_by_label("Name for CreatedDt")).to_have_value(re.compile("^created_(dt|ts)$"))
    expect(page.get_by_test_id("naming-status")).to_contain_text("Every column follows")
    shot(page, "06_naming")
    cust.get_by_label("Name for CustName").fill("CustName")          # breaks the standard
    expect(page.get_by_test_id("naming-status")).to_contain_text("1 column name outside")
    shot(page, "06b_naming_check")
    cust.get_by_label("Name for CustName").fill("customer_nm")
    page.get_by_label("Naming standard").select_option("readable")   # used from here on
    expect(cust.get_by_label("Name for CustName")).to_have_value("customer_name")
    first = cust.locator("tbody input").nth(1)
    first.fill("customer_id")                       # force a duplicate
    expect(page.get_by_text("Duplicate names in a table")).to_be_visible()
    shot(page, "07_naming_duplicate_flagged")
    first.fill("customer_name")
    expect(page.get_by_text("Duplicate names in a table")).to_have_count(0)
    cust.get_by_label("Table name").fill("client")    # rename flows into later steps

    # Step 4: SCD
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="4. Slowly changing dimensions")).to_be_visible()
    c = card(page, "Customers", ".card")
    expect(c.get_by_text("tms · dim_client")).to_be_visible()      # naming edit fed back
    expect(c.locator("select").first).to_have_value("2")
    tracked = c.locator(".chips.tracked")
    expect(tracked.locator("label.chip.on", has_text="CustName")).to_be_visible()   # seeded
    expect(tracked.locator("label.chip.on", has_text="Addr1")).to_be_visible()
    expect(tracked.locator("label.chip.on", has_text="CreatedDt")).to_have_count(0)
    tracked.locator("label.chip", has_text=re.compile("^CreatedDt$")).click()
    expect(tracked.locator("label.chip.on", has_text="CreatedDt")).to_be_visible()
    # a tracked column is not offered for the mini-dimension
    expect(c.locator(".chips.mini label.chip", has_text=re.compile("^CreatedDt$"))).to_have_count(0)
    shot(page, "08_scd")
    options = c.locator("select").first.locator("option").all_inner_texts()
    assert [o.split(":")[0] for o in options] == [f"Type {n}" for n in (0, 1, 2, 3, 4, 5, 6, 7)], options
    assert options[4] == "Type 4: History table", options
    card(page, "Carriers", ".card").locator("select").first.select_option("3")

    # Step 4b: keys and rules
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="4b. Keys and business rules")).to_be_visible()
    for label, on in (("^Gather a fact's yes/no flags", True), ("^Readable dimensions", True),
                      ("^Audit dimension", False)):
        box = page.get_by_label(re.compile(label))
        expect(box).to_be_checked() if on else expect(box).not_to_be_checked()
    page.get_by_label("Target platform").select_option("fabric")
    expect(page.get_by_text("Fabric IDENTITY values are unique but not sequential")).to_be_visible()
    expect(page.locator(".table-card .tname", has_text=re.compile("^dim_client$"))).to_be_visible()
    page.get_by_label("Rule table").select_option(label="tms.Orders")
    page.get_by_label("Rule type").select_option("filter")
    page.get_by_role("button", name="Add rule").click()
    rule = page.get_by_test_id("rule").last
    rule.get_by_label("Column").select_option("StatusCd")
    rule.get_by_label("Operator").select_option("<>")
    rule.get_by_label("Value").fill("C")
    expect(rule.get_by_text("Keep rows where StatusCd does not equal C")).to_be_visible()
    page.get_by_label("Rule table").select_option(label="tms.Loads")
    page.get_by_label("Rule type").select_option("derive")
    page.get_by_role("button", name="Add rule").click()
    rule = page.get_by_test_id("rule").last
    rule.get_by_label("New column").fill("cost_per_mile")
    rule.get_by_label("Left", exact=True).select_option("CarrierCost")
    rule.get_by_label("Math").select_option("/")
    rule.get_by_label("Right kind").select_option("col")
    rule.get_by_label("Right", exact=True).select_option("Miles")
    expect(rule.get_by_text("cost_per_mile = CarrierCost / Miles")).to_be_visible()
    expect(page.locator(".table-card", has_text="fact_load").get_by_text("cost_per_mile")).to_be_visible()
    # How each source loads: safe default, and a full copy is a choice per source
    mode = page.get_by_label("How tms loads")
    expect(mode).to_have_value("")
    mode.select_option("full")
    expect(page.get_by_text(re.compile("A row missing from a copy was deleted"))).to_be_visible()
    page.locator(".source-load", has=mode).locator("summary").click()
    expect(page.get_by_label("Last changed column of carrier")).to_be_visible()
    shot(page, "10b_source_loads")
    mode.select_option("changes")
    expect(page.get_by_label("Time zone for daily snapshots")).to_be_visible()
    shot(page, "10_keys_rules")

    # Step 4c: privacy and access
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="4c. Privacy and access")).to_be_visible()
    expect(page.get_by_role("heading", name=re.compile(r"\d+ column\(s\) may hold"))).to_be_visible()
    shot(page, "11b_privacy")

    # Step 5: sample test
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="5. Sample test")).to_be_visible()
    page.get_by_role("button", name="Load demo sample data").click()
    page.get_by_role("button", name="Use the pasted sample").click()
    total = 14 if PG else 11
    if PG:
        pg = page.locator(".card").filter(has=page.get_by_role("heading", name="fleet_pg", exact=True))
        expect(pg.get_by_label("Rows per table")).to_have_value("100")      # from config.toml
        pg.get_by_role("button", name="Pull sample rows").click()
        expect(page.get_by_role("row", name=re.compile(r"fleet_pg\.trips 100 live"))).to_be_visible()
    expect(page.get_by_role("heading", name=f"Coverage: {total} of {total} tables have sample rows")).to_be_visible()
    shot(page, "11_sample_loaded")
    page.get_by_role("button", name="Run test").click()
    expect(page.get_by_role("heading", name="Test result")).to_be_visible(timeout=30000)
    expect(page.get_by_text("Re-run changed nothing")).to_be_visible()
    expect(page.get_by_text("silver.client: 1 duplicate natural key row(s)")).to_be_visible()
    expect(page.get_by_text(re.compile("orphan carrier_id"))).to_be_visible()
    expect(page.get_by_text("1 row(s) removed by filter rules")).to_be_visible()
    shot(page, "12_sample_report")

    # Step 6: data quality
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="6. Data quality")).to_be_visible()
    expect(page.get_by_role("heading", name=re.compile(r"^\d+ of \d+ checks on$"))).to_be_visible()
    page.get_by_role("button", name="+ Add a check").click()
    page.get_by_label("Check table").select_option("gold.fact_load")
    page.get_by_label("Check type").select_option("range")
    page.locator(".card.form label.chip", has_text=re.compile("^miles$")).click()
    page.get_by_label("Minimum").fill("1")
    page.get_by_label("Maximum").fill("200")
    page.get_by_role("button", name="Add check", exact=True).click()
    page.get_by_role("button", name="Run on sample data").click()
    expect(page.get_by_text(re.compile(r"Last run: \d+ passed, \d+ failed"))).to_be_visible(timeout=30000)
    group = page.locator("details").filter(has=page.locator("summary b", has_text=re.compile("^gold.fact_load$")))
    group.locator("summary").click()
    mine = group.get_by_test_id("check-row").filter(has_text="yours")
    expect(mine.get_by_text("2 failing")).to_be_visible()   # 213.9 and 250.1 miles
    shot(page, "13_data_quality")

    # Step 6b: metrics and questions
    page.get_by_role("button", name="Next").click()
    page.get_by_role("button", name=re.compile("^Add suggestions")).click()
    expect(page.get_by_test_id("metric").first).to_be_visible()
    page.get_by_label("New question").fill("How many orders per customer?")
    page.get_by_role("button", name="Add question").click()
    ask = page.get_by_test_id("question").first
    expect(ask.get_by_text("Ready")).to_be_visible(timeout=15000)
    ask.get_by_role("button", name="Try it on sample rows").click()
    expect(ask.get_by_role("table")).to_be_visible(timeout=20000)
    shot(page, "13c_metrics")

    # Step 6c: data contracts
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("button", name="Skip to Output")).to_be_visible()
    page.get_by_role("switch").check()
    orders = page.locator("details.contract-table", has_text="Orders").first
    expect(orders).to_be_visible(timeout=15000)
    orders.locator("summary").click()
    expect(orders.get_by_role("listitem").first).to_contain_text("has at least 1 row")
    orders.get_by_label(re.compile("^Column with a fixed list")).select_option("StatusCd")
    orders.get_by_label(re.compile("^Allowed values of")).fill("a, b")
    orders.get_by_label(re.compile("^Allowed values of")).press("Tab")
    expect(orders.get_by_text(re.compile(r"is one of: a, b \(\d+ broken\)"))).to_be_visible(timeout=15000)
    orders.get_by_role("button", name=re.compile("^Remove the list for")).click()
    page.get_by_label("Who owns the warehouse").fill("Data team")
    page.get_by_role("button", name="Publish version 1.0.0").click()
    expect(page.get_by_text("Nothing changed since")).to_be_visible(timeout=15000)
    page.get_by_role("group", name="Promised tables").get_by_role("button").first.click()
    expect(page.get_by_role("heading", name="Version 2.0.0")).to_be_visible(timeout=15000)
    shot(page, "13d_contracts")
    page.get_by_role("group", name="Promised tables").get_by_role("button").first.click()
    expect(page.get_by_role("heading", name="Version 1.0.0")).to_be_visible(timeout=15000)
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="7. Output")).to_be_visible()
    expect(page.get_by_role("option", name="docs/design.md")).to_be_visible(timeout=30000)
    expect(page.locator(".file-view pre")).to_contain_text("## Bus matrix")
    page.get_by_role("option", name="sql/05_load_procedures.sql").click()
    expect(page.locator(".file-view pre")).to_contain_text("CREATE OR ALTER PROCEDURE [gold].[load_all]")
    shot(page, "14_output_sql")
    page.get_by_label("dbt project (models, snapshots, tests)").check()
    expect(page.get_by_role("option", name=re.compile(r"snapshots\.yml$"))).to_be_visible(timeout=30000)
    page.get_by_role("option", name=re.compile(r"gold.dim_client\.sql$")).filter(has_not_text="tests").first.click()
    expect(page.locator(".file-view pre")).to_contain_text("snap_client")
    shot(page, "15_output_dbt")
    with page.expect_download() as dl:
        page.get_by_role("button", name="Download zip").click()
    data = Path(dl.value.path()).read_bytes()
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert any(n.endswith("docs/design.md") for n in names), names
    assert any(n.endswith("project.dwwizard.json") for n in names), names
    with page.expect_download() as dl:
        page.get_by_role("button", name="Save project file").click()
    saved = json.loads(Path(dl.value.path()).read_text())
    assert saved["format"] == "dw-wizard-project" and saved["target"] == "fabric"
    assert len(saved["rules"]) == 2 and "samples" not in saved
    assert saved["contracts"]["published"]["version"] == "1.0.0"
    assert any(n.endswith("contracts/warehouse.odcs.yaml") for n in names), names

    # Autosave: a reload keeps the work
    page.reload()
    step(page, "7")
    expect(page.get_by_role("heading", name="7. Output")).to_be_visible()
    expect(page.get_by_label("dbt project (models, snapshots, tests)")).to_be_checked()

    # Theme switch cycles auto -> light -> dark and survives a reload
    page.get_by_role("button", name="Theme: auto").click()
    page.get_by_role("button", name="Theme: light").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    step(page, "6")
    shot(page, "13b_data_quality_dark")
    page.get_by_role("button", name="Theme: dark").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "auto")

    # New project returns to the start screen
    page.once("dialog", lambda d: d.dismiss())
    page.get_by_role("button", name="New", exact=True).click()
    expect(page.get_by_role("heading", name="6. Data quality")).to_be_visible()

    # Mobile layout
    page.set_viewport_size({"width": 390, "height": 844})
    step(page, "5")
    expect(page.get_by_role("heading", name="Test result")).to_be_visible()
    shot(page, "16_report_mobile")
    step(page, "4")
    shot(page, "09_scd_mobile")

    assert not errors, errors
    print("E2E PASS")
    browser.close()
