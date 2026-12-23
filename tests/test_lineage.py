"""Lineage: every gold value traces back to a source column, for every shape of design."""
import json
import re

import pytest

import industry as I
from dwwizard.design import build_design
from dwwizard.lineage import lineage, lineage_html
from dwwizard.project import Naming, Rule, RuleValue, ScdChoice
from dwwizard.naming import standardize_schema_names

OWN = {"sk", "scd_from", "scd_to", "scd_current", "audit"}


def upstream(g, start):
    ups = {}
    for x in g["links"]:
        ups.setdefault(tuple(x["to"]), []).append(tuple(x["from"]))
    seen, todo = set(), [start]
    while todo:
        x = todo.pop()
        if x not in seen:
            seen.add(x)
            todo += ups.get(x, [])
    return seen


def check(p):
    d = build_design(p)
    g = lineage(d, p)
    ids = [t["id"] for t in g["tables"]]
    assert len(ids) == len(set(ids))
    for t in d.gold:
        for c in t.columns:
            if c.role in OWN or "__TODAY" in (c.expr or "") or c.name.lower().startswith(
                    "snapshot_date"):
                continue
            seen = upstream(g, (f"gold:{t.name}", c.name))
            assert any(x[0].startswith("source:") for x in seen), (t.name, c.name, c.role)
    return d, g


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("scd", [1, 2, 3, 4, 6, 7])
@pytest.mark.parametrize("grain", ["line", "allocate", "header", "both"])
def test_every_gold_column_reaches_a_source(name, scd, grain):
    p = I.project(I.load(name)["tables"])
    p.keys.audit_dim = True
    p.grain_choices = {h.line: grain for h in p.suggestions.header_lines}
    for s in p.suggestions.tables:
        if s.kind.value == "dimension":
            t = next(x for x in p.schema_.tables if x.full_name.lower() == s.key)
            cols = [c.name for c in t.columns if c.name not in s.natural_key and
                    not c.foreign_key]
            p.scd[s.key] = ScdChoice(type=scd, tracked=cols[:2], mini=cols[2:3])
    check(p)


def test_upper_case_and_rules():
    tables = I.load("retail")["tables"]
    p = I.project(tables)
    t = p.schema_.tables
    p.naming = Naming(**standardize_schema_names(
        {x.full_name: [(c.name, c.data_type) for c in x.columns] for x in t}, None, "upper"))
    line = next(x for x in t if any(c.name == "discount" for c in x.columns) or
                sum(c.data_type.startswith("decimal") for c in x.columns) >= 2)
    nums = [c.name for c in line.columns if c.data_type.startswith("decimal")]
    p.rules = [Rule(id="r1", table=line.full_name.lower(), kind="derive", output="net", op="-",
                    left=RuleValue(column=nums[0]), right=RuleValue(column=nums[-1]))]
    _, g = check(p)
    made = [x for x in g["links"] if x["to"][1] == "NET" and x["to"][0].startswith("silver:")]
    assert {x["from"][1] for x in made} == {nums[0], nums[-1]}
    assert "NET" in made[0]["how"].upper()


def test_page_is_self_contained_and_safe():
    p = I.project(I.load("retail")["tables"])
    p.name = "</script><b>x"
    html = lineage_html(build_design(p), p, "dark")
    assert 'data-theme="dark"' in html and "http" not in html.replace(
        "http://www.w3.org/2000/svg", "")
    raw = re.search(r'type="application/json">(.*?)</script>', html, re.S).group(1)
    assert json.loads(raw)["name"] == p.name
