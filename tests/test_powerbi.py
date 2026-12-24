"""The Power BI project: valid TMDL structure, names that line up with the warehouse, a safe
star schema, measures and roles. No Power BI runs here; the checker below is strict about the
parts of TMDL the generator uses."""
import json
import random
import re

import pytest

import industry as I
from dwwizard.design import build_design
from dwwizard.naming import STANDARDS, standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.powerbi import build_model, files, friendly, table_name
from dwwizard.project import (AccessRole, ColumnPrivacy, Metric, MetricFilter, Naming,
                              RowAccess, ScdChoice)
from dwwizard.suggest import column_prefix
from test_reload_matches_rebuild import GRAINS, type1, warehouse

TARGETS = ("tsql", "fabric", "spark")

# ---------------------------------------------------------------- a strict TMDL reader
NAME = r"(?:[A-Za-z_][A-Za-z0-9_]*|'(?:[^']|'')+')"
# object keyword -> (keywords allowed inside it, properties allowed)
OBJECTS = {
    "database": ((), ("compatibilityLevel",)),
    "model": ((), ("culture", "defaultPowerBIDataSourceVersion", "sourceQueryCulture")),
    "table": (("column", "measure", "hierarchy", "partition"),
              ("lineageTag", "dataCategory", "isHidden")),
    "column": ((), ("dataType", "isKey", "isHidden", "formatString", "lineageTag",
                    "summarizeBy", "sourceColumn", "sortByColumn")),
    "measure": ((), ("formatString", "displayFolder", "lineageTag")),
    "hierarchy": (("level",), ("lineageTag",)),
    "level": ((), ("lineageTag", "column")),
    "partition": ((), ("mode", "source")),
    "relationship": ((), ("isActive", "crossFilteringBehavior", "securityFilteringBehavior",
                          "fromColumn", "toColumn")),
    "role": (("tablePermission",), ("modelPermission",)),
    "expression": ((), ("lineageTag",)),
    "cultureInfo": ((), ()),
    "tablePermission": ((), ()),
}
VALUES = {"dataType": {"int64", "decimal", "double", "string", "boolean", "dateTime"},
          "summarizeBy": {"none", "sum"}, "mode": {"import"}, "isActive": {"false"},
          "crossFilteringBehavior": {"bothDirections"},
          "securityFilteringBehavior": {"bothDirections"}, "modelPermission": {"read"},
          "dataCategory": {"Time"}}
BARE = {"isKey", "isHidden"}


class Obj:
    def __init__(self, kind, name, expression=None):
        self.kind, self.name, self.expression = kind, name, expression
        self.props, self.children, self.doc = {}, [], []

    def all(self, kind):
        return [c for c in self.children if c.kind == kind]


def unquote(name):
    return name[1:-1].replace("''", "'") if name.startswith("'") else name


def parse(text):
    """Top-level objects. Fails on anything out of place."""
    top, stack, doc = [], [], []            # stack[i] is the open object at depth i
    lines = text.split("\n")
    i = 0
    assert text.endswith("\n") and "\r" not in text and "\ufeff" not in text
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            assert line == "" and not doc, "blank line after a description"
            continue
        depth = len(line) - len(line.lstrip("\t"))
        body = line[depth:]
        assert body == body.strip(), f"spaces used for indentation: {line!r}"
        if body.startswith("///"):
            doc.append(body)
            continue
        if body.startswith("annotation "):
            assert body == "annotation __PBI_TimeIntelligenceEnabled = 0" and depth == 0
            continue
        if body.startswith("ref "):
            m = re.fullmatch(rf"ref (table|role) ({NAME})", body)
            assert m and depth == 0, body
            top.append(Obj("ref " + m[1], unquote(m[2])))
            continue
        m = re.fullmatch(rf"(\w+)(?: ({NAME}|(?<=cultureInfo )[a-z]{{2}}-[A-Z]{{2}}|(?<=relationship )[0-9a-f-]{{36}}))?"
                         r"(?: = (.+))?(?: =)?", body)
        if m and m[1] in OBJECTS and (m[2] or m[1] in ("database",)):
            obj = Obj(m[1], unquote(m[2]) if m[2] else "", m[3])
            obj.doc, doc = doc, []
            assert depth <= len(stack), f"indented too far: {body}"
            del stack[depth:]
            if stack:
                assert obj.kind in OBJECTS[stack[-1].kind][0], \
                    f"{obj.kind} cannot sit in {stack[-1].kind}"
                stack[-1].children.append(obj)
            else:
                assert obj.kind not in ("column", "measure", "level", "tablePermission")
                top.append(obj)
            stack.append(obj)
            if obj.kind in ("measure", "tablePermission", "expression"):
                assert obj.expression, f"{obj.kind} without an expression: {body}"
                _balanced(obj.expression)
            continue
        assert not doc, f"description above a property: {body}"
        assert 1 <= depth <= len(stack), f"property out of place: {body}"
        del stack[depth:]
        owner = stack[-1]
        if body == "source =":
            assert owner.kind == "partition"
            block = []
            while i < len(lines) and lines[i].startswith("\t" * (depth + 1)):
                block.append(lines[i][depth + 1:])
                i += 1
            assert block and block[0].strip() == "let" and block[-2].strip() == "in"
            _balanced("\n".join(block))
            owner.props["source"] = "\n".join(block)
            continue
        m = re.fullmatch(r"(\w+)(?:: (.+))?", body)
        assert m, f"cannot read: {body!r}"
        key, value = m[1], m[2]
        assert key in OBJECTS[owner.kind][1], f"{owner.kind} has no property {key}"
        assert key not in owner.props, f"{key} twice"
        if value is None:
            assert key in BARE, f"{key} needs a value"
        if key in VALUES:
            assert value in VALUES[key], f"{key}: {value}"
        owner.props[key] = value
    assert not doc
    return top


TOKEN = re.compile(r"""\"(?:[^\"]|\"\")*\"|'(?:[^']|'')*'|\[(?:[^\]]|\]\])*\]""")


def _balanced(code):
    """Brackets and quotes close, in DAX and M."""
    rest = TOKEN.sub("x", code)             # strings, 'tables' and [columns], left to right
    assert '"' not in rest and "'" not in rest, code
    stack = []
    for ch in rest:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            assert stack and stack.pop() == {")": "(", "]": "[", "}": "{"}[ch], code
    assert not stack, code


# ---------------------------------------------------------------- the whole project
COLUMN_REF = re.compile(r"'((?:[^']|'')+)'\[((?:[^\]]|\]\])+)\]")


def check_project(out):
    """Everything that must hold for any project. Returns what was read."""
    pbip = [k for k in out if k.endswith(".pbip")]
    assert len(pbip) == 1
    name = pbip[0].split("/")[1][:-5]
    sm, rp = f"powerbi/{name}.SemanticModel", f"powerbi/{name}.Report"
    for k, v in out.items():
        if k.endswith((".json", ".pbip", ".pbir", ".pbism", ".platform")):
            assert json.loads(v)
    assert json.loads(out[pbip[0]])["artifacts"][0]["report"]["path"] == f"{name}.Report"
    assert json.loads(out[f"{rp}/definition.pbir"])["datasetReference"]["byPath"]["path"] == \
        f"../{name}.SemanticModel"
    for part in ("definition/version.json", "definition/report.json",
                 "definition/pages/pages.json", "definition/pages/page1/page.json"):
        assert f"{rp}/{part}" in out

    tmdl = {k[len(sm) + 1:]: parse(v) for k, v in out.items() if k.endswith(".tmdl")}
    for need in ("definition/database.tmdl", "definition/model.tmdl",
                 "definition/expressions.tmdl"):
        assert need in tmdl
    tables, roles = {}, {}
    for path, objects in tmdl.items():
        if "/tables/" in path:
            assert len(objects) == 1
            assert objects[0].name.casefold() not in {t.casefold() for t in tables}
            tables[objects[0].name] = objects[0]
        if "/roles/" in path:
            roles[objects[0].name] = objects[0]
    refs = tmdl["definition/model.tmdl"]
    assert sorted(o.name for o in refs if o.kind == "ref table") == sorted(tables)
    assert sorted(o.name for o in refs if o.kind == "ref role") == sorted(roles)
    assert sorted(o.name for o in tmdl["definition/expressions.tmdl"]) == ["Database", "Server"]
    assert '"SERVER_NAME"' in out[f"{sm}/definition/expressions.tmdl"]

    tags, measures, columns = [], {}, {}
    for tname, t in tables.items():
        cols = {c.name: c for c in t.all("column")}
        columns[tname] = cols
        assert len({c.casefold() for c in cols}) == len(t.all("column"))
        here = [m.name for m in t.all("measure")]
        assert not {m.casefold() for m in here} & {c.casefold() for c in cols}, tname
        for m in t.all("measure"):
            assert m.name.casefold() not in measures, f"measure {m.name} twice"
            measures[m.name.casefold()] = (tname, m)
            assert m.props["formatString"] and m.props["displayFolder"]
        part = t.all("partition")
        assert len(part) == 1 and part[0].expression == "m" and part[0].props["mode"] == "import"
        assert "Sql.Database(Server, Database)" in part[0].props["source"]
        selected = re.search(r"Table\.SelectColumns\(\w+, \{(.*)\}\)", part[0].props["source"])
        assert re.findall(r'"([^"]+)"', selected[1]) == \
            [c.props["sourceColumn"] for c in cols.values()]
        for c in cols.values():
            assert c.props["summarizeBy"] and c.props["dataType"]
            if "sortByColumn" in c.props:
                assert unquote(c.props["sortByColumn"]) in cols
        for h in t.all("hierarchy"):
            for level in h.all("level"):
                assert unquote(level.props["column"]) in cols
        tags += [o.props["lineageTag"] for o in
                 [t, *t.all("column"), *t.all("measure"), *t.all("hierarchy"),
                  *[x for h in t.all("hierarchy") for x in h.all("level")]]]
    assert len(tags) == len(set(tags))
    assert not {m for m in measures} & {t.casefold() for t in tables}

    def dax_ok(code):
        for t, c in COLUMN_REF.findall(code):
            assert c.replace("]]", "]") in columns[t.replace("''", "'")], f"{t}[{c}] in {code}"
        for token in TOKEN.findall(COLUMN_REF.sub("x", code)):
            if token.startswith("'"):
                assert token[1:-1].replace("''", "'") in tables, f"table {token} in {code}"
            elif token.startswith("["):
                assert token[1:-1].replace("]]", "]").casefold() in measures, f"{token} in {code}"

    for _, m in measures.values():
        dax_ok(m.expression)
    for r in roles.values():
        assert r.props["modelPermission"] == "read"
        for p in r.all("tablePermission"):
            assert p.name in tables
            dax_ok(p.expression)

    rels = []
    path = "definition/relationships.tmdl"
    for r in tmdl.get(path, []):
        ends = []
        for side in ("fromColumn", "toColumn"):
            m = re.fullmatch(rf"({NAME})\.({NAME})", r.props[side])
            t, c = unquote(m[1]), unquote(m[2])
            ends.append((t, c, columns[t][c]))
        (ft, fc, a), (tt, tc, b) = ends
        assert a.props["dataType"] == b.props["dataType"] == "int64", (ft, fc, tt, tc)
        assert b.props["sourceColumn"].lower() in ("date_key", "audit_key") or \
            tables[tt].all("partition")[0].props["source"].count('Item="dim_') == 1
        rels.append((ft, fc, tt, tc, r.props.get("isActive") != "false",
                     "crossFilteringBehavior" in r.props))
    assert len({r[:4] for r in rels}) == len(rels)
    assert not two_paths(rels), two_paths(rels)
    return tables, rels, measures, roles


def two_paths(rels):
    """Independent of the generator: count simple active filter paths between every pair."""
    edges = {}
    for ft, _, tt, _, active, both in rels:
        if active:
            edges.setdefault(tt, []).append(ft)
            if both:
                edges.setdefault(ft, []).append(tt)
    bad = []
    for start in edges:
        count = {}

        def walk(node, seen):
            for n in edges.get(node, []):
                if n not in seen:
                    count[n] = count.get(n, 0) + 1
                    walk(n, seen | {n})
        walk(start, {start})
        bad += [(start, n) for n, c in count.items() if c > 1]
    return bad


def project(name, standard="readable", target="fabric", grain="line", **kw):
    tables = I.load(name)["tables"] if isinstance(name, str) else name
    p = I.project(tables, target=target, **kw)
    t = p.schema_.tables
    p.naming = Naming(**standardize_schema_names(
        {x.full_name: [(c.name, c.data_type) for c in x.columns] for x in t}, None, standard,
        {x.full_name: column_prefix(x) for x in t}))
    p.grain_choices = {h.line: grain for h in p.suggestions.header_lines}
    p.output.power_bi = True
    return p


def generate(p):
    d = build_design(p)
    return d, build_model(d, p), files(d, p)


# ---------------------------------------------------------------- every industry and standard
@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("standard", list(STANDARDS))
def test_every_industry_gives_a_sound_model(name, standard):
    for target in TARGETS:
        for grain in GRAINS if I.project(I.load(name)["tables"]).suggestions.header_lines \
                else ["line"]:
            d, m, out = generate(project(name, standard, target, grain))
            tables, rels, measures, _ = check_project(out)
            assert measures
            # every fact link is a relationship, and every gold table is a table
            items = {t.item for t in m.tables}
            assert {g.name for g in d.gold} <= items
            links = sum(len(g.links) for g in d.gold if not g.is_dim)
            key_rels = [r for r in rels if r[3] != "Date key"]
            assert len(key_rels) >= links
            # one active date per table that has dates
            if d.date_dim:
                for t in {r[0] for r in rels if r[2] == "Date"}:
                    assert sum(r[4] for r in rels if r[0] == t and r[2] == "Date") <= 1
                date = tables["Date"]
                assert date.props["dataCategory"] == "Time"
                assert [c.name for c in date.all("column") if "isKey" in c.props] == ["Date"]
                assert "[full_date] <> null" in date.all("partition")[0].props["source"]
            # keys and dates of history rows are hidden
            for t in tables.values():
                for c in t.all("column"):
                    src = c.props["sourceColumn"].lower()
                    if src in ("is_current", "effective_from", "effective_to", "is_deleted",
                               "audit_key") or src.endswith(("_sk", "_key")):
                        assert "isHidden" in c.props, (t.name, c.name)
                        assert c.props["summarizeBy"] == "none"


@pytest.mark.parametrize("name", I.NAMES)
@pytest.mark.parametrize("standard", ["house", "upper"])
def test_source_columns_exist_in_the_loaded_warehouse(name, standard):
    tables = I.load(name)["tables"]
    batch = I.samples(tables, I.as_rows(I.random_rows(tables, random.Random(name))))
    p = type1(project(name, standard, "duckdb"))
    d, con = warehouse(p, batch)
    m = build_model(d, p.model_copy(update={"target": "fabric"}))
    for t in m.tables:
        have = {r[0] for r in con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'gold' "
            f"AND table_name = '{t.item}'").fetchall()}
        assert {c.source for c in t.columns} <= have, t.item


def test_the_same_project_keeps_its_ids():
    a = generate(project("retail"))[2]
    b = generate(project("retail"))[2]
    assert a == b
    # a new friendly name does not change the id of the column behind it
    p = project("retail")
    p.naming.abbreviations = {"city": "town"}
    c = generate(p)[2]

    def tags(out, source):
        text = next(v for k, v in out.items() if k.endswith("tables/Store.tmdl"))
        return re.search(rf"lineageTag: (\S+)\n\t\tsummarizeBy: \S+\n\t\tsourceColumn: {source}\n",
                         text)[1]
    assert tags(a, "city") == tags(c, "city")


@pytest.mark.parametrize("given,want", [
    ("customer_nm", "Customer name"), ("CUSTOMER_NM", "Customer name"),
    ("order_dt", "Order date"), ("status_cd", "Status code"), ("ORDER_SK", "Order key"),
    ("invoice_num", "Invoice number"), ("updated_ts", "Updated timestamp"),
    ("is_no_show", "Is no show"), ("member_no", "Member number"), ("store_id", "Store ID"),
])
def test_friendly_names(given, want):
    assert friendly(given) == want


def test_table_names():
    assert [table_name(x) for x in ("dim_customer", "DIM_CUSTOMERS", "fact_load", "fact_loads",
                                    "bridge_policy_coverage", "fact_inventory_daily")] == \
        ["Customer", "Customer", "Loads", "Loads", "Policy coverage bridge", "Inventory daily"]


def test_awkward_names():
    tables = {
        "date": ["date_id|int|k", "table|varchar(10)", "measure|varchar(10)",
                 "customer_name|varchar(20)", "customer_nm|varchar(20)"],
        "orders": ["order_id|int|k", "date_id|int||date.date_id", "order_date|date",
                   "order_dt|date|n", "value|decimal(9,2)", "total_orders|int"],
    }
    p = project(tables)
    p.kind_overrides = {"s.dbo.date": "dimension", "s.dbo.orders": "fact"}
    p.output.project_name = "Bob's \"big\" project / 2026"
    p.naming.abbreviations = {"table": "o'brien [x] = y.z:", "value": "net/gross \"amt\""}
    d, m, out = generate(p)
    check_project(out)
    names = [c.name for t in m.tables for c in t.columns]
    assert "Table" not in names and any(n.startswith("O brien") for n in names)
    assert sorted(t.name for t in m.tables if t.name.startswith("Date")) == ["Date", "Date 2"]
    assert not any(ch in k.split("/")[-1] for k in out for ch in '\\:*?"<>|')
    fact = next(t for t in m.tables if t.kind == "fact")
    gold = fact.item
    p.metrics = [
        Metric(id="a", name=fact.columns[1].name, table=gold, column="total_orders"),
        Metric(id="b", name="It's [odd] = \"yes\"", table=gold, kind="count"),
        Metric(id="c", name="It's [odd] = \"yes\"", kind="ratio", top="a", bottom="b",
               format="percent", description="Line one\nLine two"),
        Metric(id="d", name="Date", kind="difference", top="c", bottom="b"),
    ]
    d, m, out = generate(p)
    _, _, measures, _ = check_project(out)
    assert {"it's [odd] = \"yes\"", "it's [odd] = \"yes\" 2", "date 3"} <= set(measures)
    assert measures["it's [odd] = \"yes\""][1].expression.startswith("COUNTROWS") or \
        measures["it's [odd] = \"yes\" 2"][1].expression.startswith("DIVIDE")


def test_duplicate_friendly_names_get_a_number():
    p = project({"customer": ["customer_id|int|k", "a|varchar(10)", "b|varchar(10)"]})
    p.kind_overrides = {"s.dbo.customer": "dimension"}
    for t in p.naming.tables.values():
        t.columns.update({"a": "status_cd", "b": "status_code"})
    _, m, out = generate(p)
    check_project(out)
    names = [c.name for c in m.table("Customer").columns]
    assert "Status code" in names and "Status code 2" in names


# ---------------------------------------------------------------- measures
RETAIL_FACT = "fact_pos_transaction_item"


def metrics_project():
    p = project("retail")
    p.metrics = [
        Metric(id="rev", name="Revenue", table=RETAIL_FACT, column="net_amount",
               format="currency"),
        Metric(id="units", name="Units", table=RETAIL_FACT, column="quantity", format="whole",
               filters=[MetricFilter(column="quantity", op=">", value="0"),
                        MetricFilter(column="dim_store.city", op="in",
                                     values=["Oslo", 'Say "hi"'])]),
        Metric(id="lines", name="Lines", table=RETAIL_FACT, kind="count",
               filters=[MetricFilter(column="dim_date.is_weekend", value="true")]),
        Metric(id="per", name="Revenue per unit", kind="ratio", top="rev", bottom="units"),
        Metric(id="gap", name="Gap", kind="difference", top="rev", bottom="per"),
        Metric(id="bad", name="Broken", table=RETAIL_FACT, column="nothing"),
        Metric(id="far", name="Too far", table=RETAIL_FACT, kind="count",
               filters=[MetricFilter(column="dim_nothing.city", value="x")]),
        Metric(id="off", name="Off", table=RETAIL_FACT, kind="count", enabled=False),
        Metric(id="stock", name="Stock", table="fact_inventory_daily",
               column="on_hand_quantity", format="whole"),
    ]
    return p


def test_metrics_become_measures():
    d, m, out = generate(metrics_project())
    _, _, measures, _ = check_project(out)
    dax = {name: x.expression for name, (_, x) in measures.items()}
    fact = "'POS transaction items'"
    assert dax["revenue"] == f"SUM({fact}[Net amount])"
    assert dax["units"] == (
        f"CALCULATE(SUM({fact}[Quantity]), KEEPFILTERS(NOT ISBLANK({fact}[Quantity]) && "
        f"{fact}[Quantity] > 0), KEEPFILTERS(NOT ISBLANK('Store'[City]) && 'Store'[City] IN "
        '{"Oslo", "Say ""hi"""}))')
    assert dax["lines"] == (f"CALCULATE(COUNTROWS({fact}), KEEPFILTERS(NOT ISBLANK('Date'"
                            "[Is weekend]) && 'Date'[Is weekend] = TRUE()))")
    assert dax["revenue per unit"] == "DIVIDE([Revenue], [Units])"
    assert dax["gap"] == "[Revenue] - [Revenue per unit]"
    assert dax["stock"].startswith("CALCULATE(SUM(") and "LASTNONBLANK('Date'[Date]" in dax["stock"]
    assert "broken" not in dax and "too far" not in dax and "off" not in dax
    assert measures["revenue"][1].props["formatString"].startswith(r"\$#,0.00")
    assert any("Broken" in n for n in m.notes) and any("Too far" in n for n in m.notes)
    assert "Broken" in out["powerbi/README.md"]
    # only your own metrics, no automatic sums
    assert "total quantity" not in dax


def test_default_measures_never_add_up_balances_or_prices():
    _, m, out = generate(project("retail"))
    _, _, measures, _ = check_project(out)
    on_hand = [x for _, x in measures.values() if "[On hand quantity]" in x.expression]
    assert on_hand and all("LASTNONBLANK" in x.expression for x in on_hand)
    assert not any("price" in x.expression.lower() for _, x in measures.values())
    fact = m.table("POS transaction items")
    assert all(c.hidden and c.summarize == "sum" for c in fact.columns
               if c.name in ("Quantity", "Net amount"))


def test_other_dates_are_inactive_with_their_own_measures():
    _, m, out = generate(project("healthcare"))
    _, rels, measures, _ = check_project(out)
    claims = [r for r in rels if r[0] == "Claims" and r[2] == "Date"]
    assert [r[4] for r in claims] == [True, False]
    assert any("USERELATIONSHIP('Claims'[Paid date key], 'Date'[Date key])" in x.expression
               for _, x in measures.values())


def test_a_dimension_used_twice_is_there_twice():
    tables = {"location": ["location_id|int|k", "city|varchar(20)"],
              "load": ["load_id|int|k", "origin_location_id|int||location.location_id",
                       "destination_location_id|int||location.location_id", "ship_date|date",
                       "miles|int"]}
    p = project(tables)
    p.kind_overrides = {"s.dbo.location": "dimension", "s.dbo.load": "fact"}
    _, m, out = generate(p)
    _, rels, _, _ = check_project(out)
    to = sorted(r[2] for r in rels if r[0] == "Loads" and r[2] != "Date")
    assert len(to) == 2 and "Location" in to and all(r[4] for r in rels)


def test_bridges_filter_facts_without_two_paths():
    both = []
    for name in ("healthcare", "insurance"):
        _, m, out = generate(project(name))
        _, rels, _, _ = check_project(out)
        both += [r for r in rels if r[5]]
        assert all("bridge" in r[0] for r in rels if r[5])
    assert both


def test_type5_profile_and_audit():
    p = project("retail")
    p.scd["s.dbo.stores"] = ScdChoice(type=5, mini=["city"])
    p.keys.audit_dim = True
    d, m, out = generate(p)
    check_project(out)
    assert m.table("Load audit")
    assert any(t.name.startswith("Current ") for t in m.tables)


# ---------------------------------------------------------------- privacy and access
def roles(p, *rows):
    p.security.limit_rows = True
    p.security.roles = [AccessRole(id="r1", name="Sales team", members=["a@b.co"],
                                   rows=list(rows)),
                        AccessRole(id="r2", name="Sales/team")]
    return p


def test_roles_with_fixed_values():
    p = roles(project("retail"), RowAccess(dimension="dim_store", column="city",
                                           values=["Oslo", "O'Hare"]))
    _, _, out = generate(p)
    _, _, _, got = check_project(out)
    rule = got["Sales team"].all("tablePermission")[0]
    assert (rule.name, rule.expression) == ("Store", "'Store'[City] IN {\"Oslo\", \"O'Hare\"}")
    assert got["Sales/team"].all("tablePermission") == []
    assert not any("user_access" in v for k, v in out.items() if k.endswith(".tmdl"))
    assert "a@b.co" in out["powerbi/README.md"]


def test_roles_by_user_read_the_mapping_table_and_hide_it():
    p = roles(project("retail"), RowAccess(dimension="dim_store", column="store_id",
                                           by_user=True))
    _, m, out = generate(p)
    tables, _, _, got = check_project(out)
    access = tables["User access"]
    assert "isHidden" in access.props
    assert [c.props["sourceColumn"] for c in access.all("column")] == \
        ["user_name", "role_id", "dimension", "value"]
    assert '[Schema="ops",Item="user_access"]' in access.all("partition")[0].props["source"]
    rules = {x.name: x.expression for x in got["Sales team"].all("tablePermission")}
    assert "USERPRINCIPALNAME()" in rules["Store"] and '"dim_store"' in rules["Store"]
    assert "VALUE('User access'[Value])" in rules["Store"]
    assert rules["User access"] == "'User access'[User name] = USERPRINCIPALNAME()"
    assert got["Sales/team"].all("tablePermission")[0].expression == "FALSE()"


def test_a_role_on_something_missing_sees_nothing():
    p = roles(project("retail"), RowAccess(dimension="dim_nothing", column="x", values=["1"]))
    _, m, out = generate(p)
    _, _, _, got = check_project(out)
    rules = got["Sales team"].all("tablePermission")
    assert len(rules) == len(m.tables) and {x.expression for x in rules} == {"FALSE()"}


def test_removed_and_encrypted_columns_are_not_in_the_model():
    p = project("retail")
    p.security.columns = [ColumnPrivacy(table="s.dbo.loyalty_members", column="email",
                                        action="keep", encrypt=True)]
    _, m, out = generate(p)
    check_project(out)
    text = "".join(v for k, v in out.items() if k.endswith(".tmdl"))
    assert "sourceColumn: email\n" not in text and '"email"' not in text
    assert "dim_loyalty_member.email" in out["powerbi/README.md"]
    p.security.columns[0].encrypt = False
    assert "sourceColumn: email\n" in "".join(generate(p)[2].values())


# ---------------------------------------------------------------- in the zip
def test_the_zip_has_it_only_when_asked_and_never_for_duckdb():
    p = project("retail", target="tsql")
    got = bundle_files(p)
    assert "powerbi/dw_wizard.pbip" in got and "powerbi/README.md" in got
    assert "powerbi/README.md" in got["README.md"]
    check_project({k: v for k, v in got.items() if k.startswith("powerbi/")})
    p.output.power_bi = False
    assert not any(k.startswith("powerbi/") for k in bundle_files(p))
    p = project("retail", target="duckdb")
    assert not any(k.startswith("powerbi/") for k in bundle_files(p))


@pytest.mark.parametrize("output", ["dbt", "pipeline"])
def test_other_outputs(output):
    p = project("retail", target="fabric")
    p.output.output = output
    got = bundle_files(p)
    check_project({k: v for k, v in got.items() if k.startswith("powerbi/")})
    assert not any("\u2014" in v for k, v in got.items() if k.startswith("powerbi/"))


def test_a_role_behind_a_bridge_reaches_the_facts():
    p = roles(project("insurance"), RowAccess(dimension="dim_coverage", column="coverage_code",
                                              values=["A"]))
    _, m, out = generate(p)
    check_project(out)
    assert "securityFilteringBehavior: bothDirections" in \
        out["powerbi/dw_wizard.SemanticModel/definition/relationships.tmdl"]
    assert "Not limited for this role" not in out["powerbi/README.md"]


def test_a_role_filters_every_copy_of_a_dimension():
    tables = {"location": ["location_id|int|k", "city|varchar(20)"],
              "load": ["load_id|int|k", "origin_location_id|int||location.location_id",
                       "destination_location_id|int||location.location_id", "miles|int"]}
    p = project(tables)
    p.kind_overrides = {"s.dbo.location": "dimension", "s.dbo.load": "fact"}
    roles(p, RowAccess(dimension="dim_location", column="city", values=["Oslo"]))
    _, _, out = generate(p)
    _, _, _, got = check_project(out)
    assert len(got["Sales team"].all("tablePermission")) == 2


def test_a_role_value_of_the_wrong_type_is_left_out():
    p = roles(project("retail"), RowAccess(dimension="dim_store", column="store_id",
                                           values=["7", "not a number"]))
    _, m, out = generate(p)
    _, _, _, got = check_project(out)
    assert got["Sales team"].all("tablePermission")[0].expression == "'Store'[Store ID] IN {7}"
    assert any("not a number" in n for n in m.notes)


def test_a_metric_can_name_one_link_of_several():
    """The metrics step writes origin_key.city or delivery_date_key.month for one link."""
    from dwwizard import metrics
    seen = {"looked up": 0, "own table": 0}
    for name in I.NAMES:
        p = I.project(I.load(name)["tables"], target="tsql")
        d = build_design(p)
        for t in metrics.describe(p, d)["tables"]:
            for i, o in enumerate(x for x in t["dimensions"] if x["type"] == "text"):
                p.metrics.append(Metric(id=f"m{t['name']}{i}", name=f"M {t['name']} {i}",
                                        kind="count", table=t["name"], filters=[
                                            MetricFilter(column=o["path"], op="=", value="a")]))
        p.output.power_bi = True
        files = bundle_files(p)
        assert "is not in the model" not in files["powerbi/README.md"], name
        text = "\n".join(v for k, v in files.items() if k.endswith(".tmdl"))
        for line in text.splitlines():
            if "LOOKUPVALUE(" in line:
                assert "KEEPFILTERS(FILTER(ALL(" in line
                seen["looked up"] += 1
            elif "KEEPFILTERS(" in line:
                seen["own table"] += 1
    assert all(seen.values())
