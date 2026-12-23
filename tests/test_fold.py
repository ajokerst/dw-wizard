"""Lookups folded into the dimension that uses them, and audit dates kept off date roles."""
import duckdb

from dwwizard.design import build_design
from dwwizard.ingest.csv_schema import parse_csv_text
from dwwizard.models import TableKind
from dwwizard.naming import standardize_schema_names
from dwwizard.output import bundle_files
from dwwizard.project import Naming, Project
from dwwizard.sample import SampleTable, load_bronze, run_test
from dwwizard.sqlgen import finalize, gold_ddl, gold_loads, qt, schema_ddl, silver_views
from dwwizard.suggest import suggest

CSV = (
    "source,schema_name,table_name,column_name,data_type,is_nullable,is_primary_key,"
    "references_table,references_column\n"
    "shop,dbo,departments,department_id,int,N,Y,,\n"
    "shop,dbo,departments,department_name,varchar(50),N,N,,\n"
    "shop,dbo,categories,category_id,int,N,Y,,\n"
    "shop,dbo,categories,category_name,varchar(50),N,N,,\n"
    "shop,dbo,categories,department_id,int,N,N,departments,department_id\n"
    "shop,dbo,colors,color_id,int,N,Y,,\n"
    "shop,dbo,colors,color_name,varchar(30),N,N,,\n"
    "shop,dbo,package_types,package_type_id,int,N,Y,,\n"
    "shop,dbo,package_types,package_type_name,varchar(30),N,N,,\n"
    "shop,dbo,products,product_id,int,N,Y,,\n"
    "shop,dbo,products,product_name,varchar(80),N,N,,\n"
    "shop,dbo,products,category_id,int,N,N,categories,category_id\n"
    "shop,dbo,products,color_id,int,Y,N,colors,color_id\n"
    "shop,dbo,products,unit_package_id,int,N,N,package_types,package_type_id\n"
    "shop,dbo,products,brand,varchar(40),Y,N,,\n"
    "shop,dbo,products,size_label,varchar(20),Y,N,,\n"
    "shop,dbo,products,last_edited_when,datetime,Y,N,,\n"
    "shop,dbo,sales,sale_id,int,N,Y,,\n"
    "shop,dbo,sales,product_id,int,N,N,products,product_id\n"
    "shop,dbo,sales,package_type_id,int,N,N,package_types,package_type_id\n"
    "shop,dbo,sales,sale_date,date,N,N,,\n"
    "shop,dbo,sales,quantity,int,N,N,,\n"
    "shop,dbo,sales,sale_amount,\"decimal(10,2)\",N,N,,\n"
    "shop,dbo,sales,last_edited_when,datetime,Y,N,,\n"
)

SAMPLES = {
    "shop.dbo.departments": SampleTable(columns=["department_id", "department_name"],
                                        rows=[[1, "Outdoor"], [2, "Kitchen"]]),
    "shop.dbo.categories": SampleTable(columns=["category_id", "category_name", "department_id"],
                                       rows=[[10, "Tents", 1], [20, "Pans", 2]]),
    "shop.dbo.colors": SampleTable(columns=["color_id", "color_name"], rows=[[1, "Red"]]),
    "shop.dbo.package_types": SampleTable(columns=["package_type_id", "package_type_name"],
                                          rows=[[7, "Box"], [8, "Bag"]]),
    "shop.dbo.products": SampleTable(
        columns=["product_id", "product_name", "category_id", "color_id", "unit_package_id",
                 "brand", "size_label", "last_edited_when"],
        rows=[[100, "Dome tent", 10, 1, 7, "Trek", "4P", "2026-01-01 00:00:00"],
              [200, "Skillet", 20, None, 8, "Lodge", "10in", "2026-01-01 00:00:00"]]),
    "shop.dbo.sales": SampleTable(
        columns=["sale_id", "product_id", "package_type_id", "sale_date", "quantity",
                 "sale_amount", "last_edited_when"],
        rows=[[1, 100, 7, "2026-02-01", 2, "198.00", "2026-02-02 00:00:00"],
              [2, 200, 8, "2026-02-03", 1, "35.00", "2026-02-04 00:00:00"]]),
}


def project(**kw):
    schema = parse_csv_text(CSV)
    naming = standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                       for t in schema.tables})
    kw.setdefault("target", "duckdb")
    return Project(schema=schema, suggestions=suggest(parse_csv_text(CSV)),
                   naming=Naming(**naming), **kw)


def load(p):
    d = build_design(p)
    con = duckdb.connect()
    for s in schema_ddl("duckdb"):
        con.execute(s)
    load_bronze(con, d, SAMPLES, [], [])
    views, problems = silver_views(d, p)
    assert not problems
    for v in views:
        con.execute(f"CREATE VIEW {qt('silver', v.label[7:])} AS {finalize(v.sql, 'duckdb')}")
    for _, ddl in gold_ddl(d):
        con.execute(ddl)
    for _, stmts in gold_loads(d):
        for st in stmts:
            con.execute(finalize(st.sql, "duckdb"))
    return d, con


def dims(d):
    return sorted(g.name for g in d.gold if g.is_dim)


def test_lookups_fold_into_the_dimension_that_uses_them():
    d, con = load(project())
    # colors, categories and departments are used only by products: no separate dims.
    # package_types is also used by the sales fact, so it stays a dimension as well.
    assert dims(d) == ["dim_package_type", "dim_product"]
    cols = [c.name for c in d.gold_by_name("dim_product").columns]
    for c in ("color_name", "category_name", "department_name", "unit_package_name"):
        assert c in cols, cols
    rows = con.execute("SELECT product_id, category_name, department_name, color_name, "
                       "unit_package_name FROM gold.dim_product WHERE product_id > 0 "
                       "ORDER BY 1").fetchall()
    assert rows == [(100, "Tents", "Outdoor", "Red", "Box"),
                    (200, "Pans", "Kitchen", "Unknown", "Bag")]  # no color: readable
    assert any("Folded into their dimension" in n for n in d.notes)
    # silver views are ordered so a folded lookup's view exists before its user
    order = [s.name for s in d.silver]
    assert order.index("department") < order.index("category") < order.index("product")


def test_fold_can_be_turned_off_and_your_type_choice_wins():
    d = build_design(project(keys={"fold_lookups": False}))
    assert "dim_color" in dims(d) and "dim_category" in dims(d)
    p = project()
    p.kind_overrides = {"shop.dbo.colors": TableKind.DIMENSION}
    d = build_design(p)
    assert "dim_color" in dims(d)                                   # you set it: kept
    assert "color_name" in [c.name for c in d.gold_by_name("dim_product").columns]


def test_audit_dates_are_not_date_roles():
    d, con = load(project())
    fact = d.gold_by_name("fact_sale")
    names = {c.name: c.role for c in fact.columns}
    assert names["sale_date_key"] == "date_key"
    assert names["last_edited_when"] == "attribute" and "last_edited_when_key" not in names
    assert [k for _, k in fact.date_keys] == ["sale_date_key"]


def test_folded_design_runs_in_the_sample_test_and_builds_bundles():
    p = project()
    rep = run_test(p, build_design(p), SAMPLES)
    assert rep.ok, [s.error for s in rep.steps if not s.ok]
    for target in ("tsql", "fabric", "spark", "duckdb"):
        q = project(target=target)
        for style in ("sql", "dbt"):
            q.output.output = style
            files = bundle_files(q)
            text = "\n".join(v for k, v in files.items() if k.endswith(".sql"))
            assert "color_name" in text
