"""Facts that only compare their last N days (FactSettings.compare_days).

With the window on, a reload must equal a rebuild for every row inside the window, new
rows must arrive however old their date is, and rows outside stay as they were.
"""
import datetime as dt
import random

import pytest
import sqlglot

import industry as I
from dwwizard.design import build_design
from dwwizard.output import dbt_fact_changes, index_statements
from dwwizard.project import FactSettings
from dwwizard.sample import load_bronze
from dwwizard.sqlgen import fact_load, fact_upsert, finalize, gold_loads, q, qt
from test_reload_matches_rebuild import type1, warehouse

DAYS = 15


def make(tables, days=None, dims1=True, target="duckdb", grain="line", append_only=False,
         unknown=True):
    p = I.project(tables, target=target)
    if dims1:
        type1(p)
    p.keys.unknown_member = unknown
    p.grain_choices = {h.line: grain for h in p.suggestions.header_lines}
    for t in p.suggestions.tables:
        if days or append_only:
            p.facts[t.key] = FactSettings(compare_days=days, append_only=append_only)
    return p


def rows(d, con, g):
    """{grain: {column: value}}, surrogate keys swapped for the natural keys behind them."""
    links = {lk.key_col: lk for lk in g.links}
    names, sel, joins = [], [], []
    for c in g.columns:
        if c.role in ("audit", "durable"):
            continue
        if c.name in links:
            lk, a = links[c.name], f"x{len(joins)}"
            joins.append(f'LEFT JOIN {qt("gold", lk.dim)} AS {a} ON {a}.{q(lk.dim_sk)} = '
                         f'f.{q(c.name)}')
            for n in d.gold_by_name(lk.dim).natural_key:
                names.append(f"{c.name}.{n}")
                sel.append(f"CAST({a}.{q(n)} AS VARCHAR)")
        else:
            names.append(c.name)
            sel.append(f"f.{q(c.name)}")
    key = ", ".join(f"f.{q(k)}" for k in g.grain)
    got = con.execute(f'SELECT {key}, {", ".join(sel)} FROM {qt("gold", g.name)} AS f '
                      f'{" ".join(joins)}').fetchall()
    n = len(g.grain)
    return {tuple(map(str, r[:n])): dict(zip(names, r[n:])) for r in got}


def reload(d, con, batch):
    for s in d.silver:
        con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
    load_bronze(con, d, batch, [], [])
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))


def as_day(v):
    return v.date() if isinstance(v, dt.datetime) else v


def cutoff(before, own, days):
    today = dt.datetime.now(dt.timezone.utc).date()
    seen = [as_day(r[own]) for r in before.values() if r[own] is not None]
    return max([d for d in seen if d <= today], default=today) - dt.timedelta(days=days)


def on_unknown(d, g, row):
    for lk in g.links:
        dim = d.gold_by_name(lk.dim)
        unknowns = lk.unknown_values or [lk.unknown_value] * len(dim.natural_key)
        if [str(row[f"{lk.key_col}.{n}"]) for n in dim.natural_key] == \
                [u.strip("'") for u in unknowns]:
            return True
    return False


def batches(name, seed):
    tables = I.load(name)["tables"]
    rng = random.Random(seed)
    one = I.random_rows(tables, rng, 30)
    two = I.mutate(tables, one, rng, delete=set())
    for t, more in I.random_rows(tables, rng, 36).items():     # rows that are new
        for k, r in more.items():
            two[t].setdefault(k, r)
    return tables, I.samples(tables, I.as_rows(one)), I.samples(tables, I.as_rows(two))


@pytest.mark.parametrize("dims1", [True, False], ids=["type1", "suggested_scd"])
@pytest.mark.parametrize("name", I.NAMES)
def test_inside_matches_rebuild_outside_unchanged(name, dims1):
    seen = {"windowed": 0, "skipped": 0, "updated": 0, "new_old": 0}
    for seed in range(3):
        tables, one, two = batches(name, f"w{name}{seed}")
        d, con = warehouse(make(tables, DAYS, dims1), one)
        facts = [g for g in d.gold if not g.is_dim and g.window_days]
        before = {g.name: rows(d, con, g) for g in facts}
        reload(d, con, two)
        ref_d, ref = warehouse(make(tables, None, dims1), one, two)
        if dims1:       # with Type 1 dimensions a rebuild from the last batch is the answer
            ref_d, ref = warehouse(make(tables, None, dims1), two)
        hist_d, hist = warehouse(make(tables, None, dims1), one, two)
        for g in facts:
            old, got = before[g.name], rows(d, con, g)
            want = rows(ref_d, ref, ref_d.gold_by_name(g.name))
            full = rows(hist_d, hist, hist_d.gold_by_name(g.name))
            assert set(got) == set(full)        # nothing lost, nothing extra
            start = cutoff(old, g.window_dates[0], DAYS)
            seen["windowed"] += 1
            for k, row in got.items():
                if k not in old:
                    assert row == full[k], (name, g.name, k)
                    own = row[g.window_dates[0]]
                    seen["new_old"] += own is not None and as_day(own) < start
                    continue
                if k not in want:       # gone from the last batch: nothing to compare with
                    assert row == old[k]
                    continue
                both = (old[k], want[k])
                recent = any(r[n] is not None and as_day(r[n]) >= start
                             for r in both for n in g.window_dates)
                if recent or any(r[g.window_dates[0]] is None for r in both):
                    assert row == want[k], (name, g.name, k)
                    seen["updated"] += row != old[k]
                elif on_unknown(d, g, old[k]):
                    assert row in (old[k], want[k]), (name, g.name, k)
                    if not on_unknown(d, g, want[k]):   # the member arrived: repaired
                        assert row == want[k], (name, g.name, k)
                else:
                    assert row == old[k], (name, g.name, k)
                    seen["skipped"] += row != want[k]
    assert all(seen.values()), seen     # the window was on, and did something both ways


@pytest.mark.parametrize("name", I.NAMES)
def test_append_only_gives_the_same_facts_with_and_without_a_window(name):
    for seed in range(2):
        tables, one, two = batches(name, f"a{name}{seed}")
        d, con = warehouse(make(tables, DAYS, False, append_only=True), one, two)
        e, ref = warehouse(make(tables, None, False, append_only=True), one, two)
        for g in d.gold:
            if not g.is_dim and g.grain:
                assert rows(d, con, g) == rows(e, ref, e.gold_by_name(g.name)), g.name


@pytest.mark.parametrize("grain", ["allocate", "header", "both", "separate"])
def test_other_grains_reload_keeps_every_total_right(grain):
    # Where a window could break a total it is not applied, so the result is the full one.
    tables, one, two = batches("retail", f"g{grain}")
    d, con = warehouse(make(tables, DAYS, grain=grain), one, two)
    e, ref = warehouse(make(tables, None, grain=grain), one, two)
    for g in d.gold:
        if not g.is_dim and g.grain and not g.window_days:
            assert rows(d, con, g) == rows(e, ref, e.gold_by_name(g.name)), g.name
    named = {g.name: g for g in d.gold}
    if grain == "allocate":
        assert not named["fact_pos_transaction_item"].window_days
        assert any("shared header amounts" in w for w in d.warnings)
    if grain == "header":
        assert not named["fact_pos_transaction"].window_days
        assert any("summed line totals" in w for w in d.warnings)


def test_without_unknown_member():
    tables, one, two = batches("retail", "nounknown")
    d, con = warehouse(make(tables, 10000, unknown=False), one, two)
    e, ref = warehouse(make(tables, None, unknown=False), one, two)
    for g in d.gold:
        if not g.is_dim and g.grain:
            assert rows(d, con, g) == rows(e, ref, e.gold_by_name(g.name)), g.name


# ---------------------------------------------------------------- single cases
SHOP = {
    "stores": ["store_id|int|k", "store_name|varchar(20)|n"],
    "sales": ["sale_id|int|k", "store_id|int|n|stores.store_id", "sold_on|date|n",
              "paid_on|date|n", "amount|decimal(10,2)"],
}


def shop(sales, stores=((1, "a"),)):
    return I.samples(SHOP, {"stores": [list(s) for s in stores],
                            "sales": [list(s) for s in sales]})


def amounts(con, g_name="fact_sale"):
    return {k: float(v) for k, v in con.execute(
        f'SELECT sale_id, amount FROM gold.{g_name}').fetchall()}


def shop_design(days=10, **kw):
    p = make(SHOP, days, **kw)
    for t in p.suggestions.tables:      # two dates that can be empty would read as milestones
        p.facts[t.key] = FactSettings(compare_days=days, fact_type="transaction")
    d = build_design(p)
    g = next(g for g in d.gold if not g.is_dim)
    assert g.name == "fact_sale" and g.window_dates[0] == "sold_on", (g.name, g.window_dates)
    return p, d, g


def test_window_rules_row_by_row():
    p = shop_design()[0]
    first = [(1, 1, "2025-03-01", None, 10),      # old
             (2, 1, "2025-05-20", None, 10),      # newest loaded date: the window ends here
             (3, 1, None, None, 10),              # no date
             (4, 1, "2025-05-19", None, 10),      # recent, then moved far back
             (5, 1, "2025-01-01", None, 10),      # old, then moved inside
             (6, 9, "2025-01-01", None, 10),      # store 9 not there yet
             (7, None, "2025-01-01", None, 10),   # no store named
             (8, 1, "2025-01-01", None, 10)]      # old sale, paid much later
    d, con = warehouse(p, shop(first))
    reload(d, con, shop([(1, 1, "2025-03-01", None, 99), (2, 1, "2025-05-20", None, 99),
                         (3, 1, None, None, 99), (4, 1, "2024-01-01", None, 99),
                         (5, 1, "2025-05-15", None, 99), (6, 9, "2025-01-01", None, 99),
                         (7, None, "2025-01-01", None, 99), (8, 1, "2025-01-01", "2025-05-18", 99),
                         (20, 1, "2020-01-01", None, 5)], stores=((1, "a"), (9, "late"))))
    assert amounts(con) == {1: 10, 2: 99, 3: 99, 4: 99, 5: 99, 6: 99, 7: 10, 8: 99, 20: 5}
    assert con.execute('SELECT s.store_name FROM gold.fact_sale f JOIN gold.dim_store s USING '
                       '(store_key) WHERE f.sale_id = 6').fetchone() == ("late",)


def test_window_counts_back_from_the_newest_loaded_date_and_ignores_future_dates():
    # The newest real sale is long ago (a source that stopped): it is still compared. A date
    # typed far in the future must not push the window past everything else.
    p = shop_design()[0]
    d, con = warehouse(p, shop([(1, 1, "2020-01-01", None, 10), (2, 1, "2999-01-01", None, 10),
                                (3, 1, "2019-01-01", None, 10)]))
    reload(d, con, shop([(1, 1, "2020-01-01", None, 99), (2, 1, "2999-01-01", None, 99),
                         (3, 1, "2019-01-01", None, 99)]))
    assert amounts(con) == {1: 99, 2: 99, 3: 10}


def test_zeroed_row_that_comes_back_is_restored_even_when_old():
    p = shop_design()[0]
    p.extracts = {"s": "full"}
    for t in p.suggestions.tables:
        p.facts[t.key] = FactSettings(compare_days=10, on_missing="zero",
                                      fact_type="transaction")
    a, b = (1, 1, "2020-01-01", None, 10), (2, 1, "2025-01-01", None, 10)
    d, con = warehouse(p, shop([a, b]), shop([b]))
    assert amounts(con)[1] == 0
    reload(d, con, shop([a, b]))
    assert amounts(con) == {1: 10, 2: 10}


@pytest.mark.parametrize("name,fact,why", [
    ("banking", "fact_loan", "accumulating snapshot"),
    ("healthcare", "bridge_encounter_diagnosis", "bridge's weights"),
])
def test_unsafe_facts_ignore_the_setting_and_say_so(name, fact, why):
    tables = I.load(name)["tables"]
    d = build_design(make(tables, 30))
    assert not d.gold_by_name(fact).window_days
    assert any(w.startswith(fact) and why in w and "Every row is compared" in w
               for w in d.warnings), d.warnings


@pytest.mark.parametrize("setting,why", [
    (dict(fact_type="current_state"), "current state"),
    (dict(fact_type="current_state", snapshot_each_load=True), "today's rows"),
])
def test_current_state_and_snapshot_each_load(setting, why):
    p = make(SHOP)
    for t in p.suggestions.tables:
        p.facts[t.key] = FactSettings(compare_days=30, **setting)
    d = build_design(p)
    assert not next(g for g in d.gold if not g.is_dim).window_days
    assert any(why in w for w in d.warnings), d.warnings


def test_no_date_is_warned():
    tables = {"stores": SHOP["stores"],
              "sales": ["sale_id|int|k", "store_id|int|n|stores.store_id",
                        "amount|decimal(10,2)"]}
    d = build_design(make(tables, 30))
    assert any("no date column" in w for w in d.warnings), d.warnings


# ---------------------------------------------------------------- generated code
def all_sql(p):
    d = build_design(p)
    return d, [finalize(s.sql, p.target) for _, stmts in gold_loads(d) for s in stmts]


@pytest.mark.parametrize("target", ["duckdb", "tsql", "fabric", "spark"])
def test_off_is_the_default_and_on_is_valid_sql(target):
    tables = I.load("retail")["tables"]
    _, plain = all_sql(make(tables, target=target))
    p = make(tables, target=target)
    for t in p.suggestions.tables:
        p.facts[t.key] = FactSettings(compare_days=None)
    assert all_sql(p)[1] == plain
    assert not any("dw_from" in s for s in plain)
    d, windowed = all_sql(make(tables, 7, target=target))
    assert any("dw_from" in s for s in windowed)
    for s in windowed:
        sqlglot.parse_one(s, read="tsql" if target == "fabric" else target)


def test_new_rows_are_found_before_dimensions_are_joined():
    d = build_design(make(I.load("retail")["tables"]))
    sql = fact_load(d, d.gold_by_name("fact_pos_transaction_item")).sql
    assert sql.index("NOT EXISTS") < sql.index('AS "d1"')
    assert "dw_from" not in sql             # appending is never windowed


def test_indexes_only_with_a_window():
    tables = I.load("retail")["tables"]
    plain = index_statements(build_design(make(tables, target="tsql")))
    extra = [s for s in index_statements(build_design(make(tables, 7, target="tsql")))
             if s not in plain]
    assert any("ix_fact_pos_transaction_item_transaction_id_line_number" in s for s in extra)
    assert any("ix_fact_return_returned_at" in s for s in extra)


@pytest.mark.parametrize("name", I.NAMES)
def test_upper_case_names_run_with_a_window(name):
    tables, one, two = batches(name, f"u{name}")
    p = make(tables, DAYS)
    p.naming.standard = "upper"
    p.keys.time_zone = "America/New_York"
    d, con = warehouse(p, one, two)
    for g in d.gold:
        if g.window_days:
            assert g.window_dates[0] == g.window_dates[0].upper()
            assert "'America/New_York'" in g.window_today
            assert "dw_from" in fact_upsert(d, g)[0].sql


def test_dbt_changes_use_the_window():
    p = shop_design()[0]
    d, con = warehouse(p, shop([(1, 1, "2025-01-01", None, 10), (2, 1, "2025-05-01", None, 10)]))
    for s in d.silver:
        con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
    load_bronze(con, d, shop([(1, 1, "2025-01-01", None, 99), (2, 1, "2025-05-01", None, 99),
                              (3, 1, "2019-01-01", None, 1)]), [], [])
    g = d.gold_by_name("fact_sale")
    sql = dbt_fact_changes(d, g)
    for x in d.silver:
        sql = sql.replace(q(f"__ref__silver_{x.name}__"), qt("silver", x.name))
    for x in d.gold:
        sql = sql.replace(q(f"__ref__{x.name}__"), qt("gold", x.name))
    sql = sql.replace(q("__ref__this__"), qt("gold", g.name))
    cur = con.execute(finalize(sql, "duckdb"))
    got, cols = cur.fetchall(), [c[0] for c in cur.description]
    assert sorted(r[cols.index("sale_id")] for r in got) == [2, 3]     # changed, and new
