"""Rows that leave: dimension members get is_deleted, filtered fact rows are removed.

A filter rule added after rows reached gold must leave gold the way a rebuild would build it,
and dimensions must flag exactly the members that are gone.
"""
import os
import random
import shutil
import subprocess

import duckdb
import pytest
import sqlglot

import industry as I
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.project import FactSettings, Naming, Rule, ScdChoice
from dwwizard.sample import load_bronze
from dwwizard.sqlgen import finalize, gold_ddl, gold_loads, q, qt, schema_ddl, silver_views
from test_reload_matches_rebuild import GRAINS, fact_rows, type1


def step(con, p, batch):
    """One load: the views as the project says now, bronze refilled, gold loaded."""
    d = build_design(p)
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, {}, [], [])
    views, problems = silver_views(d, p)
    assert not problems
    for s in d.silver:
        con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
    load_bronze(con, d, batch, [], [])
    for v in views:
        con.execute(f"CREATE OR REPLACE VIEW {qt('silver', v.label[7:])} AS "
                    f"{finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    return d


def rows(con, sql):
    return sorted(con.execute(sql).fetchall(), key=str)


def snapshot(con, d):
    return {g.name: rows(con, f"SELECT * FROM gold.{g.name}") for g in d.gold}


# ---------------------------------------------------------------- a small warehouse
SHOP = {
    "stores": ["store_id|int|k", "store_name|varchar(40)", "city|varchar(40)"],
    "sales": ["sale_id|int|k", "store_id|int||stores.store_id", "sale_date|date",
              "amount|decimal(10,2)", "note|varchar(10)"],
}
STORES = [[1, "North", "Columbus"], [2, "South", "Akron"]]
SALES = [[10, 1, "2026-01-05", "5.00", "ok"], [11, 2, "2026-01-06", "7.00", "ok"]]


def shop(scd=1, extract="full", rules=(), **keys):
    p = I.project(SHOP)
    p.extracts = {"s": extract}
    for t in p.suggestions.tables:
        if t.table == "stores":
            t.kind = type(t.kind)("dimension")
            p.scd[t.key] = ScdChoice(type=scd, tracked=["city"],
                                     mini=["store_name"] if scd == 5 else [])
        else:
            t.kind = type(t.kind)("fact")
    for k, v in keys.items():
        setattr(p.keys, k, v)
    p.rules = list(rules)
    return p


def batch(stores=STORES, sales=SALES):
    return I.samples(SHOP, {"stores": stores, "sales": sales})


def drop(table, column, value, enabled=True):
    return Rule(id=f"r_{table}", table=f"s.dbo.{table}", kind="filter", column=column, op="<>",
                value=value, enabled=enabled)


def flags(con):
    """store_id -> the set of is_deleted values over its versions (unknown member left out)."""
    out = {}
    for k, f in con.execute("SELECT store_id, is_deleted FROM gold.dim_store "
                            "WHERE store_id <> -1").fetchall():
        out.setdefault(k, set()).add(f)
    return out


def unknown_flag(con):
    return con.execute("SELECT DISTINCT is_deleted FROM gold.dim_store "
                       "WHERE store_id = -1").fetchall()


@pytest.mark.parametrize("scd", [0, 1, 2, 3, 4, 5, 6, 7])
def test_deleted_returned_and_empty_extract(scd):
    p, con = shop(scd), duckdb.connect()
    d = step(con, p, batch())
    step(con, p, batch(stores=[[1, "North", "Toledo"], STORES[1]]))      # a second version
    assert flags(con) == {1: {False}, 2: {False}}
    versions = len(rows(con, "SELECT * FROM gold.dim_store"))
    one_gone = [[2, "South", "Akron"]]
    step(con, p, batch(stores=one_gone))
    assert flags(con) == {1: {True}, 2: {False}}                         # every version
    assert unknown_flag(con) == [(False,)]
    assert len(rows(con, "SELECT * FROM gold.dim_store")) == versions   # no new version
    if scd in (2, 6, 7):
        assert con.execute("SELECT COUNT(*) FROM gold.dim_store WHERE store_id = 1 AND "
                           "is_current").fetchone()[0] == 1
    if scd == 7:
        assert dict(con.execute("SELECT store_id, is_deleted FROM gold.dim_store_current "
                                "WHERE store_id > 0").fetchall()) == {1: True, 2: False}
    if scd == 4:
        assert "is_deleted" not in [c[0] for c in con.execute(
            "DESCRIBE gold.dim_store_history").fetchall()]
    before = snapshot(con, d)
    step(con, p, batch(stores=one_gone))
    assert snapshot(con, d) == before                                    # nothing to change
    step(con, p, batch(stores=[]))                                       # failed extract
    assert flags(con) == {1: {True}, 2: {False}}
    step(con, p, batch(stores=[[1, "North", "Toledo"], STORES[1]]))
    assert flags(con) == {1: {False}, 2: {False}}
    assert con.execute("SELECT data_type FROM information_schema.columns WHERE table_name = "
                       "'dim_store' AND column_name = 'is_deleted'").fetchone() == ("BOOLEAN",)


@pytest.mark.parametrize("scd", [1, 2])
def test_changes_only_absent_key_is_not_deleted_but_filtered_is(scd):
    rule = drop("stores", "store_name", "TEST", enabled=False)
    p, con = shop(scd, "changes", [rule]), duckdb.connect()
    step(con, p, batch())
    step(con, p, batch(stores=[STORES[1]]))          # store 1 just not in bronze
    assert flags(con) == {1: {False}, 2: {False}}
    rule.enabled = True
    marked = [[1, "TEST", "Columbus"], STORES[1]]
    step(con, p, batch(stores=marked))
    assert flags(con) == {1: {True}, 2: {False}}
    assert con.execute("SELECT COUNT(*) FROM gold.dim_store WHERE store_name = 'TEST'"
                       ).fetchone()[0] == 0          # a filtered copy never loads
    rule.enabled = False                             # switched off: the store comes back
    step(con, p, batch(stores=STORES))
    assert flags(con) == {1: {False}, 2: {False}}


@pytest.mark.parametrize("extract", ["full", "changes"])
@pytest.mark.parametrize("append_only", [False, True])
def test_filtered_fact_rows_leave_and_come_back(extract, append_only):
    rule = drop("sales", "note", "test", enabled=False)
    p, con = shop(extract=extract, rules=[rule]), duckdb.connect()
    for t in p.suggestions.tables:
        p.facts[t.key] = FactSettings(append_only=append_only)
    step(con, p, batch())
    sales = [[10, 1, "2026-01-05", "5.00", "test"], SALES[1]]
    step(con, p, batch(sales=sales))
    ids = "SELECT sale_id FROM gold.fact_sale"
    assert rows(con, ids) == [(10,), (11,)]
    rule.enabled = True
    step(con, p, batch(sales=sales))
    assert rows(con, ids) == [(11,)]
    rule.enabled = False
    step(con, p, batch(sales=sales))
    assert rows(con, ids) == [(10,), (11,)]
    rule.enabled = True
    step(con, p, batch(sales=[]))                    # nothing landed: nothing is evidence
    assert rows(con, ids) == [(10,), (11,)]


def test_newest_copy_decides_in_a_changes_source():
    tables = {"sales": ["sale_id|int|k", "modified_at|datetime", "note|varchar(10)",
                        "amount|decimal(10,2)"]}
    p = I.project(tables)
    p.suggestions.tables[0].kind = type(p.suggestions.tables[0].kind)("fact")
    p.rules = [drop("sales", "note", "test")]
    con = duckdb.connect()
    old, new = [1, "2026-01-01 00:00:00", "ok", "1"], [1, "2026-01-02 00:00:00", "test", "1"]
    step(con, p, I.samples(tables, {"sales": [old, [2, old[1], "ok", "2"]]}))
    # an older filtered copy next to a newer good one: the row stays
    stale = [2, "2025-01-01 00:00:00", "test", "9"]
    step(con, p, I.samples(tables, {"sales": [old, new, [2, old[1], "ok", "2"], stale]}))
    assert rows(con, "SELECT sale_id FROM gold.fact_sale") == [(2,)]


def test_snapshot_history_is_left_alone():
    p, con = shop(rules=[drop("sales", "note", "test", enabled=False)]), duckdb.connect()
    key = next(t.key for t in p.suggestions.tables if t.table == "sales")
    p.facts[key] = FactSettings(fact_type="current_state", snapshot_each_load=True)
    step(con, p, batch())
    p.rules[0].enabled = True
    step(con, p, batch(sales=[[10, 1, "2026-01-05", "5.00", "test"], SALES[1]]))
    assert rows(con, "SELECT sale_id FROM gold.fact_sale") == [(10,), (11,)]


def test_column_added_to_an_existing_warehouse_gets_filled():
    p, con = shop(2), duckdb.connect()
    step(con, p, batch())
    con.execute("ALTER TABLE gold.dim_store ALTER COLUMN is_deleted DROP NOT NULL")
    con.execute("UPDATE gold.dim_store SET is_deleted = NULL")   # as compare's script leaves it
    step(con, p, batch(stores=[STORES[1]]))
    assert flags(con) == {1: {True}, 2: {False}}


# ---------------------------------------------------------------- design choices
def names(p, table="dim_store"):
    d = build_design(p)
    return [c.name for c in d.gold_by_name(table).columns]


def test_which_dimensions_get_the_column():
    assert "is_deleted" in names(shop())
    assert "is_deleted" not in names(shop(extract="changes"))
    assert "is_deleted" not in names(shop(mark_deleted=False))
    assert "is_deleted" in names(shop(extract="changes",
                                      rules=[drop("stores", "city", "x")]))
    assert "is_deleted" not in names(shop(extract="changes",
                                          rules=[drop("sales", "note", "x")]))
    assert "is_deleted" not in names(shop(5), "dim_store_profile")
    off = shop(mark_deleted=False)
    assert "is_deleted" not in "".join(bundle_files(off).values())


@pytest.mark.parametrize("keys", [{"unknown_member": False}, {"strategy": "hash"},
                                  {"readable_dims": False}])
def test_key_settings(keys):
    p, con = shop(2, **keys), duckdb.connect()
    step(con, p, batch())
    step(con, p, batch(stores=[STORES[1]]))
    assert flags(con) == {1: {True}, 2: {False}}


@pytest.mark.parametrize("standard", ["house", "dbt", "upper"])
def test_fixed_name_under_naming_standards(standard):
    p = shop()
    p.naming = Naming(standard=standard)
    d, con = build_design(p), duckdb.connect()
    step(con, p, batch())
    step(con, p, batch(stores=[STORES[1]]))
    g = next(g for g in d.gold if g.is_dim)
    assert "is_deleted" in [c.name for c in g.columns]
    assert rows(con, f"SELECT is_deleted FROM gold.{g.name}") == [(False,), (False,), (True,)]


@pytest.mark.parametrize("standard", ["readable", "upper"])
def test_a_source_column_called_is_deleted_is_left_alone(standard):
    tables = {"stores": SHOP["stores"] + ["is_deleted|bit"], "sales": SHOP["sales"]}
    p = I.project(tables)
    p.extracts, p.naming.standard = {"s": "full"}, standard
    d, con = build_design(p), duckdb.connect()
    g = next(g for g in d.gold if g.is_dim)
    mine = [c for c in g.columns if c.name.lower() == "is_deleted"]
    assert [c.role for c in mine] == ["attribute"]
    b = I.samples(tables, {"stores": [s + [True] for s in STORES], "sales": SALES})
    step(con, p, b)
    step(con, p, I.samples(tables, {"stores": [STORES[1] + [True]], "sales": SALES}))
    assert rows(con, f"SELECT DISTINCT {q(mine[0].name)} FROM gold.{g.name} "
                     f"WHERE {q(g.natural_key[0])} > 0") == [("Yes",)]


def test_composite_natural_key():
    tables = {"bins": ["site|int|k", "bin_no|int|k", "label|varchar(20)"],
              "moves": ["move_id|int|k", "site|int", "bin_no|int", "qty|int"]}
    p = I.project(tables)
    p.extracts = {"s": "full"}
    for t in p.suggestions.tables:
        t.kind = type(t.kind)("dimension" if t.table == "bins" else "fact")
    con = duckdb.connect()
    two = [[1, 1, "a"], [1, 2, "b"]]
    d = step(con, p, I.samples(tables, {"bins": two, "moves": [[1, 1, 1, 3]]}))
    assert len(next(g for g in d.gold if g.is_dim).natural_key) == 2
    step(con, p, I.samples(tables, {"bins": two[:1], "moves": [[1, 1, 1, 3]]}))
    assert rows(con, "SELECT bin_number, is_deleted FROM gold.dim_bin WHERE bin_number > 0") == \
        [(1, False), (2, True)]


# ---------------------------------------------------------------- the other targets
@pytest.mark.parametrize("target", ["tsql", "fabric", "spark"])
@pytest.mark.parametrize("output", ["sql", "dbt"])
def test_other_targets_parse(target, output):
    p = shop(2, rules=[drop("stores", "city", "x"), drop("sales", "note", "test")])
    p.target, p.output.output = target, output
    d = build_design(p)
    found = []
    for g, stmts in gold_loads(d):
        for st in stmts:
            if "filtered" in st.label or "deleted" in st.label or "returned" in st.label:
                sql = finalize(st.sql, target)
                sqlglot.parse_one(sql, read="tsql" if target == "fabric" else target)
                found.append(st.label.split(" ", 1)[1])
                assert "TRUE" not in sql or target == "spark"
    assert found == ["mark deleted members", "unmark returned members", "remove filtered rows"]
    files = bundle_files(p)
    if output == "dbt":
        fact = next(v for k, v in files.items() if k.endswith("fact_sale.sql"))
        assert "post_hook=drop_filtered" in fact and "THEN DELETE" in fact
        dim = next(v for k, v in files.items() if k.endswith("dim_store.sql"))
        assert "load_relation(this)" in dim


# ---------------------------------------------------------------- reload equals rebuild
def some_rules(tables, kinds, wanted, rng):
    """One filter rule per chosen table, on a column that is not a key or a link."""
    out = []
    for t, cols in tables.items():
        if kinds[t] not in wanted:
            continue
        plain = [I._col(c) for c in cols]
        plain = [(n, typ) for n, typ, fl, ref in plain if "k" not in fl and not ref
                 and typ.split("(")[0] in ("int", "bigint", "decimal", "float", "varchar")]
        if not plain:
            continue
        name, typ = rng.choice(plain)
        text = typ.startswith("varchar")
        out.append(Rule(id=f"r_{t}", table=f"s.dbo.{t}", kind="filter", column=name,
                        op="not_in" if text else ">",
                        values=["A", "B", "AA", "AB", "BA", "AAA"] if text else [],
                        value=None if text else ("10" if "int" in typ else "20")))
    return out


def setup(name, grain, extract, rules):
    p = type1(I.project(I.load(name)["tables"]))
    p.extracts = {"s": extract}
    p.grain_choices = {h.line: grain for h in p.suggestions.header_lines}
    p.rules = rules
    return p


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("extract", ["full", "changes"])
def test_facts_after_new_filter_rules_match_a_rebuild(name, grain, extract):
    tables = I.load(name)["tables"]
    sug = I.project(tables).suggestions
    pairs = sug.header_lines
    if grain != "line" and not pairs:
        pytest.skip("no header and line tables")
    kinds = {t.table: t.kind.value for t in sug.tables}
    gone = {t for t, k in kinds.items() if k in ("fact", "bridge")
            and t not in {h.header.split(".")[-1] for h in pairs}} if extract == "full" else set()
    removed = 0
    for seed in range(1):
        rng = random.Random(f"filter{name}{grain}{extract}{seed}")
        one = I.random_rows(tables, rng)
        two = I.mutate(tables, one, rng, delete=gone)
        three = I.mutate(tables, two, rng, delete=gone)
        b = [I.samples(tables, I.as_rows(x)) for x in (one, two, three)]
        rules = some_rules(tables, kinds, ("fact", "bridge"), rng)
        con, clean = duckdb.connect(), duckdb.connect()
        step(con, setup(name, grain, extract, []), b[0])
        for x in b[1:]:
            step(con, setup(name, grain, extract, rules), x)
        d = step(clean, setup(name, grain, extract, rules), b[-1])
        for g in d.gold:
            if g.is_dim or not g.grain or g.grain_expr:
                continue
            alive = extract == "full"
            assert fact_rows(d, con, g, alive_only=alive) == fact_rows(d, clean, g), \
                f"{g.name} seed {seed}"
            # nothing filtered out is left behind
            s = next(s for s in d.silver if s.name == g.silver)
            if s.unfiltered:
                on = " AND ".join(f"a.{q(k)} = f.{q(k)}" for k in g.grain)
                have = ", ".join(f"f.{q(k)}" for k in g.grain)
                left = (f"SELECT {have} FROM gold.{g.name} f WHERE EXISTS (SELECT 1 FROM "
                        f"({finalize(s.unfiltered, 'duckdb')}) a WHERE {on}) AND NOT EXISTS "
                        f"(SELECT 1 FROM silver.{s.name} a WHERE {on})")
                assert rows(con, left) == [], g.name
                removed += len(rows(con, f"SELECT 1 FROM ({finalize(s.unfiltered, 'duckdb')})"))
    assert removed


def members(con, table, keys):
    cols = ", ".join(f"CAST({q(k)} AS VARCHAR)" for k in keys)
    return {tuple(r) for r in con.execute(f"SELECT {cols} FROM {table}").fetchall()}


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("scd", [1, 2, 4, 7])       # the named test covers every type
@pytest.mark.parametrize("extract", ["full", "changes"])
def test_dimensions_flag_exactly_the_members_that_left(name, scd, extract):
    tables = I.load(name)["tables"]
    sug = I.project(tables).suggestions
    kinds = {t.table: t.kind.value for t in sug.tables}
    dims = {t for t, k in kinds.items() if k in ("dimension", "lookup")}
    rng = random.Random(f"dims{name}{scd}{extract}")
    one = I.random_rows(tables, rng)
    two = I.mutate(tables, one, rng, delete=dims if extract == "full" else set())
    three = I.mutate(tables, two, rng, delete=dims if extract == "full" else set())
    rules = some_rules(tables, kinds, ("dimension", "lookup"), rng)

    def make(on):
        p = setup(name, "line", extract,
                  [r.model_copy(update={"enabled": on}) for r in rules])
        for t in p.suggestions.tables:
            if t.kind.value in ("dimension", "lookup"):
                src = next(x for x in p.schema_.tables if x.full_name.lower() == t.key)
                cols = [c.name for c in src.columns if c.name not in t.natural_key
                        and not c.foreign_key]
                p.scd[t.key] = ScdChoice(type=scd, tracked=cols[:2])
        return p
    con = duckdb.connect()
    ever: dict[str, set] = {}
    for i, x in enumerate((one, two, three)):
        d = step(con, make(i > 0), I.samples(tables, I.as_rows(x)))
        for g in d.gold:
            if not g.is_dim or "is_deleted" not in [c.name for c in g.columns]:
                continue
            nk = g.natural_key
            s = next(s for s in d.silver if s.name == g.silver)
            here = members(con, f"silver.{s.name}", nk)
            landed = members(con, f"({finalize(s.unfiltered, 'duckdb')})", nk) \
                if s.unfiltered else here
            was = ever.setdefault(g.name, set())
            gone = was - here if extract == "full" else (was & landed) - here
            was |= here
            unknown = tuple("-1" for _ in nk)
            flagged = members(con, f"gold.{g.name} WHERE is_deleted", nk)
            assert flagged == gone - {unknown}, (g.name, i)
            assert not flagged & members(con, f"gold.{g.name} WHERE NOT is_deleted", nk)
    back = make(False)                               # rules off, every row there again
    d = step(con, back, I.samples(tables, I.as_rows({t: {**one[t], **three[t]}
                                                     for t in tables})))
    for g in d.gold:
        if g.is_dim and "is_deleted" in [c.name for c in g.columns]:
            here = members(con, f"silver.{g.silver}", g.natural_key)
            assert not members(con, f"gold.{g.name} WHERE is_deleted", g.natural_key) & here


# ---------------------------------------------------------------- real dbt
DBT = os.environ.get("DWW_DBT") or shutil.which("dbt") or "/tmp/venv-tools/bin/dbt"


# Each case is six dbt builds. Set DWW_DBT_ALL=1 for every SCD type.
DBT_CASES = [(1, "full"), (2, "changes")]
if os.environ.get("DWW_DBT_ALL"):
    DBT_CASES += [(n, "full") for n in (0, 2, 3, 4, 5, 6, 7)] + [(1, "changes")]


@pytest.mark.skipif(not os.path.exists(DBT), reason="dbt-duckdb is not installed")
@pytest.mark.parametrize("scd,extract", DBT_CASES)
def test_real_dbt_matches_the_sql_output(tmp_path, scd, extract):
    rules = [drop("stores", "city", "x", enabled=False),
             drop("sales", "note", "test", enabled=False)]

    def make(on):
        p = shop(scd, extract, [r.model_copy(update={"enabled": on}) for r in rules])
        p.output.output, p.output.project_name = "dbt", "wh"
        return p
    proj, db = tmp_path / "dbt" / "wh", tmp_path / "wh.duckdb"

    def dbt_run(on, b):
        for path, text in bundle_files(make(on)).items():
            f = tmp_path / path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
        (proj / "profiles.yml").write_text(
            f"wh:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n      path: {db}\n")
        d = build_design(make(on))
        con = duckdb.connect(str(db))
        for s in schema_ddl("duckdb"):
            con.execute(s)
        load_bronze(con, d, {}, [], [])
        for s in d.silver:
            con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
        load_bronze(con, d, b, [], [])
        con.close()
        r = subprocess.run([DBT, "build", "--exclude-resource-type", "test", "--profiles-dir", str(proj), "--project-dir", str(proj)],
                           capture_output=True, text=True,
                           env={**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"})
        assert r.returncode == 0, r.stdout[-3000:]

    moved = [[1, "North", "Toledo"], STORES[1]]
    bad_sale = [[10, 1, "2026-01-05", "5.00", "test"], SALES[1]]
    steps = [(False, batch()),
             (False, batch(stores=moved)),
             (True, batch(stores=[STORES[1]], sales=bad_sale)),      # deleted and filtered
             (True, batch(stores=[])),                               # failed extract
             (True, batch(stores=[[1, "North", "x"], STORES[1]])),   # filtered out
             (False, batch(stores=moved, sales=bad_sale))]           # rules off, all back
    sql = duckdb.connect()
    for i, (on, b) in enumerate(steps):
        d = step(sql, make(on), b)
        dbt_run(on, b)
        con = duckdb.connect(str(db))
        cols = "store_id, is_deleted"
        for where in ("store_id > 0", "store_id = -1"):
            got = rows(con, f"SELECT DISTINCT {cols} FROM gold.dim_store WHERE {where}")
            want = rows(sql, f"SELECT DISTINCT {cols} FROM gold.dim_store WHERE {where}")
            assert got == want, (i, where)
        for g in d.gold:
            if not g.is_dim:
                assert rows(con, f"SELECT sale_id FROM gold.{g.name}") == \
                    rows(sql, f"SELECT sale_id FROM gold.{g.name}"), i
        con.close()


@pytest.mark.parametrize("target", ["tsql", "fabric"])
@pytest.mark.parametrize("mode", ["full", "changes"])
def test_no_condition_where_sql_server_needs_a_value(target, mode):
    """sqlglot writes FALSE as (1 = 0): fine in WHERE, a syntax error in VALUES or COALESCE."""
    import re
    for name in I.NAMES:
        p = I.project(I.load(name)["tables"], target=target)
        p.extracts = {"s": mode}
        for path, text in bundle_files(p).items():
            if path.endswith(".sql"):
                left = re.sub(r"ON \(?1 = 1\)?", "", text)
                assert not re.search(r"\b1 = [01]\b", left), (name, path)
