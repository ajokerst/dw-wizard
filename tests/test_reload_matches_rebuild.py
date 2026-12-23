"""Loading in steps must end where a clean rebuild ends.

For every industry schema and grain choice: load a random batch, then a second one with
corrected values, new rows, late dimension members and rows gone. Then build a second
warehouse from the final data only. Facts must agree, looking through the surrogate keys
at the natural keys behind them. Dimensions are Type 1 here, so history does not differ.
"""
import random

import duckdb
import pytest

import industry as I
from dwwizard.design import build_design
from dwwizard.project import FactSettings, ScdChoice
from dwwizard.sample import load_bronze
from dwwizard.sqlgen import finalize, gold_ddl, gold_loads, q, qt, schema_ddl, silver_views


def warehouse(p, *batches):
    d = build_design(p)
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, batches[0], [], [])
    views, problems = silver_views(d, p)
    assert not problems
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    for b in batches:
        for s in d.silver:
            con.execute(f"DELETE FROM {qt('bronze', s.bronze_name)}")
        load_bronze(con, d, b, [], [])
        for _, stmts in gold_loads(d):
            for st in stmts:
                con.execute(finalize(st.sql, "duckdb"))
    return d, con


def fact_rows(d, con, g, alive_only=False):
    """Fact rows with every surrogate key swapped for the natural key it stands for."""
    keys = {lk.key_col: lk for lk in g.links}
    sel, joins = [], []
    for c in g.columns:
        if c.role in ("audit", "durable"):
            continue
        if c.name in keys:
            lk = keys[c.name]
            a = f"x{len(joins)}"
            joins.append(f'LEFT JOIN {qt("gold", lk.dim)} AS {a} ON {a}.{q(lk.dim_sk)} = '
                         f'f.{q(c.name)}')
            sel += [f"CAST({a}.{q(n)} AS VARCHAR)" for n in d.gold_by_name(lk.dim).natural_key]
        else:
            sel.append(f"CAST(f.{q(c.name)} AS VARCHAR)")
    where = ""
    if alive_only:
        on = " AND ".join(f's.{q(k)} = f.{q(k)}' for k in g.grain)
        where = f' WHERE EXISTS (SELECT 1 FROM {qt("silver", g.silver)} AS s WHERE {on})'
    return sorted(con.execute(f'SELECT {", ".join(sel)} FROM {qt("gold", g.name)} AS f '
                              f'{" ".join(joins)}{where}').fetchall(), key=str)


def type1(p):
    for t in p.suggestions.tables:
        if t.kind.value in ("dimension", "lookup"):
            p.scd[t.key] = ScdChoice(type=1)
    return p


GRAINS = ["line", "allocate", "header", "both", "separate"]


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("grain", GRAINS)
@pytest.mark.parametrize("extract", ["full", "changes"])
def test_reload_matches_rebuild(name, grain, extract):
    tables = I.load(name)["tables"]
    sug = I.project(tables).suggestions
    pairs = sug.header_lines
    # Dimension members stay in gold when their source row goes (facts still need them), so
    # only fact and bridge rows are deleted here.
    gone = {t.table for t in sug.tables if t.kind.value in ("fact", "bridge")
            and t.key not in {h.header for h in pairs}} if extract == "full" else set()
    if grain != "line" and not pairs:
        pytest.skip("no header and line tables")
    for seed in range(2):
        rng = random.Random(f"{name}{grain}{extract}{seed}")
        one = I.random_rows(tables, rng)
        two = I.mutate(tables, one, rng, delete=gone)
        three = I.mutate(tables, two, rng, delete=gone)

        def make():
            p = type1(I.project(tables))
            p.extracts = {"s": extract}
            p.grain_choices = {h.line: grain for h in pairs}
            return p
        b = [I.samples(tables, I.as_rows(x)) for x in (one, two, three)]
        d, stepped = warehouse(make(), *b)
        _, clean = warehouse(make(), b[-1])
        for g in d.gold:
            if g.is_dim or not g.grain:
                continue
            got = fact_rows(d, stepped, g, alive_only=True)
            want = fact_rows(d, clean, g)
            assert got == want, f"{g.name} seed {seed}"
            # rows gone from a full copy hold no stock, shares or weights
            if g.zero_missing:
                on = " AND ".join(f's.{q(k)} = f.{q(k)}' for k in g.grain)
                some = " OR ".join(f"f.{q(c)} <> 0" for c in g.zero_missing)
                assert stepped.execute(
                    f'SELECT COUNT(*) FROM {qt("gold", g.name)} AS f WHERE NOT EXISTS (SELECT 1 '
                    f'FROM {qt("silver", g.silver)} AS s WHERE {on}) AND ({some})'
                ).fetchone()[0] == 0


@pytest.mark.parametrize("name", I.NAMES)
def test_second_identical_load_changes_nothing(name):
    """With Type 2 dimensions, mini-dimensions and the audit key on, too."""
    tables = I.load(name)["tables"]
    b = I.samples(tables, I.as_rows(I.random_rows(tables, random.Random(name))))
    p = I.project(tables)
    p.keys.audit_dim = True
    d, con = warehouse(p, b)
    before = {g.name: sorted(con.execute(f"SELECT * FROM gold.{g.name}").fetchall(), key=str)
              for g in d.gold}
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    for g in d.gold:
        assert sorted(con.execute(f"SELECT * FROM gold.{g.name}").fetchall(),
                      key=str) == before[g.name], g.name


@pytest.mark.parametrize("name", I.NAMES)
def test_append_only_facts_never_change_but_unknown_keys_repair(name):
    tables = I.load(name)["tables"]
    rng = random.Random(name)
    one = I.random_rows(tables, rng)
    two = I.mutate(tables, one, rng, delete=set())
    p = type1(I.project(tables))
    p.facts = {t.key: FactSettings(append_only=True) for t in p.suggestions.tables}
    d, before = warehouse(p, I.samples(tables, I.as_rows(one)))
    _, after = warehouse(p, *[I.samples(tables, I.as_rows(x)) for x in (one, two)])
    for g in d.gold:
        if g.is_dim or not g.grain:
            continue
        keys = {lk.key_col for lk in g.links}
        cols = ", ".join(q(c.name) for c in g.columns if c.name not in keys and c.role != "audit")
        old = set(before.execute(f"SELECT {cols} FROM gold.{g.name}").fetchall())
        assert old <= set(after.execute(f"SELECT {cols} FROM gold.{g.name}").fetchall()), g.name


@pytest.mark.parametrize("name", I.NAMES)
def test_industry_classification(name):
    case = I.load(name)
    wrong = []
    for t in I.project(case["tables"]).suggestions.tables:
        want, got = case["kinds"][t.table], t.kind.value
        if got not in want and not (got == "lookup" and "dim" in want):
            wrong.append((t.table, got, want))
    assert not wrong
