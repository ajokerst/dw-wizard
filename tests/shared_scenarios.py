"""Two systems that both keep customers, under their own numbers: a CRM and an ERP."""
from dwwizard import conform
from dwwizard.models import Column, ForeignKey, Schema, Table, TableKind
from dwwizard.project import KeySettings, Project, ScdChoice, SharedMember, SharedTable
from dwwizard.sample import SampleTable
from dwwizard.suggest import suggest

CRM, ERP = "crm.dbo.customers", "erp.dbo.clients"
CRM_ORDERS, ERP_INVOICES = "crm.dbo.orders", "erp.dbo.invoices"


def _table(source, name, cols, fks=None):
    fks = fks or {}
    return Table(source=source, schema_name="dbo", name=name, columns=[
        Column(name=n, data_type=t, nullable=i > 0, is_primary_key=i == 0, ordinal=i + 1,
               foreign_key=ForeignKey(ref_table=fks[n][0], ref_column=fks[n][1])
               if n in fks else None) for i, (n, t) in enumerate(cols)])


def schema():
    return Schema(tables=[
        _table("crm", "Customers", [("CustomerID", "int"), ("CustomerName", "nvarchar(100)"),
                                    ("VatNumber", "varchar(20)"), ("City", "varchar(40)"),
                                    ("IsActive", "bit"), ("LastModified", "datetime2")]),
        _table("crm", "Orders", [("OrderID", "int"), ("CustomerID", "int"), ("OrderDate", "date"),
                                 ("Amount", "decimal(12,2)")],
               {"CustomerID": ("Customers", "CustomerID")}),
        _table("erp", "Clients", [("ClientNo", "varchar(10)"), ("ClientName", "nvarchar(200)"),
                                  ("VatNo", "varchar(30)"), ("City", "varchar(60)"),
                                  ("CreditLimit", "decimal(12,2)")]),
        _table("erp", "Invoices", [("InvoiceID", "int"), ("ClientNo", "varchar(10)"),
                                   ("InvoiceDate", "date"), ("InvoiceAmount", "decimal(12,2)")],
               {"ClientNo": ("Clients", "ClientNo")}),
    ])


def group(**more):
    return SharedTable(**{"id": "shared_customer", "name": "customer", "members": [
        SharedMember(table=CRM, match=["VatNumber"]),
        SharedMember(table=ERP, match=["VatNo"], columns={"ClientName": "CustomerName"})],
        "ignore_punctuation": True, **more})


def project(target="duckdb", scd=2, joined=True, **more):
    s = schema()
    p = Project(name="shared", schema=s, suggestions=suggest(s), target=target, **more)
    p.kind_overrides = {CRM: TableKind.DIMENSION, ERP: TableKind.DIMENSION,
                        CRM_ORDERS: TableKind.FACT, ERP_INVOICES: TableKind.FACT}
    p.scd = {CRM: ScdChoice(type=scd, tracked=["City"] if scd > 1 else [])}
    if target == "spark":
        p.keys = KeySettings(strategy="hash")
    p.shared = [group()] if joined else []
    return p


def rows(columns, data):
    return SampleTable(columns=columns, rows=[list(r) for r in data], origin="csv")


def samples(crm_city="Columbus", changed="2026-01-01"):
    return {
        CRM: rows(["CustomerID", "CustomerName", "VatNumber", "City", "IsActive", "LastModified"], [
            (1, "Contoso Foods", "US-100", crm_city, 1, changed),
            (2, "Litware", "US-200", "", 1, "2026-01-01"),
            (3, "No number", None, "Dayton", 0, "2026-01-01")]),
        CRM_ORDERS: rows(["OrderID", "CustomerID", "OrderDate", "Amount"], [
            (10, 1, "2026-02-01", 5), (11, 3, "2026-02-02", 7), (12, 99, "2026-02-03", 9)]),
        ERP: rows(["ClientNo", "ClientName", "VatNo", "City", "CreditLimit"], [
            ("C-1", "CONTOSO FOODS INC", "us 100", "Columbus OH", 1000),
            ("C-2", "Litware Ltd", "US200", "Cleveland", 2000),
            ("C-3", "Only in ERP", "US300", "Akron", 3000),
            ("C-4", "Blank", "", "Toledo", 4000)]),
        ERP_INVOICES: rows(["InvoiceID", "ClientNo", "InvoiceDate", "InvoiceAmount"], [
            (20, "C-1", "2026-02-05", 50), (21, "C-3", "2026-02-06", 70), (22, "C-9", "2026-02-07", 90)]),
    }


def ideas(p, s=None):
    return conform.suggest(p, s or {})


DIM = ("SELECT customer_match_id, customer_name, city, {current} AS is_current FROM "
       "gold.dim_customer ORDER BY customer_match_id, is_current")
INVOICES = ("SELECT i.invoice_id, c.customer_match_id FROM gold.fact_invoices i JOIN "
            "gold.dim_customer c ON c.customer_key = i.customer_key ORDER BY i.invoice_id")
FIRST = [("-1", "Unknown", "Unknown", 1), ("US100", "Contoso Foods", "Columbus", 1),
         ("US200", "Litware", "Cleveland", 1), ("US300", "Only in ERP", "Akron", 1),
         ("crm:3", "No number", "Dayton", 1), ("erp:C-4", "Blank", "Toledo", 1)]


def moved():
    """The next day: Contoso moved, and the customer of an old invoice turned up."""
    later = samples("Cincinnati", "2026-03-01")
    later[ERP].rows.append(["C-9", "Late one", "US900", "Lima", 1])
    return later


def two_days(fill, load, ask, bit="CAST(is_current AS INT)") -> list[str]:
    """Run the same two days on any engine. fill(samples), load() -> (code, text), ask(sql)."""
    bad = []

    def same(what, got, want):
        got = sorted(tuple(r) for r in got)     # engines sort text differently
        if got != sorted(want):
            bad.append(f"{what}: {got}")
    fill(samples())
    code, said = load()
    if code:
        return [f"first load: {said[-1500:]}"]
    same("customers", ask(DIM.format(current=bit)), FIRST)
    same("invoices", ask(INVOICES), [(20, "US100"), (21, "US300"), (22, "-1")])
    fill(moved())
    code, said = load()
    if code:
        return bad + [f"second load: {said[-1500:]}"]
    same("customers after a day", ask(DIM.format(current=bit)), [
        *[r for r in FIRST if r[0] != "US100"], ("US100", "Contoso Foods", "Columbus", 0),
        ("US100", "Contoso Foods", "Cincinnati", 1), ("US900", "Late one", "Lima", 1)])
    same("the late customer", ask(INVOICES), [(20, "US100"), (21, "US300"), (22, "US900")])
    same("nothing missing", ask(
        "SELECT source_table, not_arrived, not_in_gold FROM ops.row_counts WHERE "
        "not_arrived + not_in_gold > 0"), [])
    return bad


def named(p):
    """With the names step 3 gives: the CRM alone already makes gold.dim_customer."""
    from dwwizard.naming import standardize_schema_names
    from dwwizard.project import Naming
    p.naming = Naming(**standardize_schema_names(
        {t.full_name: [c.name for c in t.columns] for t in p.schema_.tables}, standard="house"))
    p.extracts = {"crm": "full", "erp": "full"}
    return p


def join_later(target, write, tool, fill, ask) -> list[str]:
    """A warehouse that runs with two customer dimensions is told they are the same thing.
    write(project), tool(*words) -> (code, text), fill(project, samples), ask(sql)."""
    apart = named(project(target, joined=False))
    write(apart)
    steps = [("first deploy", "deploy", "--yes"), ("first load", "load")]
    for what, *words in steps:
        if words[0] == "load":
            fill(apart, samples())
        code, said = tool(*words)
        if code:
            return [f"{what}: {said[-1500:]}"]
    was = {r[0]: r[1] for r in ask("SELECT customer_id, customer_sk FROM gold.dim_customer")}
    both = named(project(target))
    write(both)
    code, said = tool("deploy", "--yes")
    if code or "its rows get customer_match_id" not in said:
        return [f"deploy: {said[-1500:]}"]
    code, said = tool("load")
    if code:
        return [f"load: {said[-1500:]}"]
    now = {r[0]: r[1] for r in ask("SELECT customer_match_id, customer_sk FROM gold.dim_customer "
                                   "WHERE is_current = " + ("1" if target == "tsql" else "TRUE"))}
    bad = []
    if (now.get("US100"), now.get("crm:3"), now.get("-1")) != (was[1], was[3], was[-1]):
        bad.append(f"keys changed: {was} -> {now}")
    if len(now) != 6:
        bad.append(f"customers: {now}")
    got = {r[0]: r[1] for r in ask("SELECT invoice_id, customer_sk FROM gold.fact_invoice")}
    if got != {20: now.get("US100"), 21: now.get("US300"), 22: now.get("-1")}:
        bad.append(f"invoices: {got}")
    code, said = tool("check")
    if "Nothing to change" not in said:
        bad.append(f"a second look: {said[-800:]}")
    return bad
