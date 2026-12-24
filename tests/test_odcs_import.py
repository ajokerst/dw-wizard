"""A data contract file as a source: tables, types, keys and links come out of it."""
import pytest
from fastapi.testclient import TestClient
from test_contracts import project

from dwwizard.api import app
from dwwizard.ingest import odcs
from dwwizard.output import bundle_files

CONTRACT = """
apiVersion: v3.0.2
kind: DataContract
id: shop
name: web shop
version: 2.1.0
status: active
schema:
  - name: customers
    physicalName: sales.tbl_customers
    properties:
      - {name: id, logicalType: integer, physicalType: BIGINT, primaryKey: true}
      - {name: email, logicalType: string, logicalTypeOptions: {maxLength: 80}, required: true}
      - {name: address, logicalType: object, properties: [{name: city, logicalType: string}]}
  - name: orders
    relationships: [{from: orders.customer, to: customers.id}]
    properties:
      - {name: order_id, logicalType: integer, primaryKey: true}
      - {name: customer, logicalType: integer}
      - {name: total, logicalType: number}
      - {name: placed_at, logicalType: timestamp}
"""


def test_tables_types_keys_and_links():
    s = odcs.parse(CONTRACT)
    cust, orders = s.tables
    assert (cust.source, cust.schema_name, cust.name) == ("web shop", "sales", "tbl_customers")
    assert [(c.name, c.data_type, c.nullable, c.is_primary_key) for c in cust.columns] == [
        ("id", "bigint", False, True), ("email", "varchar(80)", False, False)]
    assert s.notes == ["1 nested column(s) in the contract were left out."]
    link = orders.columns[1].foreign_key
    assert (link.ref_table, link.ref_column) == ("tbl_customers", "id")
    assert [c.data_type for c in orders.columns] == ["bigint", "bigint", "decimal(18,4)", "datetime"]


def test_the_wizard_reads_its_own_contracts():
    """What one warehouse promises can be the source of the next one."""
    files = bundle_files(project("tsql"))
    s = odcs.parse(files["contracts/warehouse.odcs.yaml"], "dw")
    fact = s.get("fact_order")
    assert fact.schema_name == "gold"
    assert next(c for c in fact.columns if c.name == "customer_key").foreign_key.ref_table == \
        "dim_customer"
    source = odcs.parse(files["contracts/sources/shop.odcs.yaml"])
    assert [c.name for c in source.get("Orders").columns] == [
        "OrderID", "CustomerID", "OrderDate", "Amount", "Status", "UpdatedAt"]


@pytest.mark.parametrize("text", ["a: [", "just words", "kind: DataContract\napiVersion: v2.2.2",
                                  "kind: DataContract\napiVersion: v3.1.0\nschema: []"])
def test_other_files_get_a_plain_message(text):
    with pytest.raises(odcs.ContractError):
        odcs.parse(text)


def test_the_upload_and_the_screen():
    web = TestClient(app)
    got = web.post("/api/bronze/csv?source=source1",
                   files={"file": ("shop.odcs.yaml", CONTRACT.encode())})
    assert got.status_code == 200 and len(got.json()["tables"]) == 2
    assert web.post("/api/bronze/csv", files={"file": ("x.yaml", b"nope")}).status_code == 400
    p = project()
    rows = {"shop.dbo.orders": {"columns": ["OrderID", "CustomerID", "Status"], "rows": [
        [1, 1, "ok"], [None, 1, "??"]]}}
    got = web.post("/api/contracts", json={"project": p.model_dump(by_alias=True, mode="json"),
                                           "samples": rows}).json()
    tables = {t["name"]: t for s in got["sources"] for t in s["tables"]}
    told = {x["text"]: x["broken"] for x in tables["dbo.Orders"]["promises"]}
    assert told == {"has at least 1 row": 0, "OrderID is never empty": 1,
                    "Status is one of: ok, X": 1}
    assert {x["broken"] for x in tables["dbo.Customers"]["promises"]} == {None}     # no rows here
    assert tables["dbo.Orders"]["notes"] == []
    assert got["version"]["version"] == "1.0.0" and "gold.fact_order" in got["tables"]
