"""Step 4c: personal data, removal, masks, encryption, roles and row access."""
import json
import re

import duckdb
import industry as I
import pytest
import sqlglot
from test_warehouse_tool import FAKE_PYODBC, ask, opened, tool

from dwwizard import security
from dwwizard.design import build_design
from dwwizard.output import build_bundle, bundle_files
from dwwizard.project import (AccessRole, ColumnPrivacy, KeySettings, RowAccess,
                              SecuritySettings, SourceInfo)
from dwwizard.sample import run_test
from dwwizard.sqlgen import lit

TABLES = {
    "customers": ["CustomerID|int|k", "FirstName|varchar(50)", "PersonalEmail|varchar(100)|n",
                  "SocialSecurityNumber|varchar(11)|n", "Region|varchar(20)|n"],
    "orders": ["OrderID|int|k", "CustomerID|int||customers.CustomerID", "OrderDate|date",
               "Amount|decimal(10,2)", "UpdatedAt|datetime"],
}
ROWS = {"customers": [[1, "Ann", "ann@x.com", "123-45-6789", "north"],
                      [2, "Bob", "bob@x.com", "223-45-6789", "south"]],
        "orders": [[10, 1, "2026-01-05", 5, "2026-01-05 00:00:00"],
                   [11, 2, "2026-01-06", 7, "2026-01-06 00:00:00"]]}
CUSTOMERS = "s.dbo.customers"


def col(column, action="keep", **kw):
    return ColumnPrivacy(table=CUSTOMERS, column=column, action=action, **kw)


def project(target="duckdb", columns=(), roles=(), output="sql", kind="db", **kw):
    p = I.project(TABLES, target, **kw)
    p.security = SecuritySettings(columns=list(columns), roles=list(roles),
                                  limit_rows=any(r.rows for r in roles),
                                  limit_tables=any(r.tables for r in roles))
    p.output.output = output
    connection = {"kind": "sqlserver"} if kind == "db" else {}
    p.sources = {"s": SourceInfo(kind=kind, connection=connection)}
    p.extracts = {"s": "changes" if kind == "db" else "full"}
    return p


GONE = [col("SocialSecurityNumber", "remove"), col("PersonalEmail", "remove")]


# ---------------------------------------------------------------- finding
def flagged(tables, rows=None):
    p = I.project(tables)
    found = security.find(p, I.samples(tables, rows) if rows else None)
    return {(f["table"].split(".")[-1], f["column"]): f for f in found}


def test_flags_personal_columns_with_a_reason():
    got = flagged({"employees": [
        "EmployeeID|int|k", "FirstName|varchar(40)", "email_address|varchar(80)",
        "HomePhone|varchar(20)", "StreetAddress|varchar(90)", "zip_code|varchar(10)",
        "DOB|date", "SSN|varchar(11)", "DriversLicenseNumber|varchar(20)", "IBAN|varchar(34)",
        "last_login_ip|varchar(45)", "Latitude|float", "BloodType|varchar(3)",
        "Gender|char(1)", "AnnualSalary|decimal(10,2)"]})
    kinds = {c: f["kind"] for (_, c), f in got.items()}
    assert kinds == {
        "FirstName": "person_name", "email_address": "email", "HomePhone": "phone",
        "StreetAddress": "address", "zip_code": "postal_code", "DOB": "birth_date",
        "SSN": "national_id", "DriversLicenseNumber": "driver_license", "IBAN": "bank_card",
        "last_login_ip": "ip_address", "Latitude": "geo", "BloodType": "health",
        "Gender": "gender", "AnnualSalary": "salary"}
    assert all(f["reason"] and f["confidence"] in ("likely", "maybe") for f in got.values())


def test_false_friends():
    got = flagged({
        "customers": ["CustomerID|int|k", "customer_name|varchar(80)", "ssn_flag|bit",
                      "email_sent_date|date", "email_opt_in|char(1)", "phone_type|varchar(9)"],
        "products": ["ProductID|int|k", "product_name|varchar(80)", "ShippingWeight|int"],
        "shipments": ["ShipmentID|int|k", "file_name|varchar(80)", "ship_city|varchar(40)",
                      "ship_state|varchar(2)", "ip_rating|int", "mac_address|varchar(20)",
                      "carrier_name|varchar(40)", "address_id|int", "warehouse_name|varchar(9)"]})
    assert list(got) == [("customers", "customer_name")]
    assert got[("customers", "customer_name")]["confidence"] == "maybe"
    assert "company" in got[("customers", "customer_name")]["reason"]


def test_values_are_checked_here_and_never_returned():
    tables = {"t": ["id|int|k", "c1|varchar(40)", "c2|varchar(40)", "c3|varchar(40)",
                    "c4|varchar(40)", "c5|varchar(40)"]}
    rows = {"t": [[1, "a@b.com", "4111 1111 1111 1111", "123-45-6789", "555-123-4567", "1234"],
                  [2, "c@d.org", "5500005555555559", "321-54-9876", "(555) 987-6543", "2026"]]}
    rows = {"t": [r + [None] * (6 - len(r)) for r in rows["t"]]}
    p = I.project(tables)
    got = security.find(p, I.samples(tables, rows))
    assert {f["column"]: f["kind"] for f in got} == {
        "c1": "email", "c2": "bank_card", "c3": "national_id", "c4": "phone"}
    said = json.dumps(got)
    assert not any(str(v) in said for r in rows["t"] for v in r[1:5])
    rows["t"][0][2], rows["t"][1][2] = "4111111111111112", "5500005555555550"    # bad Luhn
    assert "c2" not in {f["column"] for f in security.find(p, I.samples(tables, rows))}


# ---------------------------------------------------------------- remove
def squashed(text):
    return re.sub(r"[_\s]", "", text.lower())


@pytest.mark.parametrize("target,output,kind", [
    ("tsql", "sql", "db"), ("tsql", "pipeline", "db"), ("tsql", "pipeline", "csv"),
    ("tsql", "dbt", "db"), ("fabric", "pipeline", "db"), ("fabric", "pipeline", "file"),
    ("fabric", "dbt", "db"), ("spark", "sql", "db"), ("spark", "dbt", "db"),
    ("duckdb", "sql", "db"), ("duckdb", "dbt", "db"), ("spark", "pipeline", "csv"),
    ("tsql", "pipeline", "json")])
def test_removed_columns_are_in_no_generated_file(target, output, kind):
    p = project(target, GONE, output=output, kind=kind)
    if kind == "json":
        p.sources["s"].connection = {"base_url": "https://example.test"}
    samples = I.samples(TABLES, ROWS)
    report = run_test(p, build_design(p), samples, [])
    assert not report.issues or not any("Security" in x for x in report.issues)
    data, _ = build_bundle(p, report)
    files = bundle_files(p) | {n.split('/', 1)[1]: t for n, t in _unzip(data).items()}
    bad = [name for name, text in files.items()
           if name != "project.dwwizard.json" and not name.startswith("security/")
           and re.search("socialsecurity|personalemail", squashed(text))]
    if output == "pipeline" and kind != "db":
        # A file or API copy maps the columns it writes, so the removed ones are not there either
        assert any("TabularTranslator" in t for t in files.values())
    assert not bad, bad
    for path, text in files.items():
        if path.startswith("pipeline/") and path.endswith(".json") and kind == "db":
            assert "SELECT * FROM [dbo].[customers]" not in text, path
            if path.endswith(("pl_load_warehouse.json", "pipeline-content.json")):
                assert "SELECT [CustomerID], [FirstName], [Region] FROM [dbo].[customers]" in text


def _unzip(data):
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n).decode("utf-8", "replace") for n in z.namelist()}


def test_loads_still_work_without_removed_columns(tmp_path):
    for path, text in bundle_files(project("duckdb", GONE)).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    (tmp_path / "settings" / "dev.toml").write_text(
        'protected = false\n[warehouse]\npath = "dev.duckdb"\n')
    code, said = tool(tmp_path, "deploy", "--env", "dev", "--yes")
    assert code == 0, said
    with opened(tmp_path) as con:
        con.execute("INSERT INTO bronze.s__dbo__customers VALUES (1, 'Ann', 'north')")
        con.execute("INSERT INTO bronze.s__dbo__orders VALUES "
                    "(10, 1, '2026-01-05', 5, '2026-01-05')")
    code, said = tool(tmp_path, "load", "--env", "dev")
    assert code == 0, said
    assert ask(tmp_path, "SELECT first_name FROM gold.dim_customer WHERE customer_id = 1") == \
        [("Ann",)]


def test_drop_script_for_an_existing_warehouse_is_all_comments():
    text = bundle_files(project("tsql", GONE))["security/drop_removed_columns.sql"]
    lines = [x for x in text.splitlines() if x.strip()]
    assert all(x.startswith("--") for x in lines)
    assert "-- ALTER TABLE [gold].[dim_customer] DROP COLUMN [personal_email];" in lines
    assert "-- ALTER TABLE [bronze].[s__dbo__customers] DROP COLUMN [PersonalEmail];" in lines


def test_a_key_cannot_be_removed_and_is_hidden_instead():
    p = project("tsql", [col("CustomerID", "remove")])
    assert "key" in security.blockers(p)[(CUSTOMERS, "CustomerID")]["remove"]
    d = build_design(p)
    assert not d.removed and any("not removed" in w for w in d.warnings)
    assert "ADD MASKED" in bundle_files(p)["sql/10_security.sql"]


# ---------------------------------------------------------------- the script
ROLES = [AccessRole(id="r1", name="Sales North", members=["DOMAIN\\ann"],
                    rows=[RowAccess(dimension="dim_customer", column="region",
                                    values=["north"], by_user=True)]),
         AccessRole(id="r2", name="Finance", tables=["fact_order"])]
KEEP = [col("PersonalEmail", roles=["r2"]), col("SocialSecurityNumber", roles=[], encrypt=True),
        col("FirstName", "not_personal")]


def script(target="tsql", columns=KEEP, roles=ROLES):
    return bundle_files(project(target, columns, roles))["sql/10_security.sql"]


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_the_script_is_safe_to_run_again(target):
    text = script(target)
    batches = [b for b in re.split(r"^GO\s*$", text, flags=re.M) if b.strip()]
    for role in ("dwr_sales_north", "dwr_finance", "dw_loader"):
        assert f"IF DATABASE_PRINCIPAL_ID(N'{role}') IS NULL CREATE ROLE [{role}];" in text
    # anything created is either guarded or dropped earlier in the script
    for m in re.finditer(r"^CREATE (TABLE|FUNCTION|SECURITY POLICY|CERTIFICATE|SYMMETRIC KEY)"
                         r" (\S+)", text, flags=re.M):
        what, name = m[1], m[2]
        before = text[:m.start()]
        if what == "FUNCTION":
            assert f"DROP FUNCTION {name}" in before
        elif what == "SECURITY POLICY":
            assert "DROP SECURITY POLICY [ops].[dw_rows]" in before
        else:
            assert "IF " in before.rsplit("\nGO\n", 1)[-1], name
    # functions are alone in their batch, and every right is taken away before it is given
    for b in batches:
        if "CREATE FUNCTION" in b:
            assert b.strip().startswith("CREATE FUNCTION")
    assert text.index("REVOKE SELECT ON SCHEMA::[bronze]") < text.index("GRANT SELECT ON")
    assert not re.search(r"GRANT [A-Z ]+ ON SCHEMA::\[(bronze|silver|ops|gold)\]", text)
    assert " DENY " not in text


def test_the_loader_is_never_filtered_or_masked():
    text = script()
    exempt = ("WHERE (COALESCE(IS_MEMBER(N'dw_loader'), 0) = 1 OR "
              "COALESCE(IS_MEMBER(N'db_owner'), 0) = 1 OR USER_NAME() = N'dbo')\n       OR ")
    functions = re.findall(r"CREATE FUNCTION .*?\nGO", text, flags=re.S)
    assert len(functions) == 2 and all(exempt in f for f in functions)
    assert "GRANT UNMASK TO [dw_loader];" in text
    files = bundle_files(project("tsql", KEEP, ROLES))
    procs = files["sql/05_load_procedures.sql"].split("CREATE OR ALTER PROCEDURE")[1:]
    assert procs and all("EXEC [ops].[assert_loader]" in x for x in procs if "[gold].[load" in x)
    assert "EXEC [ops].[encrypt_values]" in procs[-1]
    fabric = script("fabric", [col("PersonalEmail", roles=["r2"])])
    assert "GRANT UNMASK ON [gold].[dim_customer] ([personal_email]) TO [dw_loader];" in fabric


def test_masks_and_who_sees_the_real_value():
    text = script()
    assert "ALTER COLUMN [personal_email] ADD MASKED WITH (FUNCTION = 'email()')" in text
    assert "GRANT UNMASK ON [gold].[dim_customer] ([personal_email]) TO [dwr_finance];" in text
    assert "TO [dwr_sales_north];')" not in text
    # choosing "not personal" later takes the mask off again
    later = script(columns=[col("PersonalEmail", "not_personal")])
    assert "ALTER COLUMN [personal_email] DROP MASKED" in later
    # SQL Server checks DROP MASKED even when the IF is false, so it must run as text
    assert "EXEC(N'ALTER TABLE [gold].[dim_customer] ALTER COLUMN [personal_email] DROP MASKED;')" in later
    for t in (text, later):
        assert t.count("sys.masked_columns") == t.count("AND is_masked = 1)") > 0
    assert "IF ERROR_NUMBER() <> 16007 THROW;" in later
    assert "ADD MASKED" not in later


def test_a_masked_key_has_its_index_rebuilt():
    text = script(columns=[col("CustomerID", "keep", roles=[])])
    drop = text.index("DROP INDEX IF EXISTS [ix_dim_customer_customer_id]")
    mask = text.index("ALTER COLUMN [customer_id] ADD MASKED")
    assert drop < mask < text.index("CREATE NONCLUSTERED INDEX [ix_dim_customer_customer_id]")


def test_limit_tables_grants_only_the_picked_tables():
    text = script()
    assert "GRANT SELECT ON [gold].[fact_order] TO [dwr_finance]" in text
    assert "GRANT SELECT ON [gold].[dim_customer] TO [dwr_finance]" not in text
    assert "GRANT SELECT ON [gold].[dim_customer] TO [dwr_sales_north]" in text


def test_encryption_never_compares_ciphertext():
    files = bundle_files(project("tsql", KEEP, ROLES))
    assert "[ops].[hide](CONVERT(NVARCHAR(4000), [b].[SocialSecurityNumber], 121))" \
        in files["sql/02_silver_views.sql"]
    gold = files["sql/03_gold_tables.sql"]
    assert re.search(r"\[social_security_number\] VARCHAR\(64\)", gold)
    loads = files["sql/05_load_procedures.sql"]
    assert "ENCRYPTBYKEY" not in loads.upper()
    text = files["sql/10_security.sql"]
    assert "CRYPT_GEN_RANDOM" in files["sql/01b_secrets.sql"]
    assert "IF CERT_ID(N'dw_cert') IS NULL" in text and "PASSWORD = N'" not in text
    assert "[gold].[dim_customer_private]" in text
    assert sorted(files).index("sql/01b_secrets.sql") < sorted(files).index(
        "sql/02_silver_views.sql")
    # Fabric Warehouse cannot: masked instead, and the screen says so
    p = project("fabric", KEEP, ROLES)
    d = build_design(p)
    assert not d.secrets and any("only SQL Server" in w for w in d.warnings)
    assert "ENCRYPTBYKEY" not in bundle_files(p)["sql/10_security.sql"]


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_generated_queries_parse(target):
    files = bundle_files(project(target, KEEP, ROLES))
    for batch in re.split(r"^GO\s*$", files["sql/02_silver_views.sql"], flags=re.M):
        if "VIEW" in batch:
            sqlglot.parse_one(batch, read="tsql")
    for body in re.findall(r"RETURN (SELECT.*?);\nGO", files["sql/10_security.sql"], flags=re.S):
        sqlglot.parse_one(body, read="tsql")


def test_duckdb_and_spark_say_no_roles():
    for target in ("duckdb", "spark"):
        files = bundle_files(project(target, KEEP, ROLES))
        assert "sql/10_security.sql" not in files
        assert "no database roles" in files["security/README.md"]
    assert "OneLake" in bundle_files(project("spark", KEEP, ROLES))["security/README.md"]


def test_nothing_chosen_adds_no_files():
    files = bundle_files(project("tsql"))
    assert not [f for f in files if f.startswith("security/") or f == "sql/10_security.sql"]
    assert "assert_loader" not in files["sql/05_load_procedures.sql"]
    assert "may hold personal data and have no choice" in files["docs/design.md"]


# ---------------------------------------------------------------- who sees which rows
def test_row_filter_on_duckdb(tmp_path):
    """The same condition the SQL Server function uses, run on real rows."""
    roles = [
        AccessRole(id="north", name="North", rows=[
            RowAccess(dimension="dim_customer", column="region", values=["north"])]),
        AccessRole(id="own", name="Own", rows=[
            RowAccess(dimension="dim_customer", column="region", by_user=True)]),
        AccessRole(id="all", name="All")]
    p = project("tsql", roles=roles)
    d = build_design(p)
    pl = security.plan(d, p)
    assert list(pl.filtered) == ["dim_customer", "fact_order"]
    con = duckdb.connect()
    con.execute("CREATE SCHEMA gold; CREATE SCHEMA ops")
    con.execute('CREATE TABLE gold."dim_customer" (customer_key BIGINT, region VARCHAR)')
    con.execute("INSERT INTO gold.dim_customer VALUES (-1, NULL), (1, 'north'), (2, 'south'), "
                "(3, 'west')")
    con.execute('CREATE TABLE gold."fact_order" (order_id INT, customer_key BIGINT)')
    con.execute("INSERT INTO gold.fact_order VALUES (10, 1), (11, 2), (12, 3), (13, -1)")
    con.execute("CREATE TABLE ops.user_access (user_name VARCHAR, role_id VARCHAR, "
                "dimension VARCHAR, value VARCHAR)")
    con.execute("INSERT INTO ops.user_access VALUES ('amy', 'own', 'dim_customer', 'south'), "
                "('zed', 'north', 'dim_customer', 'west')")
    names = security.role_names(p)

    def sees(user, *member_of):
        keys = pl.filtered["fact_order"]
        where = security.row_condition(
            d, p, "fact_order", keys, member=lambda r: str(r in [names[m] for m in member_of]),
            user=lit(user), key=lambda i, c: f'f."{c}"',
            name=lambda s, n: f'{s}."{n}"', text=lit)
        return [r[0] for r in con.execute(
            f"SELECT order_id FROM gold.fact_order AS f WHERE {where} ORDER BY 1").fetchall()]

    def sees_customers(user, *member_of):
        """The dimension's own filter: it checks its own row and never reads itself."""
        where = security.row_condition(
            d, p, "dim_customer", pl.filtered["dim_customer"],
            member=lambda r: str(r in [names[m] for m in member_of]), user=lit(user),
            key=lambda i, c: f'f."{c}"', name=lambda s, n: f'{s}."{n}"', text=lit,
            own=lambda c: f'CAST(f."{c}" AS VARCHAR(400))')
        assert "gold" not in where
        return [r[0] for r in con.execute("SELECT customer_key FROM gold.dim_customer AS f "
                                          f"WHERE {where} ORDER BY 1").fetchall()]
    assert sees_customers("amy", "north") == [1]
    assert sees_customers("amy", "north", "own") == [1, 2]
    assert sees_customers("amy") == [] and sees_customers("amy", "all") == [-1, 1, 2, 3]

    sql = bundle_files(p)["sql/10_security.sql"]
    body = sql[sql.index("CREATE FUNCTION [ops].[rls_dim_customer]"):]
    body = body[:body.index("GO")]
    assert "[gold]" not in body and "@v0 VARCHAR(400)" in body

    assert sees("nobody") == []                                 # in no role: nothing
    assert sees("amy", "north") == [10]
    assert sees("amy", "own") == [11]                           # by user
    assert sees("zed", "own") == []                             # listed for another role only
    assert sees("amy", "north", "own") == [10, 11]              # two roles: both sets
    assert sees("amy", "all") == [10, 11, 12, 13]               # a role without row rules


# ---------------------------------------------------------------- warehouse.py
def test_warehouse_tool_sets_members_and_keeps_the_password_out(tmp_path):
    p = project("tsql", KEEP, ROLES)
    for path, text in bundle_files(p).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    example = (tmp_path / "settings" / "example.toml").read_text()
    assert 'dwr_sales_north = ["DOMAIN\\\\ann"]' in example
    assert 'master_key_password_from = "env:DW_KEY_PASSWORD"' in example
    fake = FAKE_PYODBC.replace("\\\\n", "\\n").replace(
        "ANSWERS = [", 'ANSWERS = [\n  ("WHERE r.name = ?", [("old_user",)]),')
    (tmp_path / "pyodbc.py").write_text(fake)
    (tmp_path / "settings" / "dev.toml").write_text(
        '[warehouse]\nserver = "localhost"\ndatabase = "w"\nlogin = "windows"\n'
        'trust_server_certificate = true\n[roles]\ndwr_finance = ["CORP\\\\fin]ance"]\n'
        'not_ours = ["x"]\n[security]\nmaster_key_password_from = "env:KEYPW"\n')
    secret = "Very'Secret-123"
    code, said = tool(tmp_path, "deploy", "--env", "dev", "--yes", KEYPW=secret)
    assert code == 0, said
    sent = [json.loads(x)[0] for x in (tmp_path / "asked.jsonl").read_text().splitlines()]
    assert "CREATE MASTER KEY ENCRYPTION BY PASSWORD = 'Very''Secret-123'" in sent
    assert "ALTER ROLE [dwr_finance] ADD MEMBER [CORP\\fin]]ance]" in sent
    assert "ALTER ROLE [dwr_finance] DROP MEMBER [old_user]" in sent
    assert not any("not_ours" in s for s in sent)
    assert secret not in said and "not_ours is not a role" in said
    for f in tmp_path.rglob("*"):
        if f.is_file() and f.name not in ("asked.jsonl", "pyodbc.py"):
            assert "Secret-123" not in f.read_text(errors="ignore"), f
    # the driver's own message would repeat the statement: it must not reach the screen
    (tmp_path / "pyodbc.py").write_text(fake.replace(
        'self.found = []', 'self.found = []\n        if "MASTER KEY ENC" in sql: '
        'raise Error(sql)'))
    code, said = tool(tmp_path, "deploy", "--env", "dev", "--yes", "--all", KEYPW=secret)
    assert code != 0 and "Secret-123" not in said, said


def test_the_screen_gets_blockers_and_support():
    got = security.review(project("fabric", KEEP, ROLES), I.samples(TABLES, ROWS))
    assert got["supports"] == {"remove": True, "mask": True, "encrypt": False, "rows": True,
                               "tables": True, "note": got["supports"]["note"]}
    assert "cannot encrypt" in got["supports"]["note"]
    names = {c["column"] for c in got["columns"]}
    assert {"FirstName", "PersonalEmail", "SocialSecurityNumber"} <= names
    assert "123-45-6789" not in json.dumps(got)
    assert {"name": "dim_customer", "kind": "dimension"}.items() <= \
        next(g for g in got["gold"] if g["name"] == "dim_customer").items()
    assert not security.review(project("duckdb"))["supports"]["mask"]


def test_hash_keys_and_pascal_case_still_build():
    p = project("tsql", KEEP + [col("Region", "remove")], ROLES)
    p.keys = KeySettings(strategy="hash")
    assert "sql/10_security.sql" in bundle_files(p)
