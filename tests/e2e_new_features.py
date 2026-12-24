"""Browser walk-through of the v0.8 features: a data file with better types, live type checks,
UPPER_CASE names with an imported list, the lineage graph, extras and warehouse compare.

Run the app first (see e2e_walkthrough.py), then: python tests/e2e_new_features.py [out_dir]
"""
import json
import re
import sys
import tempfile
from pathlib import Path

import duckdb
from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_rest_source import Api, serving  # noqa: E402

OUT = Path(sys.argv[1] if len(sys.argv) > 1 else "screenshots")
OUT.mkdir(parents=True, exist_ok=True)
TMP = Path(tempfile.mkdtemp())
LOADS = "Load ID,Customer ID,Ship Date,Miles,Freight Amt,Zip,Notes\n" + "".join(
    f"{i},{i % 3 + 1},2026-01-{i:02d},{100 + i},{250 + i}.50,0{4000 + i},ok\n" for i in range(1, 21))


def shot(page, name):
    page.wait_for_timeout(250)
    page.screenshot(path=str(OUT / f"{name}.png"), full_page=True)


src = TMP / "crm.duckdb"
con = duckdb.connect(str(src))
con.execute("CREATE TABLE customers (customer_id INT PRIMARY KEY, customer_name VARCHAR, "
            "signup VARCHAR, active VARCHAR); INSERT INTO customers VALUES "
            "(1,'Ann','2025-01-01','true'),(2,'Bob','2025-02-01','false'),(3,'Cy',NULL,'true');"
            "CREATE VIEW v_active AS SELECT * FROM customers WHERE active = 'true'")
con.close()
(TMP / "loads.csv").write_text(LOADS)
(TMP / "abbr.csv").write_text("Word,Abbreviation\nCustomer,CUST\nFreight,FRT\nBill To,BT\n")

with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={"width": 1360, "height": 900}, accept_downloads=True)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto("http://localhost:8000")
    page.get_by_role("button", name=re.compile("^Start a new project")).click()

    # A data file: tables, rows and types from one upload
    page.get_by_role("tab", name="CSV or Excel file").click()
    page.get_by_label("Source name").fill("tms_files")
    page.get_by_label("Data file", exact=True).set_input_files(str(TMP / "loads.csv"))
    types = page.get_by_test_id("types")
    expect(types.get_by_label("Use date for Ship Date")).to_be_checked()
    expect(types.get_by_label("Use decimal(18,2) for Freight Amt")).to_be_checked()
    expect(types.get_by_label(re.compile("for Zip$"))).to_be_checked()      # text, only shorter
    expect(types.get_by_text("leading zeros")).to_be_visible()
    shot(page, "20_data_file_types")
    types.get_by_role("button", name=re.compile("^Use [0-9]+ types")).click()
    expect(types.get_by_text(re.compile(r"^Changed types \([0-9]+\)"))).to_be_visible()

    # A live source: a sample is not ticked, a full scan is
    page.get_by_role("tab", name="DuckDB").click()
    page.get_by_label("Source name").fill("crm")
    page.get_by_label("File path").fill(str(src))
    page.get_by_label("Offer views as source tables too").check()
    page.get_by_role("button", name="Read metadata").click()
    expect(page.get_by_role("heading", name="Loaded tables (3)")).to_be_visible()
    types.get_by_role("button", name="Check crm on 1,000 rows").click()
    expect(types.get_by_label("Use date for signup").first).not_to_be_checked()
    types.get_by_role("button", name="Skip").click()
    types.get_by_role("button", name="Check crm on every row").click()
    expect(types.get_by_label("Use date for signup").first).to_be_checked()
    expect(types.get_by_label("Use bit for active").first).to_be_checked()
    types.get_by_role("button", name=re.compile("^Use [0-9]+ types")).click()
    state = json.loads(page.evaluate("localStorage['dw-wizard-state-v1']") or "{}")
    assert "password" not in json.dumps(state.get("sources", {})).lower()

    # Step 2 sees numbers and dates, not text
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_role("heading", name="Bus matrix")).to_be_visible()
    loads = page.locator(".table-card").filter(has=page.locator(".tname", has_text="loads"))
    if loads.locator("select").first.input_value() != "fact":
        loads.locator("select").first.select_option("fact")
    view = page.locator(".table-card").filter(has=page.locator(".tname", has_text="v_active"))
    view.locator("select").first.select_option("exclude")

    # Step 3: capitals plus the imported list
    page.get_by_role("button", name="Next").click()
    page.get_by_label("Naming standard").select_option("upper")
    page.locator("summary", has_text="Your abbreviations").click()
    page.get_by_label("Abbreviation list").set_input_files(str(TMP / "abbr.csv"))
    expect(page.get_by_text(re.compile("Added 2 from abbr.csv. 1 line not used"))).to_be_visible()
    page.get_by_label(re.compile("Shorten names with this list")).check()
    expect(page.get_by_label("Name for Freight Amt")).to_have_value("FRT_AMT")
    expect(page.get_by_label("Name for Customer ID")).to_have_value("CUST_ID")
    expect(page.get_by_test_id("naming-status")).to_contain_text("Every column follows")
    shot(page, "21_naming_upper")

    # Lineage: table, then column, back to the file's own column
    page.get_by_role("button", name="Lineage").click()
    frame = page.frame_locator("iframe[title='Lineage graph']")
    fact = frame.locator(".node", has_text="fact_load")
    expect(fact).to_be_visible()
    page.wait_for_timeout(250)
    page.screenshot(path=str(OUT / "22_lineage.png"))
    fact.locator("button").first.click()
    frame.locator("#side li button", has_text="FRT_AMT").first.click()
    expect(frame.locator(".node.on .cols button", has_text="Freight Amt")).to_have_count(2)
    page.wait_for_timeout(250)
    page.screenshot(path=str(OUT / "22b_lineage_column.png"))
    page.get_by_role("button", name="Close", exact=True).click()
    expect(page.locator("dialog.lineage")).to_have_count(0)

    # Sample test: the file's rows are already there
    page.get_by_role("button", name="Step 4b: Keys & rules").click()
    page.get_by_label("Target platform").select_option("duckdb")
    mark = page.get_by_label(re.compile("^Mark dimension rows that were deleted"))
    expect(mark).to_be_checked()
    expect(page.get_by_label("How crm loads")).to_have_value("")
    page.get_by_label("How crm loads").select_option("full")
    page.get_by_label("How tms_files loads").select_option("changes")
    shot(page, "22c_how_sources_load")
    page.get_by_role("button", name="Step 2: Facts & dims").click()
    page.get_by_label("Compare days of loads").fill("30")
    shot(page, "22d_compare_days")
    page.get_by_role("button", name="Step 5: Sample test").click()
    expect(page.get_by_text("Rows from your data file are loaded.")).to_be_visible()
    page.get_by_role("button", name="Pull sample rows").click()
    expect(page.get_by_role("row", name=re.compile(r"crm\.customers 3 live"))).to_be_visible()
    page.get_by_role("button", name="Run test").click()
    expect(page.get_by_role("heading", name="Test result")).to_be_visible(timeout=30000)
    expect(page.get_by_text("Failed SQL steps")).to_have_count(0)

    # A second load, made up from the sample rows
    page.get_by_role("button", name="Make up a second load").click()
    expect(page.get_by_role("heading", name="Made-up changes")).to_be_visible()
    page.get_by_role("button", name="Test both loads").click()
    counts = page.get_by_role("region", name="Gold rows changed by the second load")
    expect(counts).to_be_visible(timeout=30000)
    expect(counts.get_by_role("columnheader", name="Marked deleted")).to_be_visible()
    expect(page.get_by_text("Failed SQL steps")).to_have_count(0)
    shot(page, "22e_second_load")

    # Output: compare with a warehouse that has half of it
    page.get_by_role("button", name="Step 7: Output").click()
    expect(page.get_by_role("option", name="docs/lineage.html")).to_be_visible(timeout=30000)
    page.get_by_role("option", name="docs/lineage.html").click()
    expect(page.frame_locator("iframe.preview").locator(".node").first).to_be_visible()
    page.get_by_role("option", name="sql/03_gold_tables.sql").click()
    gold = page.locator(".file-view pre").inner_text()
    wh = TMP / "wh.duckdb"
    con = duckdb.connect(str(wh))
    con.execute("CREATE SCHEMA gold; CREATE SCHEMA bronze;" + gold)
    con.execute('ALTER TABLE gold.fact_load DROP COLUMN "FRT_AMT"')
    con.close()
    box = page.get_by_test_id("compare")
    box.locator("summary").first.click()
    box.get_by_label("File path").fill(str(wh))
    box.get_by_role("button", name="Compare").click()
    expect(box.get_by_role("row", name=re.compile(r"New column gold\.fact_load\.FRT_AMT"))).to_be_visible()
    shot(page, "23_compare")
    with page.expect_download() as dl:
        box.get_by_role("button", name="Download upgrade_warehouse.sql").click()
    con = duckdb.connect(str(wh))
    con.execute(Path(dl.value.path()).read_text())
    con.close()
    box.get_by_role("button", name="Compare").click()
    expect(box.get_by_text("The warehouse matches the design.")).to_be_visible()

    # Personal data: keep one column for one role, encrypted; Power BI and the script follow
    page.get_by_role("button", name="Step 4b: Keys & rules").click()
    page.get_by_label("Target platform").select_option("tsql")
    page.get_by_role("button", name="Step 4c: Privacy & access").click()
    who = page.locator(".privacy-row").first
    expect(who).to_be_visible(timeout=15000)
    who.get_by_role("radio", name="Keep").check()
    who.get_by_role("button", name="+ new role").click()
    who.get_by_role("switch", name=re.compile("^Encrypt")).check()
    page.get_by_role("switch", name=re.compile("^Limit rows")).check()
    page.get_by_label("Role name").fill("Finance")
    shot(page, "22f_privacy_keep")
    page.get_by_role("button", name="Step 7: Output").click()
    page.get_by_label(re.compile("^Power BI model")).check()
    expect(page.get_by_role("option", name="powerbi/README.md")).to_be_visible(timeout=30000)
    page.get_by_role("option", name="sql/10_security.sql").click()
    expect(page.locator(".file-view pre")).to_contain_text("dwr_finance")
    page.get_by_role("option", name="security/README.md").click()
    shot(page, "22g_who_sees_what")

    # Fabric pipeline with file folders and the alert
    page.get_by_role("button", name="Step 4b: Keys & rules").click()
    page.get_by_label("Target platform").select_option("fabric")
    page.get_by_role("button", name="Step 7: Output").click()
    page.get_by_label("Pipeline definitions (ADF / Fabric)").check()
    page.get_by_label(re.compile("^File folders")).check()
    expect(page.get_by_label(re.compile("^Alert someone"))).to_be_checked()
    page.get_by_label("Email failures to").fill("not an email")
    expect(page.get_by_text("Not an email address: not an email")).to_be_visible()
    page.get_by_label("Email failures to").fill("team@example.com")
    page.get_by_label("Run every day at").fill("06:00")
    page.get_by_text("Deploy from GitHub or Azure DevOps").click()
    page.get_by_label("Add a file for").select_option("github")
    expect(page.get_by_role("option", name=".github/workflows/deploy.yml")).to_be_visible(timeout=30000)
    expect(page.get_by_role("option", name="warehouse.py")).to_be_visible()
    page.get_by_label(re.compile("^Record where")).check()
    expect(page.get_by_label(re.compile("^Stop the run when"))).to_be_checked()
    page.get_by_label(re.compile("^Remove old copies from bronze")).fill("30")
    expect(page.get_by_role("option", name="dq/dq_gate.sql")).to_be_visible(timeout=30000)
    page.get_by_role("option", name="pipeline/fabric/pl_load_warehouse.DataPipeline/pipeline-content.json").click()
    expect(page.locator(".file-view pre")).to_contain_text("Archive text file")
    expect(page.locator(".file-view pre")).to_contain_text("Tell the team")
    shot(page, "24_pipeline_extras")

    # Back in step 1: undo one type, keep the rest of the work
    page.get_by_role("button", name="Step 1: Bronze sources").click()
    types.locator("summary").click()
    row = types.locator("p", has_text="Freight Amt")
    row.get_by_role("button", name="undo").click()
    expect(page.get_by_text(re.compile("^Types changed"))).to_be_visible()
    expect(types.locator("p", has_text="Freight Amt")).to_have_count(0)
    page.get_by_role("button", name="Step 3: Naming").click()
    expect(page.get_by_label("Naming standard")).to_have_value("upper")

    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_role("button", name="Lineage").click()
    expect(page.frame_locator("iframe[title='Lineage graph']").locator(".node").first).to_be_visible()
    page.wait_for_timeout(250)
    page.screenshot(path=str(OUT / "25_lineage_mobile.png"))

    page.set_viewport_size({"width": 1360, "height": 900})
    page.reload()
    # A live API: paste an address, look at what was found, add it
    page.get_by_role("button", name="Step 1: Bronze sources").click()
    page.get_by_role("tab", name="REST API").click()
    page.get_by_label("Source name").fill("web_shop")
    with serving(Api()) as base:
        shot(page, "20b_source_cards")
        page.get_by_label("API address").fill(base + "/orders?page=1")
        page.get_by_role("button", name="Try it").click()
        found = page.get_by_test_id("rest-found")
        expect(found.get_by_role("heading", name=re.compile("^Found 7 records"))).to_be_visible(timeout=15000)
        shot(page, "20c_rest_found")
        found.get_by_role("button", name="Add").click()
    expect(page.get_by_role("status")).to_contain_text("orders")
    expect(page.get_by_role("heading", name="Loaded tables (5)")).to_be_visible()
    # Skipping the optional steps gives the same names as opening them
    page.once("dialog", lambda d: d.accept())
    page.get_by_role("button", name="New", exact=True).click()
    page.get_by_role("button", name=re.compile("^Try the demo")).click()
    expect(page.get_by_role("heading", name="Bus matrix")).to_be_visible(timeout=15000)
    page.get_by_role("button", name="Next").click()
    page.get_by_role("button", name=re.compile("^Step 7:")).click()
    page.get_by_role("option", name="sql/03_gold_tables.sql").click(timeout=30000)
    expect(page.locator(".file-view pre")).to_contain_text("[dim_customer]")
    page.get_by_role("option", name="sources/load_tables.py").click()
    # Two systems that both keep customers: one dimension, and the five C's
    import shared_scenarios as S
    two = S.project(joined=False)
    (TMP / "two.dwwizard.json").write_text(two.model_dump_json(by_alias=True))
    page.set_viewport_size({"width": 1360, "height": 900})
    page.locator("input[type=file][accept='.json']").set_input_files(str(TMP / "two.dwwizard.json"))
    page.get_by_role("button", name=re.compile("^Step 2:")).click()
    page.get_by_role("button", name="Make it one customer").click()
    group = page.get_by_test_id("shared-group")
    expect(group.get_by_label("Match column 1 of crm: Customers")).to_be_visible()
    group.get_by_label("Match column 1 of crm: Customers").select_option("VatNumber")
    group.get_by_label("Match column 1 of erp: Clients").select_option("VatNo")
    shot(page, "26_shared_customer")
    page.get_by_role("button", name=re.compile("^Step 4:")).click()
    expect(page.get_by_text("crm · dim_customer")).to_be_visible()
    expect(page.get_by_text("erp · dim_customer")).to_have_count(0)     # set up once
    page.get_by_role("button", name=re.compile("^Step 6:")).click()
    tiles = page.get_by_test_id("five-cs")
    expect(tiles.get_by_text("2 questions below")).to_be_visible(timeout=15000)
    page.get_by_label("How old may crm be").select_option("2")
    expect(tiles.get_by_text("1 question below")).to_be_visible(timeout=15000)
    page.get_by_label("How old may erp be").select_option("any")
    tiles.get_by_role("button", name=re.compile("^Conformed")).click()
    expect(page.get_by_text(re.compile("is also in crm_customers"))).to_be_visible()
    shot(page, "26b_five_cs")
    page.get_by_role("button", name=re.compile("^Step 7:")).click()
    page.get_by_role("option", name="sql/02_silver_views.sql").click(timeout=30000)
    expect(page.locator(".file-view pre")).to_contain_text("customer_match_id")
    assert not errors, errors
    print("E2E PASS")
    browser.close()
