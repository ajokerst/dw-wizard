"""Readable dimensions: empty text -> 'Unknown', yes/no flags -> Yes / No / Unknown."""
import pytest

import test_fact_types as T
from dwwizard.design import build_design
from dwwizard.output import bundle_files
from dwwizard.project import Rule
from dwwizard.sample import SampleTable, run_test
from dwwizard.sqlgen import finalize, silver_views

EXTRA = ("wms,dbo,products,is_discontinued,bit,Y,N,,\n"
         "wms,dbo,products,size_code,char(2),Y,N,,\n"
         "wms,dbo,products,color,varchar(20),Y,N,,\n"
         "wms,dbo,products,list_price,\"decimal(10,2)\",Y,N,,\n")
COLS = ["product_id", "product_name", "is_discontinued", "size_code", "color", "list_price"]
ROWS = [[1, "Pallet", True, "L", "Blue", "9.50"], [2, None, False, None, None, None],
        [3, "Crate", None, "M", "Red", "4.00"]]
PROD = "wms.dbo.products"


@pytest.fixture(autouse=True)
def extra(monkeypatch):
    monkeypatch.setattr(T, "CSV", T.CSV + EXTRA)


def samples():
    sm = T.samples()
    sm[PROD] = SampleTable(columns=COLS, rows=ROWS)
    return sm


def dim(p):
    d, con = T.fresh(p)
    T.build(p, d, con, samples())
    return d, con.execute("SELECT product_id, product_name, is_discontinued, size_code, color, "
                          "list_price FROM gold.dim_product WHERE product_id > 0 "
                          "ORDER BY 1").fetchall()


def test_text_and_flags_are_readable():
    d, rows = dim(T.project())
    assert [r[:5] for r in rows] == [(1, "Pallet", "Yes", "L", "Blue"),
                                     (2, "Unknown", "No", "Unknown", "Unknown"),
                                     (3, "Crate", "Unknown", "M", "Red")]
    assert rows[1][5] is None                       # numbers stay empty, not 'Unknown'
    g = next(g for g in d.gold if g.name == "dim_product")
    types = {c.name: c.ctype for c in g.columns}
    assert types["is_discontinued"].base == "varchar"
    assert types["size_code"].length == 7           # wide enough for 'Unknown'


def test_switch_off_keeps_source_values():
    p = T.project()
    p.keys.readable_dims = False
    _, rows = dim(p)
    assert rows[1][1:5] == (None, False, None, None)


def test_rules_still_compare_source_values():
    p = T.project()
    p.rules = [Rule(id="r1", table=PROD, kind="filter", column="is_discontinued", op="=",
                    value="false")]
    _, rows = dim(p)
    assert [r[0] for r in rows] == [2]


def test_facts_are_not_changed():
    d = build_design(T.project())
    s = next(s for s in d.silver if s.name == "receipt")
    assert not any(c.expr for c in s.columns)


def test_sample_test_and_all_targets():
    p = T.project()
    rep = run_test(p, build_design(p), samples())
    assert not [s.error for s in rep.steps if not s.ok], [s.error for s in rep.steps if not s.ok]
    for target in ("tsql", "fabric", "spark", "duckdb"):
        p = T.project(target)
        view = next(finalize(v.sql, target, pretty=False) for v in silver_views(
            build_design(p), p)[0] if v.label == "silver.product")
        assert "'Unknown'" in view and "'Yes'" in view
        assert bundle_files(p)
