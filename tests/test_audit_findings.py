"""One test per finding of the 2026-12-21 audit. Each failed on v0.5.0."""
import pytest

import industry as I
from dwwizard.design import _milestone_lags, build_design
from dwwizard.naming import singular
from dwwizard.output import bundle_files
from dwwizard.project import FactSettings, Rule, ScdChoice
from dwwizard.sample import run_test
from dwwizard.sqlgen import finalize, silver_views
from test_reload_matches_rebuild import warehouse

SHOP = {
    "customers": ["customer_id|int|k", "customer_name|varchar(50)|n", "tier|varchar(20)|n"],
    "products": ["product_id|int|k", "product_name|varchar(50)|n"],
    "orders": ["order_id|int|k", "customer_id|int||customers.customer_id", "order_date|date",
               "due_date|date|n", "ship_date|date|n", "freight|decimal(10,2)|n"],
    "order_lines": ["order_line_id|int|k", "order_id|int||orders.order_id",
                    "product_id|int||products.product_id", "quantity|int",
                    "line_amount|decimal(10,2)|n"]}


def shop(ship=None, tier="Gold", qty=2, customers=True):
    return I.samples(SHOP, {
        "customers": [[1, "Acme", tier]] if customers else [], "products": [[1, "Pallet"]],
        "orders": [[1, 1, "2026-01-01", "2026-01-10", ship, "5.00"]],
        "order_lines": [[1, 1, 1, qty, f"{qty * 10}.00"]]})


def one(con, sql):
    return con.execute(sql).fetchall()


# ---- wrong numbers
def test_bridge_weights_group_by_the_shared_side_not_the_row_id():
    t = {"items": ["item_id|int|k", "item_name|varchar(50)|n"],
         "groups": ["group_id|int|k", "group_name|varchar(50)|n"],
         "item_groups": ["item_group_id|int|k", "item_id|int||items.item_id",
                         "group_id|int||groups.group_id"]}
    b = I.samples(t, {"items": [[1, "Mug"]], "groups": [[1, "A"], [2, "B"], [3, "C"]],
                      "item_groups": [[1, 1, 1], [2, 1, 2], [3, 1, 3]]})
    p = I.project(t)
    d, con = warehouse(p, b)
    g = next(g for g in d.gold if g.kind == "bridge")
    assert g.bridge_group == ["item_id"]
    assert one(con, f"SELECT ROUND(100 * SUM(weighting_factor)) FROM gold.{g.name}") == [(100,)]
    p.facts = {g.key: FactSettings(bridge_group="group_id")}
    assert next(g for g in build_design(p).gold if g.kind == "bridge").bridge_group == ["group_id"]


def test_ship_date_reaches_the_line_fact_after_the_order_ships():
    _, con = warehouse(I.project(SHOP), shop(), shop(ship="2026-01-04"))
    assert one(con, "SELECT ship_date_key FROM gold.fact_order_line") == [(20260104,)]


def test_corrected_row_and_late_customer_reach_the_fact():
    _, con = warehouse(I.project(SHOP), shop(customers=False), shop(qty=3))
    assert one(con, "SELECT f.quantity, c.customer_name FROM gold.fact_order_line f JOIN "
                    "gold.dim_customer c USING (customer_key)") == [(3, "Acme")]


STOCK = {"products": SHOP["products"],
         "warehouses": ["warehouse_id|int|k", "warehouse_name|varchar(30)|n"],
         "stock_on_hand": ["product_id|int||products.product_id",
                           "warehouse_id|int||warehouses.warehouse_id", "quantity_on_hand|int"]}


def stock(rows):
    return I.samples(STOCK, {"products": [[1, "P"], [2, "Q"]], "warehouses": [[1, "East"]],
                             "stock_on_hand": rows})


def test_stock_without_a_declared_key_is_not_counted_twice():
    d, con = warehouse(I.project(STOCK), stock([[1, 1, 40]]), stock([[1, 1, 25]]))
    assert d.gold_by_name("fact_stock_on_hand").grain == ["product_id", "warehouse_id"]
    assert one(con, "SELECT SUM(quantity_on_hand) FROM gold.fact_stock_on_hand") == [(25,)]


@pytest.mark.parametrize("extract,left", [("full", 0), ("changes", 40)])
def test_missing_stock_row_depends_on_how_the_source_loads(extract, left):
    p = I.project(STOCK)
    p.extracts = {"s": extract}
    _, con = warehouse(p, stock([[1, 1, 40], [2, 1, 7]]), stock([[2, 1, 7]]))
    assert one(con, "SELECT quantity_on_hand FROM gold.fact_stock_on_hand WHERE product_id = 1"
               ) == [(left,)]


def test_empty_full_copy_is_a_failed_extract_not_a_wipe():
    p = I.project(STOCK)
    p.extracts = {"s": "full"}
    _, con = warehouse(p, stock([[1, 1, 40]]), stock([]))
    assert one(con, "SELECT quantity_on_hand FROM gold.fact_stock_on_hand") == [(40,)]


def test_header_grain_never_sums_prices_or_readings():
    t = {"orders": ["order_id|int|k", "order_date|date"],
         "order_lines": ["order_line_id|int|k", "order_id|int||orders.order_id", "quantity|int",
                         "selling_price|decimal(10,2)", "temperature|decimal(5,1)|n",
                         "margin_percentage|decimal(5,2)|n", "discount_amount|decimal(9,2)|n",
                         "line_amount|decimal(10,2)"]}
    p = I.project(t)
    p.grain_choices = {"s.dbo.order_lines": "header"}
    cols = [c.name for c in build_design(p).gold_by_name("fact_order").columns]
    assert [c for c in cols if c.startswith("total_")] == \
        ["total_quantity", "total_discount_amount", "total_line_amount"]


def test_snapshot_fact_uses_its_own_date():
    t = {"stores": ["store_id|int|k", "store_name|varchar(50)|n", "city|varchar(50)|n"],
         "inventory_daily": ["store_id|int|k|stores.store_id", "snapshot_date|date|k",
                             "on_hand_qty|int"]}

    def b(city, rows):
        return I.samples(t, {"stores": [[1, "A", city]], "inventory_daily": rows})
    p = I.project(t)
    p.scd = {"s.dbo.stores": ScdChoice(type=2, tracked=["city"])}
    d, con = warehouse(p, b("Akron", [[1, "2020-01-01", 5]]),
                       b("Hilliard", [[1, "2020-01-01", 5], [1, "2020-01-02", 6]]))
    g = d.gold_by_name("fact_inventory_daily")
    assert g.asof == "snapshot_date" and not d.warnings
    # both days are before the move, so both find the Akron version
    assert one(con, "SELECT f.snapshot_date_key, s.city FROM gold.fact_inventory_daily f JOIN "
                    "gold.dim_store s USING (store_key) ORDER BY 1") == \
        [(20200101, "Akron"), (20200102, "Akron")]


# ---- crashes
@pytest.mark.parametrize("grain", ["line", "allocate", "header", "both", "separate"])
def test_mini_dimension_works_in_every_grain_and_holds_the_loaded_profile(grain):
    p = I.project(SHOP)
    p.grain_choices = {"s.dbo.order_lines": grain}
    p.scd = {"s.dbo.customers": ScdChoice(type=5, mini=["tier"])}
    d, con = warehouse(p, shop(tier="Gold"), shop(tier="Silver", ship="2026-01-04"))
    for g in d.gold:
        if g.kind == "fact" and any(lk.dim == "dim_customer_profile" for lk in g.links):
            assert one(con, f"SELECT m.tier FROM gold.{g.name} f JOIN gold.dim_customer_profile "
                            "m USING (customer_profile_key)") == [("Gold",)], g.name


@pytest.mark.parametrize("table", ["products", "receipts"])
def test_mapping_values_on_a_flag(table):
    t = {"products": ["product_id|int|k", "product_name|varchar(50)|n", "is_old|bit|n"],
         "receipts": ["receipt_id|int|k", "product_id|int||products.product_id",
                      "received_date|date", "quantity|int", "is_damaged|bit|n", "is_late|bit|n"]}
    b = I.samples(t, {"products": [[1, "P", True]],
                      "receipts": [[1, 1, "2026-01-01", 5, True, False]]})
    p = I.project(t)
    col = "is_old" if table == "products" else "is_damaged"
    p.rules = [Rule(id="r", table=f"s.dbo.{table}", kind="map_values", column=col,
                    mappings=[{"from": "true", "to": "Gone"}, {"from": "false", "to": "Active"}]),
               Rule(id="f", table=f"s.dbo.{table}", kind="filter", column=col, op="=",
                    value="Gone")]
    _, con = warehouse(p, b)
    where = "dim_product WHERE product_id = 1" if table == "products" else "fact_receipt"
    assert one(con, f"SELECT {col} FROM gold.{where}") == [("Gone",)]


# ---- smaller problems
def test_lags_chain_what_happened_and_compare_plans():
    def pairs(*names):
        return [(a[1], b[1]) for a, b in _milestone_lags([("s", n, n) for n in names])]
    assert pairs("order_date", "due_date", "ship_date") == \
        [("order_date", "ship_date"), ("due_date", "ship_date")]
    assert pairs("scheduled_start_date", "scheduled_end_date", "actual_start_date",
                 "actual_end_date") == [("actual_start_date", "actual_end_date"),
                                        ("scheduled_start_date", "actual_start_date"),
                                        ("scheduled_end_date", "actual_end_date")]


def test_blank_text_reads_unknown():
    t = {"products": ["product_id|int|k", "product_name|varchar(50)|n", "color|varchar(10)|n"]}
    _, con = warehouse(I.project(t), I.samples(t, {"products": [[1, " P ", ""], [2, "Q", "  "]]}))
    assert one(con, "SELECT product_name, color FROM gold.dim_product WHERE product_id > 0 "
                    "ORDER BY product_id") == [(" P ", "Unknown"), ("Q", "Unknown")]


def test_newest_duplicate_wins_and_filters_see_only_it():
    t = {"orders": ["order_id|int|k", "order_date|date", "status|varchar(10)|n",
                    "amount|decimal(9,2)", "updated_at|datetime|n"]}
    b = I.samples(t, {"orders": [
        [1, "2026-01-01", "Open", "10.00", "2026-01-01 08:00:00"],
        [1, "2026-01-01", "Cancelled", "10.00", "2026-01-03 08:00:00"],
        [2, "2026-01-01", "Open", "5.00", "2026-01-05 08:00:00"],
        [2, "2026-01-01", "Open", "9.00", "2026-01-02 08:00:00"]]})
    p = I.project(t)
    p.rules = [Rule(id="r", table="s.dbo.orders", kind="filter", column="status", op="<>",
                    value="Cancelled")]
    _, con = warehouse(p, b)
    assert one(con, 'SELECT order_id, CAST(amount AS DOUBLE) FROM silver."order"') == [(2, 5.0)]


def test_snapshot_day_uses_the_chosen_time_zone():
    p = I.project(STOCK)
    p.keys.time_zone = "America/New_York"
    p.facts = {"s.dbo.stock_on_hand": FactSettings(snapshot_each_load=True)}
    d, con = warehouse(p, stock([[1, 1, 40]]))
    assert one(con, "SELECT snapshot_date = CAST(CURRENT_TIMESTAMP AT TIME ZONE "
                    "'America/New_York' AS DATE) FROM gold.fact_stock_on_hand") == [(True,)]
    for target, text in (("tsql", "'Eastern Standard Time'"), ("spark", "'America/New_York'")):
        assert text in finalize("SELECT __TODAY('America/New_York') AS d", target)


@pytest.mark.parametrize("plural,word", [("diagnoses", "diagnosis"), ("series", "series"),
                                         ("movies", "movie"), ("heroes", "hero"),
                                         ("warehouses", "warehouse"), ("cities", "city")])
def test_singular(plural, word):
    assert singular(plural) == word


def test_step5_reports_corrected_rows():
    p = I.project(SHOP)
    rep = run_test(p, build_design(p), shop(), samples2=shop(qty=9, ship="2026-02-02"))
    assert any("corrected rows already loaded: fact_order_line 1" in s for s in rep.summary)


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("target,output", [("tsql", "sql"), ("fabric", "sql"), ("spark", "sql"),
                                           ("tsql", "dbt"), ("fabric", "pipeline"),
                                           ("tsql", "pipeline")])
def test_every_industry_renders_for_every_target(name, target, output):
    p = I.project(I.load(name)["tables"], target=target)
    p.output.output = output
    p.extracts = {"s": "full"}
    assert bundle_files(p) and not silver_views(build_design(p), p)[1]


def test_pipeline_keeps_bronze_for_changes_only_sources():
    for mode, truncates in (("full", True), ("changes", False)):
        p = I.project(SHOP, target="tsql")
        p.output.output = "pipeline"
        p.extracts = {"s": mode}
        text = bundle_files(p)["pipeline/adf/pipeline/pl_load_warehouse.json"]
        assert ("TRUNCATE" in text) is truncates
