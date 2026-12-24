"""Step 6b: metrics and business questions. Numbers are checked against hand-computed ones
on rows loaded into DuckDB."""
from __future__ import annotations

import random

import duckdb
import industry
import pytest
from fastapi.testclient import TestClient
from sqlglot import exp, parse_one

from dwwizard import metrics as M
from dwwizard.api import app
from dwwizard.design import build_design
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import Metric, MetricFilter, Naming, Question, ScdChoice
from dwwizard.sqlgen import finalize, gold_loads, qt

TABLES = {
    "customers": ["customer_id|int|k", "customer_name|varchar(50)", "city|varchar(50)|n"],
    "loads": ["load_id|int|k", "customer_id|int||customers.customer_id", "ship_date|date",
              "due_date|date|n", "delivered_date|date|n", "status|varchar(20)", "miles|int|n",
              "cost|decimal(10,2)|n", "hazmat|bit|n"],
    "invoices": ["invoice_id|int|k", "customer_id|int||customers.customer_id",
                 "invoice_date|date", "amount|decimal(10,2)"],
    "warehouses": ["warehouse_id|int|k", "warehouse_name|varchar(50)"],
    "inventory": ["inventory_id|int|k", "warehouse_id|int||warehouses.warehouse_id",
                  "snapshot_date|date", "quantity_on_hand|int", "unit_price|decimal(10,2)"],
}
ROWS = {
    "customers": [[1, "Acme", "Columbus"], [2, "Birch", "Dayton"], [3, "Cole", None]],
    "loads": [
        [1, 1, "2026-03-01", "2026-03-05", "2026-03-04", "Delivered", 100, "500.00", True],
        [2, 1, "2026-03-02", "2026-03-05", "2026-03-07", "Delivered", 300, "300.00", False],
        [3, 2, "2026-04-01", "2026-04-03", "2026-04-03", "Delivered", 10, "200.00", False],
        [4, 2, "2026-04-02", "2026-04-04", None, "Open", None, None, None],
        [5, 99, "2026-04-03", None, "2026-04-09", "Delivered", 0, "50.00", False],
    ],
    "invoices": [[1, 1, "2026-03-10", "700.00"], [2, 2, "2026-04-10", "500.00"],
                 [3, 3, "2026-04-11", "90.00"]],
    "warehouses": [[1, "East"]],
    "inventory": [[1, 1, "2026-03-01", 40, "2.00"], [2, 1, "2026-03-02", 60, "3.00"]],
}

NAME = "dim_customer.customer_name"


def count(ident="loads", **kw):
    return Metric(id=ident, name=ident, kind="count", table="fact_load", **kw)


def total(ident, table, column, **kw):
    return Metric(id=ident, name=ident, kind="sum", table=table, column=column, **kw)


def mine():
    return [
        count(),
        total("cost", "fact_load", "cost", format="currency"),
        total("miles", "fact_load", "miles", format="whole"),
        total("revenue", "fact_invoice", "amount", format="currency"),
        Metric(id="margin", name="Margin", kind="difference", top="revenue", bottom="cost",
               format="currency"),
        Metric(id="cpm", name="Cost per mile", kind="ratio", top="cost", bottom="miles"),
    ]


def project(target="duckdb", metrics=None, **kw):
    p = industry.project(TABLES, target, **kw)
    p.metrics = mine() if metrics is None else metrics
    return p


def loaded(p):
    d = build_design(p)
    con, failed = M.scratch(p, d, industry.samples(TABLES, ROWS))
    assert failed == ""
    return d, con


def run(p, metric_id, by=(), d=None, con=None):
    if con is None:
        d, con = loaded(p)
    m = next(x for x in p.metrics if x.id == metric_id)
    rows = con.execute(finalize(M.metric_sql(m, d, p, list(by)), "duckdb")).fetchall()
    if not by:
        return None if rows[0][0] is None else float(rows[0][0])
    return {r[:-1] if len(r) > 2 else r[0]: None if r[-1] is None else float(r[-1])
            for r in rows}


# ---------------------------------------------------------------- numbers
def test_ratio_is_totals_divided_not_an_average_of_ratios():
    p = project()
    d, con = loaded(p)
    assert run(p, "cpm", d=d, con=con) == pytest.approx(1050 / 410)      # not (5+1+20)/3
    got = run(p, "cpm", [NAME], d, con)
    assert got["Acme"] == pytest.approx(2.0)                             # not (5+1)/2
    assert got["Birch"] == pytest.approx(20.0)
    assert got["Unknown"] is None                                        # 50 / 0 miles


def test_zero_denominator_and_nulls():
    p = project()
    p.metrics += [count("none", filters=[MetricFilter(column="status", value="Nope")]),
                  Metric(id="over_none", name="x", kind="ratio", top="loads", bottom="none"),
                  Metric(id="none_over", name="y", kind="ratio", top="none", bottom="loads"),
                  Metric(id="avg", name="avg", kind="average", table="fact_load",
                         column="cost")]
    d, con = loaded(p)
    assert run(p, "over_none", d=d, con=con) is None
    assert run(p, "none_over", d=d, con=con) == 0
    assert run(p, "avg", d=d, con=con) == pytest.approx(262.5)           # NULL cost ignored
    assert run(p, "miles", d=d, con=con) == 410


def test_integer_average_and_ratio_do_not_truncate():
    p = project(metrics=[Metric(id="a", name="a", kind="average", table="fact_load",
                                column="miles"), count(), total("m", "fact_load", "miles"),
                         Metric(id="r", name="r", kind="ratio", top="loads", bottom="m")])
    d, con = loaded(p)
    assert run(p, "a", d=d, con=con) == pytest.approx(102.5)
    assert run(p, "r", d=d, con=con) == pytest.approx(5 / 410)


def test_on_time_percent_from_suggestions():
    p = project(metrics=[])
    d = build_design(p)
    p.metrics = M.suggest(d, p)
    pct = next(m for m in p.metrics if m.name.startswith("On-time %"))
    assert pct.format == "percent"
    assert run(p, pct.id) == pytest.approx(2 / 3)       # 2 of the 3 with both dates


def test_two_facts_margin_by_customer_and_by_month():
    p = project()
    d, con = loaded(p)
    assert run(p, "margin", [NAME], d, con) == {
        "Acme": -100, "Birch": 300, "Cole": 90, "Unknown": -50}
    assert run(p, "margin", d=d, con=con) == 240
    by_month = con.execute(finalize(M.metric_sql(
        p.metrics[4], d, p, ["dim_date.month_name"]), "duckdb")).fetchall()
    assert [(r[0], r[1], float(r[2])) for r in by_month] == [
        (2026, "March", -100.0), (2026, "April", 340.0)]
    losses_first = con.execute(finalize(M.metric_sql(p.metrics[4], d, p, [NAME]),
                                        "duckdb")).fetchall()
    assert [r[0] for r in losses_first][:2] == ["Acme", "Unknown"]


def test_filters_on_dimension_columns_and_every_operator():
    def n(column, op, value=None, values=()):
        p = project(metrics=[count(filters=[MetricFilter(column=column, op=op, value=value,
                                                         values=list(values))])])
        return run(p, "loads")
    city = "dim_customer.city"
    assert n(city, "=", "Columbus") == 2
    assert n(city, "<>", "Columbus") == 3              # Dayton twice, and the unknown customer
    assert n(city, "in", values=["Columbus", "Dayton"]) == 4
    assert n(city, "not_in", values=["Columbus"]) == 3
    assert n(city, "contains", "olumb") == 2
    assert n(city, "starts_with", "Day") == 2
    assert n("delivered_date", "is_null") == 1
    assert n("delivered_date", "not_null") == 4
    assert n("miles", ">", "10") == 2
    assert n("ship_date", ">=", "2026-04-01") == 3
    assert n("hazmat", "=", "yes") == 1
    assert n("hazmat", "=", "false") == 3
    assert n("dim_date.month", "=", "4") == 3


def test_quotes_in_a_value_stay_a_value():
    p = project(metrics=[count(filters=[MetricFilter(column="status",
                                                     value="x' OR '1'='1")])])
    assert run(p, "loads") == 0


def test_unknown_member_is_not_another_customer():
    p = project(metrics=[Metric(id="c", name="Customers served", kind="count_distinct",
                                table="fact_load", column="customer_key")])
    assert run(p, "c") == 2


def test_type_2_history_does_not_double_count():
    p = project()
    k = "s.dbo.customers"
    p.scd = {k: ScdChoice(type=2, tracked=["city"])}
    d = build_design(p)
    rows = {**ROWS, "loads": ROWS["loads"] + [
        [6, 1, "2030-01-01", None, None, "Open", 5, "10.00", False]]}
    con, failed = M.scratch(p, d, industry.samples(TABLES, rows))
    assert failed == ""
    s = next(x for x in d.silver if x.name == "customer")
    con.execute(f"UPDATE {qt('bronze', s.bronze_name)} SET city = 'Cincinnati' "
                "WHERE customer_id = 1")
    con.execute('DELETE FROM "gold"."fact_load"')
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    assert con.execute('SELECT COUNT(*) FROM "gold"."dim_customer" '
                       "WHERE customer_id = 1").fetchone()[0] == 2
    assert run(p, "loads", d=d, con=con) == 6
    assert run(p, "loads", [NAME], d, con) == {"Acme": 3, "Birch": 2, "Unknown": 1}
    assert run(p, "loads", ["dim_customer.city"], d, con) == {
        "Columbus": 2, "Cincinnati": 1, "Dayton": 2, "Unknown": 1}


def test_upper_case_names_and_metrics_written_in_lower_case():
    p = project()
    found = standardize_schema_names(
        {t.full_name: [(c.name, c.data_type) for c in t.columns] for t in p.schema_.tables},
        {}, "upper")
    p.naming = Naming(**{**found, "standard": "upper"})
    p.metrics[3].column = "invoice_amt"         # this standard spells it INVOICE_AMT
    d, con = loaded(p)
    assert any(c.name == "COST" for c in d.gold_by_name("fact_load").columns)
    assert run(p, "margin", ["dim_customer.customer_nm"], d, con)["Acme"] == -100


def test_a_dimension_linked_twice():
    tables = {"places": ["place_id|int|k", "city|varchar(20)"],
              "trips": ["trip_id|int|k", "origin_place_id|int||places.place_id",
                        "dest_place_id|int||places.place_id", "trip_date|date", "miles|int"]}
    p = industry.project(tables)
    p.metrics = [Metric(id="t", name="Trips", kind="count", table="fact_trip")]
    d = build_design(p)
    con, _ = M.scratch(p, d, industry.samples(tables, {
        "places": [[1, "A"], [2, "B"]],
        "trips": [[1, 1, 2, "2026-01-01", 5], [2, 1, 1, "2026-01-02", 5]]}))
    paths = [x["path"] for x in M.dimension_options(d, d.gold_by_name("fact_trip"))
             if x["path"].endswith(".city")]
    assert len(paths) == 2 and paths[0] != paths[1]
    for path, want in zip(paths, ({"A": 2}, {"A": 1, "B": 1})):
        assert run(p, "t", [path], d, con) == want
    first = M.build_query(p.metrics, d, p, ["dim_place.city"])
    assert not first.problems and "2 times; using" in first.notes[0]
    both = M.build_query(p.metrics, d, p, paths)
    assert len(set(both.columns)) == 3
    assert con.execute(finalize(both.sql, "duckdb")).fetchall()


# ---------------------------------------------------------------- what cannot work
def test_problems_are_plain_sentences():
    p = project()
    d = build_design(p)

    def why(**kw):
        m = Metric(**{"id": "z", "name": "z", "table": "fact_load", **kw})
        p.metrics = mine() + [m]
        return " / ".join(M.problems(m, d, p))

    assert "not in fact_load" in why(column="gone")
    assert "not a number" in why(column="status")
    assert "identifier" in why(column="load_id")
    assert "not in the design" in why(table="fact_gone", column="cost")
    assert "No column picked" in why()
    assert "Filter: Column nope" in why(kind="count",
                                        filters=[MetricFilter(column="nope", value="1")])
    assert "Loads has no link to Warehouses" in why(
        kind="count", filters=[MetricFilter(column="dim_warehouse.warehouse_name", value="1")])
    assert "not a number" in why(kind="count",
                                 filters=[MetricFilter(column="miles", value="far")])
    assert "needs a value" in why(kind="count", filters=[MetricFilter(column="status")])
    assert "not a date" in why(kind="count",
                               filters=[MetricFilter(column="ship_date", value="May")])
    assert "uses itself" in why(kind="ratio", top="z", bottom="cost")
    assert "deleted" in why(kind="ratio", top="nope", bottom="cost")
    assert "level at a point in time" in why(table="fact_inventory", column="quantity_on_hand")
    assert "Average it instead" in why(table="fact_inventory", column="unit_price")
    loop = [Metric(id="a", name="a", kind="ratio", top="b", bottom="cost"),
            Metric(id="b", name="b", kind="ratio", top="a", bottom="cost")]
    p.metrics = mine() + loop
    assert any("circle" in x for x in M.problems(loop[0], d, p))
    with pytest.raises(ValueError, match="circle"):
        M.metric_sql(loop[0], d, p)


def test_resolve_for_power_bi():
    p = project()
    d = build_design(p)
    m = count(filters=[MetricFilter(column="dim_customer.city", value="Dayton")])
    before = (p.model_dump(), m.model_dump())
    r = M.resolve(m, d, p)
    assert r.ok and r.table == "fact_load" and r.column is None
    ref = r.filters[0].column
    assert (ref.dim, ref.column, ref.key_col, ref.dim_sk) == (
        "dim_customer", "city", "customer_key", "customer_key")
    assert (p.model_dump(), m.model_dump()) == before
    margin = M.resolve(p.metrics[4], d, p)
    assert [x.table for x in margin.leaves()] == ["fact_invoice", "fact_load"]


# ---------------------------------------------------------------- questions
def ask(p, text):
    d = build_design(p)
    got = M.match(text, d, p)
    p.metrics += got["add"]
    q = Question(id="q1", text=text, metrics=got["metrics"], by=got["by"])
    p.questions = [q]
    return d, q, got


def test_match_finds_metrics_and_by_from_words():
    p = project()
    _, _, got = ask(p, "Which clients are losing us money?")
    assert got["metrics"] == ["margin"] and got["by"] == [NAME]
    _, _, got = ask(project(), "How many shipments by month?")
    assert got["metrics"] == ["loads"] and got["by"] == ["ship_date_key.month_name"]
    _, _, got = ask(project(), "Are we losing money by month?")
    assert got["by"] == ["dim_date.month_name"]             # two tables: each one's own date
    _, _, got = ask(project(), "What is our spend per customer city?")
    assert got["metrics"] == ["cost"] and got["by"] == ["dim_customer.city"]


def test_match_suggests_margin_when_you_have_none():
    p = project(metrics=[])
    d, q, got = ask(p, "Which customers are losing us money?")
    assert [m.kind for m in got["add"]].count("difference") == 1
    assert M.answer(q, d, p).status == "ready"


def test_answers_say_exactly_what_is_missing():
    p = project()
    p.metrics.append(total("units", "fact_inventory", "inventory_id"))
    d = build_design(p)
    assert M.answer(Question(id="a", text="?"), d, p).needs == ["No metric picked"]
    p.metrics.append(Metric(id="inv", name="Stock lines", kind="count",
                            table="fact_inventory"))
    got = M.answer(Question(id="b", text="?", metrics=["inv"], by=[NAME]), d, p)
    assert got.status == "needs"
    assert len(got.needs) == 1 and "has no link to" in got.needs[0]
    assert "(fact_inventory, dim_customer)" in got.needs[0]
    got = M.answer(Question(id="c", text="?", metrics=["margin"], by=["status"]), d, p)
    assert got.status == "needs"
    bare = industry.project({"notes": ["note_id|int|k", "note_date|date", "score|int"]})
    got = M.answer(Question(id="d", text="Which customers cost us the most?"),
                   build_design(bare), bare)
    assert "Nothing in the design has cost" in got.needs
    assert "Nothing in the design has customer" in got.needs
    p.metrics[0].enabled = False
    assert M.answer(Question(id="e", text="?", metrics=["loads"]), d, p).needs == [
        "loads is switched off"]


# ---------------------------------------------------------------- suggestions
def test_suggest_keeps_yours_and_ids_are_stable():
    p = project(metrics=[])
    d = build_design(p)
    first = M.suggest(d, p)
    assert [m.id for m in first] == [m.id for m in M.suggest(d, p)]
    assert len({m.name.lower() for m in first}) == len(first)
    assert any(m.kind == "count" and m.name == "Loads" for m in first)
    assert any(m.format == "currency" and m.kind == "sum" for m in first)
    assert not any(m.kind == "sum" and m.column in ("quantity_on_hand", "unit_price")
                   for m in first)
    yours = count("mine_1", filters=[])
    yours.name = "My loads"
    p.metrics = [yours, first[1].model_copy(update={"name": "Renamed"})]
    again = M.suggest(d, p)
    assert first[0].id not in [m.id for m in again]        # same definition as yours
    assert first[1].id not in [m.id for m in again]
    assert p.metrics[1].name == "Renamed"
    assert not any("mine_1" != x.top and x.top == first[0].id for x in again)


def _checked(p, d):
    """Every suggestion runs, and no sum adds up what does not add up."""
    for m in p.metrics:
        assert M.problems(m, d, p) == [], (m.name, M.problems(m, d, p))
        if m.kind == "sum":
            g = d.gold_by_name(m.table)
            assert M.additivity(d, g, m.column) == "additive", m.name
            assert M.measure_additivity(g.silver, m.column) == "additive", m.name


@pytest.mark.parametrize("name", industry.NAMES)
def test_every_industry_suggestion_runs(name):
    tables = industry.load(name)["tables"]
    p = industry.project(tables)
    d = build_design(p)
    p.metrics = M.suggest(d, p)
    assert p.metrics
    _checked(p, d)
    rows = industry.as_rows(industry.random_rows(tables, random.Random(5)))
    con, failed = M.scratch(p, d, industry.samples(tables, rows))
    assert failed == ""
    for m in p.metrics:
        g = next((x for x in d.gold if x.name == (m.table or "")), None)
        con.execute(finalize(M.metric_sql(m, d, p), "duckdb")).fetchall()
        if g:
            for option in M.dimension_options(d, g)[:3]:
                sql = M.metric_sql(m, d, p, [option["path"]])
                con.execute(finalize(sql, "duckdb")).fetchall()


def _tsql_safe(sql: str) -> None:
    tree = parse_one(sql, read="tsql")
    for agg in tree.find_all(exp.AggFunc):
        inside = [n for n in agg.walk() if n is not agg]
        assert not any(isinstance(n, (exp.AggFunc, exp.Subquery, exp.Select, exp.Exists))
                       for n in inside), sql
        if isinstance(agg, exp.Avg):
            assert isinstance(agg.this, exp.Cast) and "FLOAT" in agg.this.to.sql("tsql"), sql
    for div in tree.find_all(exp.Div):
        left = div.this.this if isinstance(div.this, exp.Paren) else div.this
        assert isinstance(left, exp.Cast) and "FLOAT" in left.to.sql("tsql"), sql
    assert not list(tree.find_all(exp.Boolean)), sql


@pytest.mark.parametrize("target", ["tsql", "fabric", "spark"])
def test_sql_parses_on_every_target(target):
    dialect = "spark" if target == "spark" else "tsql"
    for tables in [TABLES] + [industry.load(n)["tables"] for n in industry.NAMES]:
        p = industry.project(tables, target)
        d = build_design(p)
        p.metrics = M.suggest(d, p)
        if tables is TABLES:
            p.metrics += [count("flag", filters=[MetricFilter(column="hazmat", value="true")]),
                          *mine()[1:]]
        for m in p.metrics:
            r = M.resolve(m, d, p)
            table = r.leaves()[0].table
            paths = [x["path"] for x in M.dimension_options(d, d.gold_by_name(table))]
            months = [x for x in paths if x.endswith("month_name")]
            for by in ([], paths[:1], months[:1]):
                got = M.build_query([m], d, p, by)
                if got.problems:
                    continue
                sql = finalize(got.sql, target)
                parse_one(sql, read=dialect)
                if dialect == "tsql":
                    _tsql_safe(sql)


# ---------------------------------------------------------------- files, doc, API
def test_files_in_the_zip():
    p = project(metrics=[])
    d = build_design(p)
    assert M.files(d, p) == {}
    assert not any(k.startswith("metrics/") for k in bundle_files(p))
    assert "## Metrics" not in bundle_files(p)["docs/design.md"]

    p = project("tsql")
    p.questions = [Question(id="a", text="Who loses money?", metrics=["margin"], by=[NAME]),
                   Question(id="b", text="Are we late?\nDROP TABLE x;")]
    out = bundle_files(p)
    assert "Run in: the SQL Server" in out["metrics/questions.sql"]
    assert out["metrics/questions.sql"].count("ORDER BY") == 1
    assert not any(k.startswith("sql/") and "metric" in k for k in out)
    assert "metrics/" not in out["deploy/plan.json"]
    assert "cost divided by miles" in out["metrics/README.md"]
    doc = out["docs/design.md"]
    assert "## Metrics" in doc and "## Questions" in doc
    assert "1 of 2 can be answered" in doc and "Needs: No metric picked" in doc
    assert "metrics/README.md" in out["README.md"]


def test_the_emitted_files_run():
    p = project()
    p.questions = [Question(id="a", text="Who loses money?", metrics=["margin"], by=[NAME])]
    d, con = loaded(p)
    out = M.files(d, p)
    answers = []
    for name in ("metrics/metrics.sql", "metrics/questions.sql"):
        for statement in duckdb.extract_statements(out[name]):
            answers.append(con.execute(statement).fetchall())
    assert len(answers) == len(p.metrics) + 1
    assert float(answers[0][0][0]) == 5


def test_dbt_output_mentions_it():
    p = project("duckdb")
    p.output.output = "dbt"
    assert "not dbt models" in bundle_files(p)["metrics/README.md"]


def test_api():
    client = TestClient(app)
    p = project()
    p.questions = [Question(id="a", text="Who loses money?", metrics=["margin"], by=[NAME])]
    body = p.model_dump(by_alias=True, mode="json")
    got = client.post("/api/metrics", json=body).json()
    assert got["problems"]["margin"] == []
    assert got["questions"]["a"]["status"] == "ready"
    assert NAME in [o["path"] for o in got["questions"]["a"]["by_options"]]
    loads = next(t for t in got["tables"] if t["name"] == "fact_load")
    assert next(c for c in loads["columns"] if c["name"] == "cost")["can_sum"]
    none = client.post("/api/metrics/preview", json={"project": body, "question": "a"}).json()
    assert "No sample rows" in none["message"]
    samples = {k: v.model_dump() for k, v in industry.samples(TABLES, ROWS).items()}
    seen = client.post("/api/metrics/preview",
                       json={"project": body, "samples": samples, "question": "a"}).json()
    assert seen["columns"] == ["customer_name", "Margin"]
    assert seen["rows"][0][0] == "Acme" and float(seen["rows"][0][1]) == -100
    one = client.post("/api/metrics/preview",
                      json={"project": body, "samples": samples, "metrics": ["cpm"]}).json()
    assert one["rows"][0][0] == pytest.approx(1050 / 410)
    found = client.post("/api/metrics/match",
                        json={"project": body, "text": "cost by customer"}).json()
    assert found["by"] == [NAME] and found["metrics"] == ["cost"]


def test_an_encrypted_column_is_not_a_metric_or_a_filter():
    import v09_scenarios as V
    from dwwizard.project import ColumnPrivacy, Metric, MetricFilter, SecuritySettings
    p = V.project("tsql")
    p.security = SecuritySettings(columns=[ColumnPrivacy(
        table="shop.dbo.orders", column="Status", action="keep", encrypt=True)])
    d = build_design(p)
    m = Metric(id="a", name="A", kind="count", table="fact_order",
               filters=[MetricFilter(column="status", op="=", value="ok")])
    assert "encrypted" in M.problems(m, d, p)[0]


def test_sell_means_revenue():
    p = industry.project(industry.load("retail")["tables"])
    got = M.match("Which stores sell the most?", build_design(p), p)
    assert [m.column for m in got["add"]] == ["net_amount"] and not got["missing"]
    assert got["by"] == ["dim_store.store_name"]
