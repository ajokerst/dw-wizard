"""Step 5: the made-up second load, and the report of what it did to gold."""
import dataclasses
import datetime as dt
import decimal
import random
import re

import duckdb
import industry as I
import pytest
from fastapi.testclient import TestClient

from dwwizard import second_load
from dwwizard.api import app
from dwwizard.design import CType, GCol, GTable, build_design
from dwwizard.project import Check, Rule, ScdChoice
from dwwizard.sample import SampleTable, run_test
from dwwizard.sqlgen import q
from test_phase3 import demo_samples, make_project


def run(p, samples, monkeypatch, samples2=None):
    """Make a second load (unless given), run the test, and keep a copy of gold after it."""
    d = build_design(p)
    made = second_load.make(p, d, samples) if samples2 is None else None
    gold, real = {}, second_load.compare

    def spy(con, design):
        for name, g, _ in second_load._gold_names(design):
            after = second_load._rows(con, f'"gold".{q(name)}')
            before = second_load._rows(con, q("before_" + name))
            gold[name] = {"columns": after[0], "after": after[1], "before": before[1],
                          "table": g}
        return real(con, design)

    monkeypatch.setattr(second_load, "compare", spy)
    rep = run_test(p, d, samples, samples2=samples2 if made is None else made.samples2)
    monkeypatch.setattr(second_load, "compare", real)
    return d, made, rep, gold


def failed(rep):
    return [(s.label, s.error) for s in rep.steps if not s.ok]


def matches(value, text):
    if isinstance(value, bool):
        return str(value).lower() == text.lower() or ("Yes" if value else "No") == text
    if isinstance(value, (int, float, decimal.Decimal)):
        return decimal.Decimal(str(value)) == decimal.Decimal(text)
    if isinstance(value, dt.datetime):
        return value == dt.datetime.fromisoformat(text)
    return str(value) == text


def check_visible(d, made, gold):
    """Every listed change can be read back from gold."""
    silver = {s.table: s for s in d.silver}

    def gold_of(table, fact):
        return [(n, v) for n, v in gold.items() if v["table"].silver == silver[table].name
                and n == v["table"].name and v["table"].is_dim != fact
                and not v["table"].junk_cols and not v["table"].mini_of]

    def column(table, bronze):
        return next(c.name for c in silver[table].columns if c.bronze == bronze)

    def key_cols(table):
        return silver[table].natural_key

    def rows_of(table, v, key, when="after"):
        return [r for r in v[when]
                if "/".join(str(r.get(c)) for c in key_cols(table)) == key]

    seen = 0
    for line in made.changes:
        if m := re.match(r"(\S+) (\S+): (\S+) changed from .* to (.*)$", line):
            table, key, col, new = m.groups()
            [(_, v)] = gold_of(table, fact=False)
            name = column(table, col)
            now = [r for r in rows_of(table, v, key) if r.get("is_current", True)]
            assert len(now) == 1 and matches(now[0][name], new), (line, now)
            g = v["table"]
            if g.scd_type in (2, 6) and name in g.tracked:
                assert len(rows_of(table, v, key)) == len(rows_of(table, v, key, "before")) + 1, line
        elif m := re.match(r"(\S+) (\S+): (\S+) corrected from .* to (.*)$", line):
            table, key, col, new = m.groups()
            [(_, v)] = gold_of(table, fact=True)
            (row,), (old,) = rows_of(table, v, key), rows_of(table, v, key, "before")
            name = column(table, col)
            assert matches(row[name], new) and row[name] != old[name], (line, row)
        elif m := re.match(r"(\S+) (\S+): empty (\S+) filled in with (.*)$", line):
            table, key, col, new = m.groups()
            [(_, v)] = gold_of(table, fact=True)
            (row,), (old,) = rows_of(table, v, key), rows_of(table, v, key, "before")
            name = column(table, col)
            date_key = next(k for c, k in v["table"].date_keys
                            if v["table"].date_src[k][1] == name)
            assert old[date_key] == -1 and str(row[date_key]) == new[:10].replace("-", ""), line
        elif m := re.match(r"(\S+) (\S+): new row pointing at (\S+) (\S+)$", line):
            table, key, dim_table, dim_key = m.groups()
            [(_, v)] = gold_of(table, fact=True)
            [(dim_name, dv)] = gold_of(dim_table, fact=False)
            (row,) = rows_of(table, v, key)
            assert not rows_of(table, v, key, "before"), line
            (member,) = rows_of(dim_table, dv, dim_key)
            sk = dv["table"].sk
            assert any(row[lk.key_col] == member[sk] for lk in v["table"].links
                       if lk.dim == dim_name), (line, row, member)
        elif m := re.match(r"(\S+) (\S+): new row$", line):
            table, key = m.groups()
            [(_, v)] = gold_of(table, fact=False)
            assert rows_of(table, v, key) and not rows_of(table, v, key, "before"), line
        elif m := re.match(r"(\S+) (\S+): removed", line):
            table, key = m.groups()
            for _, v in gold_of(table, fact=False) + gold_of(table, fact=True):
                if all(c in v["columns"] for c in key_cols(table)):
                    assert rows_of(table, v, key), line        # history is never dropped
        else:
            continue
        seen += 1
    return seen


def check_counts(rep, gold):
    """The report's numbers against a count made another way, with SQL."""
    for t in rep.second:
        v = gold[t.table]
        g, cols = v["table"], v["columns"]
        ident = (g.natural_key + ["effective_from"] if t.table == g.history else
                 [g.sk] if g.sk in cols else
                 g.grain or [c for c in cols if c != "audit_key"])
        con = duckdb.connect()
        for when in ("before", "after"):
            con.execute(f"CREATE TABLE {when} ({', '.join(q(c) + ' VARCHAR' for c in cols)})")
            if v[when]:
                con.executemany(f"INSERT INTO {when} VALUES ({', '.join('?' * len(cols))})",
                                [[None if r[c] is None else str(r[c]) for c in cols]
                                 for r in v[when]])
        same_key = " AND ".join(f"a.{q(c)} IS NOT DISTINCT FROM b.{q(c)}" for c in ident)
        new = f"FROM after a WHERE NOT EXISTS (SELECT 1 FROM before b WHERE {same_key})"
        n_new = con.execute(f"SELECT COUNT(*) {new}").fetchone()[0]
        n_same = con.execute("SELECT COUNT(*) FROM (SELECT * FROM after INTERSECT ALL "
                             "SELECT * FROM before)").fetchone()[0]
        assert t.added + t.new_versions == n_new, t
        assert t.unchanged == n_same, t
        assert t.added + t.new_versions + t.updated + (t.deleted or 0) + t.unchanged \
            == len(v["after"]), t
        if t.new_versions:
            nk = " AND ".join(f"a.{q(c)} = b.{q(c)}" for c in g.natural_key)
            known = con.execute(f"SELECT COUNT(*) {new} AND EXISTS "
                                f"(SELECT 1 FROM before b WHERE {nk})").fetchone()[0]
            assert t.new_versions == known, t


def industry(name, mode, **kw):
    tables = I.load(name)["tables"]
    rows = I.random_rows(tables, random.Random(1))
    return I.project(tables, extracts={"s": mode}, **kw), I.samples(tables, I.as_rows(rows))


@pytest.mark.parametrize("mode", ["full", "changes"])
@pytest.mark.parametrize("name", I.NAMES)
def test_industry_second_load_shows_in_gold(name, mode, monkeypatch):
    p, samples = industry(name, mode)
    d, made, rep, gold = run(p, samples, monkeypatch)
    assert not failed(rep), failed(rep)
    assert not rep.rerun_changes
    text = "\n".join(made.changes)
    for wanted in (" changed from ", " corrected from ", ": new row pointing at "):
        assert wanted in text, text
    assert check_visible(d, made, gold) >= 4
    assert (": removed" in text) == (mode == "full"), text
    if mode == "changes":
        assert "changes-only source" in text
    check_counts(rep, gold)
    assert rep.second_examples and len({(e.table, e.key) for e in rep.second_examples}) <= 3


@pytest.mark.parametrize("mode", ["full", "changes"])
def test_demo_second_load(mode, monkeypatch):
    p = make_project(extracts={"tms": mode})
    d, made, rep, gold = run(p, demo_samples(), monkeypatch)
    assert not failed(rep), failed(rep)
    assert check_visible(d, made, gold) >= 6
    check_counts(rep, gold)
    counts = {t.table: t for t in rep.second}
    assert (counts["dim_location"].added, counts["dim_location"].new_versions) == (1, 1)
    # The new key stays clear of the orphan codes in the demo, so only the two listed
    # loads are corrected and one is added.
    assert (counts["fact_load"].added, counts["fact_load"].updated) == (1, 2)
    assert all(t.deleted is None for t in rep.second if "is_deleted" not in gold[t.table]["columns"])
    assert any(s.startswith("Second load: ") for s in rep.summary)


@pytest.mark.parametrize("scd", [2, 3, 4, 6])
def test_tracked_column_under_each_history_type(scd, monkeypatch):
    p = make_project(scd={"tms.dbo.customers": ScdChoice(type=scd, tracked=["CustName"])})
    p.scd.update({k: ScdChoice(type=1) for k in ("tms.dbo.locations", "tms.dbo.carriers")})
    d, made, rep, gold = run(p, demo_samples(), monkeypatch)
    assert not failed(rep), failed(rep)
    assert re.search(r"Customers \S+: CustName changed", "\n".join(made.changes)), made.changes
    check_visible(d, made, gold)
    check_counts(rep, gold)
    counts = {t.table: t for t in rep.second}
    if scd == 4:
        assert counts["dim_customer_history"].new_versions == 1
    if scd == 6:
        assert counts["dim_customer"].new_versions == 1


def test_same_samples_same_second_load():
    for p, samples in (industry("banking", "full"), industry("retail", "changes")):
        d = build_design(p)
        before = {k: t.model_dump() for k, t in samples.items()}
        assert second_load.make(p, d, samples) == second_load.make(p, d, samples)
        assert before == {k: t.model_dump() for k, t in samples.items()}     # input untouched


def test_zero_and_one_row(monkeypatch):
    p = make_project(extracts={"tms": "full"})
    empty = second_load.make(p, build_design(p), {})
    assert empty.samples2 == {} and empty.changes == ["Load sample rows first."]
    one = {k: SampleTable(columns=t.columns, rows=t.rows[:1]) for k, t in demo_samples().items()}
    d, made, rep, gold = run(p, one, monkeypatch)
    assert not failed(rep), failed(rep)
    assert not [c for c in made.changes if re.search(r"\S+: removed", c)], made.changes
    assert any("only one sample row" in c for c in made.changes), made.changes
    check_visible(d, made, gold)
    none = {k: SampleTable(columns=t.columns, rows=[]) for k, t in one.items()}
    assert second_load.make(p, build_design(p), none).samples2 == {}


def test_excluded_tables_are_left_alone(monkeypatch):
    p = make_project(kind_overrides={"tms.dbo.loads": "exclude"})
    d, made, rep, _ = run(p, demo_samples(), monkeypatch)
    assert not failed(rep), failed(rep)
    assert "tms.dbo.loads" not in made.samples2
    assert not any(c.startswith("Loads ") for c in made.changes)


def test_rules_and_accepted_values_are_respected(monkeypatch):
    p = make_project()
    p.rules = [Rule(id="r", table="tms.dbo.locations", kind="filter", column="City", op="!=",
                    value="Columbus 2")]
    p.checks = [Check(id="c", table="gold.dim_location", kind="accepted_values",
                      columns=["location_name"], values=["x"])]
    d, made, rep, gold = run(p, demo_samples(), monkeypatch)
    text = "\n".join(made.changes)
    assert "City changed" not in text and "LocName changed" not in text, text
    check_visible(d, made, gold)


def test_composite_and_short_text_keys(monkeypatch):
    tables = {"parts": ["plant|char(2)|k", "part|varchar(3)|k", "label|varchar(20)|n"],
              "moves": ["move_id|int|k", "plant|char(2)||parts.plant", "part|varchar(3)||parts.part",
                        "move_date|date", "qty|int|n"]}
    rows = {"parts": [["AA", "K10", "bolt"], ["AA", "K11", "nut"], ["BB", "K10", "pin"]],
            "moves": [[1, "AA", "K10", "2026-01-05", 3], [2, "AA", "K11", "2026-01-06", 4]]}
    p = I.project(tables, extracts={"s": "full"},
                  kind_overrides={"s.dbo.parts": "dimension", "s.dbo.moves": "fact"})
    d, made, rep, _ = run(p, I.samples(tables, rows), monkeypatch)
    assert not failed(rep), failed(rep)
    added = made.samples2["s.dbo.parts"].rows
    keys = [(r[0], r[1]) for r in added]
    assert len(keys) == len(set(keys))
    assert all(len(a) <= 2 and len(b) <= 3 for a, b in keys), keys
    assert any(c.startswith("parts ") and c.endswith(": new row") for c in made.changes), made.changes


# ---------------------------------------------------------------- how the second load lands
ORDERS = {"orders": ["order_id|int|k", "amount|decimal(10,2)", "updated_at|datetime"]}
FIRST = [[1, "10.00", "2026-01-01 00:00:00"], [2, "20.00", "2026-01-01 00:00:00"]]


def land(mode, second, monkeypatch):
    p = I.project(ORDERS, extracts={"s": mode}, kind_overrides={"s.dbo.orders": "fact"})
    _, _, rep, gold = run(p, I.samples(ORDERS, {"orders": FIRST}), monkeypatch,
                          samples2=I.samples(ORDERS, {"orders": second}))
    assert not failed(rep), failed(rep)
    name = next(n for n in gold if n.startswith("fact_"))
    bronze = next(t.rows for t in rep.tables if t.layer == "bronze")
    return rep, bronze, {r["order_id"]: float(r["amount"]) for r in gold[name]["after"]}


def test_changes_only_source_adds_rows_that_differ(monkeypatch):
    newer = [FIRST[0], [2, "25.00", "2026-02-01 00:00:00"]]
    rep, bronze, amounts = land("changes", newer, monkeypatch)
    assert bronze == 3                      # the unchanged row is not landed twice
    assert amounts == {1: 10, 2: 25}
    assert not [i for i in rep.issues if i.startswith("second load")]


def test_changes_only_row_that_looks_older_is_not_picked_up(monkeypatch):
    older = [[2, "99.00", "2025-12-01 00:00:00"]]
    rep, bronze, amounts = land("changes", older, monkeypatch)
    assert bronze == 3 and amounts == {1: 10, 2: 20}
    assert any("no newer than the copy already loaded" in i for i in rep.issues), rep.issues


def test_full_copy_source_replaces_the_table(monkeypatch):
    rep, bronze, amounts = land("full", [[2, "99.00", "2025-12-01 00:00:00"]], monkeypatch)
    assert bronze == 1 and amounts == {1: 10, 2: 99}        # facts keep the row that left


# ---------------------------------------------------------------- the counts themselves
def test_rows_marked_deleted_are_counted_when_the_column_exists():
    g = GTable(key="k", kind="dimension", name="dim_x", silver="x", sk="x_key",
               natural_key=["id"], columns=[GCol("x_key", CType("bigint"), "sk")])
    d = dataclasses.make_dataclass("D", ["gold"])([g])
    con = duckdb.connect()
    con.execute("CREATE SCHEMA gold")
    con.execute("CREATE TABLE gold.dim_x (x_key INT, id INT, city VARCHAR, is_deleted BOOLEAN)")
    con.execute("INSERT INTO gold.dim_x VALUES (1, 1, 'a', false), (2, 2, 'b', false), "
                "(3, 3, 'c', false)")
    second_load.keep(con, d)
    con.execute("UPDATE gold.dim_x SET is_deleted = true WHERE id = 1")
    con.execute("UPDATE gold.dim_x SET city = 'z' WHERE id = 2")
    (t,), examples = second_load.compare(con, d)
    assert (t.deleted, t.updated, t.unchanged, t.added) == (1, 1, 1, 0)
    assert ("is_deleted", "False", "True") in [(e.column, e.before, e.after) for e in examples]


def test_api_makes_and_runs_a_second_load():
    client = TestClient(app)
    p = make_project().model_dump(mode="json", by_alias=True)
    samples = {k: t.model_dump() for k, t in demo_samples().items()}
    made = client.post("/api/sample/second", json={"project": p, "samples": samples}).json()
    assert made["changes"] and {t["origin"] for t in made["samples2"].values()} == {"made up"}
    rep = client.post("/api/test", json={"project": p, "samples": samples,
                                         "samples2": made["samples2"]}).json()
    assert rep["second"] and rep["second_examples"]
