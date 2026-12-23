from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dwwizard import __version__
from dwwizard.api import app
from dwwizard.ingest.csv_schema import SchemaCsvError, parse_csv_file, parse_csv_text
from dwwizard.models import TableKind
from dwwizard.naming import standardize, standardize_schema_names, standardize_table
from dwwizard.suggest import suggest

SAMPLE = Path(__file__).parent.parent / "dwwizard" / "samples" / "logistics_schema.csv"


@pytest.fixture
def schema():
    return parse_csv_file(str(SAMPLE))


# ---------- ingest
def test_parse_sample(schema):
    assert len(schema.tables) == 9
    orders = schema.get("Orders")
    assert [c.name for c in orders.primary_key] == ["OrderID"]
    assert orders.columns[1].foreign_key.ref_table == "Customers"


def test_information_schema_headers():
    text = "TABLE_SCHEMA,TABLE_NAME,COLUMN_NAME,DATA_TYPE,IS_NULLABLE\n" \
           "dbo,T1,Col1,INT,NO\n"
    s = parse_csv_text(text)
    assert s.tables[0].schema_name == "dbo"
    assert s.tables[0].columns[0].data_type == "int"
    assert s.tables[0].columns[0].nullable is False


def test_missing_required_header():
    with pytest.raises(SchemaCsvError):
        parse_csv_text("table_name,column_name\nT,C\n")


def test_missing_required_value():
    with pytest.raises(SchemaCsvError, match="Row 2"):
        parse_csv_text("table_name,column_name,data_type\nT,,int\n")


# ---------- naming
@pytest.mark.parametrize("raw,expected", [
    ("CustName", "customer_name"), ("ORDER_DT", "order_date"),
    ("Ship Date", "ship_date"), ("MCNum", "mc_number"),
    ("HTTPStatusCd", "http_status_code"), ("2ndAddr", "c_2nd_address"),
    ("OriginLocationID", "origin_location_id"),
])
def test_standardize(raw, expected):
    assert standardize(raw) == expected


def test_standardize_table_singular():
    assert standardize_table("Customers") == "customer"
    assert standardize_table("StatusCodes") == "status_code"
    assert standardize_table("Categories") == "category"


def test_collisions_detected():
    r = standardize_schema_names({"T": ["CustName", "cust_name", "Other"]})
    assert r["collisions"][0]["standard_name"] == "customer_name"


# ---------- suggestions
def kinds(s):
    return {t.table: t.kind for t in s.tables}


def test_classification(schema):
    k = kinds(suggest(schema))
    assert k["Orders"] == TableKind.FACT
    assert k["Loads"] == TableKind.FACT
    assert k["Invoices"] == TableKind.FACT
    assert k["Customers"] == TableKind.DIMENSION
    assert k["Carriers"] == TableKind.DIMENSION
    assert k["Locations"] == TableKind.DIMENSION
    assert k["StatusCodes"] == TableKind.LOOKUP
    assert k["OrderTags"] == TableKind.BRIDGE


def test_fk_inference_and_roles(schema):
    s = suggest(schema)
    loads = next(t for t in s.tables if t.table == "Loads")
    roles = {l.column: l.role for l in loads.dimension_links}
    assert roles["OriginLocationID"] == "origin"
    assert roles["DestLocationID"] == "destination"
    assert roles["CarrierID"] is None
    assert any("Loads.CarrierID" in n for n in s.notes)


def test_fact_details(schema):
    s = suggest(schema)
    orders = next(t for t in s.tables if t.table == "Orders")
    assert orders.grain == ["OrderID"]
    assert set(orders.measures) == {"TotalAmt", "Weight"}
    assert orders.degenerate_dims == ["OrderNum"]
    assert "dim_date" in s.bus_matrix["fact_order"]


def test_scd_suggestions(schema):
    s = {t.table: t for t in suggest(schema).tables}
    assert s["Customers"].suggested_scd == 2
    assert s["StatusCodes"].suggested_scd == 1


def test_lat_lon_not_measures(schema):
    s = {t.table: t for t in suggest(schema).tables}
    assert s["Locations"].measures == []


def test_declared_fk_not_overwritten(schema):
    suggest(schema)
    fk = schema.get("Loads").columns[1].foreign_key
    assert fk.ref_table == "Orders" and fk.inferred is False


# ---------- API
def test_api_flow():
    client = TestClient(app)
    assert client.get("/api/health").json() == {"status": "ok", "version": __version__}
    with open(SAMPLE, "rb") as f:
        r = client.post("/api/bronze/csv", files={"file": ("s.csv", f, "text/csv")})
    assert r.status_code == 200
    schema = r.json()
    r2 = client.post("/api/suggest", json=schema)
    assert r2.status_code == 200
    body = r2.json()
    assert body["llm"]["enabled"] is False
    assert "fact_load" in body["suggestions"]["bus_matrix"]
    r3 = client.post("/api/standardize", json=schema)
    assert r3.json()["tables"]["tms.dbo.Customers"]["columns"]["CustName"] == "customer_name"


def test_api_bad_csv():
    client = TestClient(app)
    r = client.post("/api/bronze/csv", files={"file": ("x.csv", b"a,b\n1,2\n", "text/csv")})
    assert r.status_code == 400


# ---------- fixes found in the browser walk-through
def test_two_sources_same_table_name(schema):
    from dwwizard.ingest.json_source import infer_from_json
    api = infer_from_json("invoices", [{"id": 1, "invoiceNo": "A", "amount": 5.0,
                                        "lines": [{"sku": "x", "qty": 1}]}], source="billing")
    merged = schema.model_copy(update={"tables": schema.tables + api.tables})
    s = suggest(merged)
    keys = [t.key for t in s.tables]
    assert len(keys) == len(set(keys))                       # no collisions
    assert "tms.dbo.invoices" in keys and "billing.api.invoices" in keys
    assert any("'invoice' comes from 2 tables" in n for n in s.notes)
    line = next(t for t in s.tables if t.table == "invoices_line")
    assert line.dimension_links[0].dimension_key == "billing.api.invoices"


def test_two_descriptive_columns_is_dimension():
    from dwwizard.ingest.csv_schema import parse_csv_text
    s = suggest(parse_csv_text(
        "table_name,column_name,data_type,is_primary_key\n"
        "trucks,truck_id,int,Y\ntrucks,unit_number,varchar,N\ntrucks,make,varchar,N\n"
        "tags,tag_id,int,Y\ntags,tag_name,varchar,N\n"))
    k = {t.table: t.kind for t in s.tables}
    assert k["trucks"] == TableKind.DIMENSION
    assert k["tags"] == TableKind.LOOKUP


def test_scd_tracked_seeded(schema):
    s = {t.table: t for t in suggest(schema).tables}
    assert s["Customers"].scd_tracked == ["CustName", "Addr1", "City", "StateCd", "StatusCd"]
    assert "CustomerID" not in s["Customers"].scd_tracked
