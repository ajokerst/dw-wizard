"""Compare with an existing warehouse, the missing-row script, external tables, pipelines."""
import json
import os
import re
import subprocess
import sys

import duckdb
import pytest
import sqlglot

import industry as I
from dwwizard import compare as C
from dwwizard.design import build_design
from dwwizard.ingest.db_metadata import ConnectionRequest
from dwwizard.output import bundle_files
from dwwizard.project import SourceInfo


def _build(path, files):
    con = duckdb.connect(str(path))
    for f in sorted(k for k in files if k.startswith("sql/")):
        con.execute(files[f])
    con.close()


@pytest.mark.parametrize("name", I.NAMES)
def test_compare_then_apply_then_nothing_left(name, tmp_path):
    p = I.project(I.load(name)["tables"], target="duckdb")
    d, db = build_design(p), tmp_path / "w.duckdb"
    req = ConnectionRequest(kind="duckdb", path=str(db))
    duckdb.connect(str(db)).close()
    empty = C.compare(d, req)
    assert {x.kind for x in empty.differences} == {"new_table"}
    _build(db, bundle_files(p))
    done = C.compare(d, req)
    assert done.differences == [] and done.sql == "" and done.same == len(C.expected(d))
    # an older version of the warehouse: a table, a column and a size behind; one table extra
    fact = next(g for g in d.gold if g.kind == "fact")
    drop = next(c.name for c in reversed(fact.columns) if c.role in ("attribute", "measure"))
    dim = next(g for g in d.gold if g.is_dim)
    con = duckdb.connect(str(db))
    con.execute(f'ALTER TABLE gold."{fact.name}" DROP COLUMN "{drop}"')
    con.execute(f'DROP TABLE gold."{dim.name}"')
    con.execute("ALTER TABLE gold.dim_date ALTER COLUMN day_of_month SET DATA TYPE SMALLINT")
    con.execute("CREATE TABLE gold.mine (id INT); ALTER TABLE gold.dim_date ADD COLUMN note TEXT")
    con.close()
    got = C.compare(d, req)
    kinds = {(x.kind, x.table, x.column) for x in got.differences}
    assert kinds == {("new_column", f"gold.{fact.name}", drop), ("new_table", f"gold.{dim.name}", None),
                     ("wider", "gold.dim_date", "day_of_month"), ("extra_table", "gold.mine", None),
                     ("extra_column", "gold.dim_date", "note")}
    assert "DROP" not in got.sql.upper()
    con = duckdb.connect(str(db))
    con.execute(got.sql)
    con.close()
    after = C.compare(d, req)
    assert {x.kind for x in after.differences} == {"extra_table", "extra_column"} and not after.sql


class _Fake:
    """Answers the metadata query with a design's own tables, edited."""
    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        return self

    def execute(self, sql):
        if "temporal_type" in sql:
            raise RuntimeError("not here")

    description = [(c,) for c in ("schema_name", "table_name", "column_name", "data_type",
                                  "is_nullable")]

    def fetchall(self):
        return self.rows


@pytest.mark.parametrize("target,kind", [("tsql", "sqlserver"), ("fabric", "fabric")])
def test_sql_server_changes_are_safe(target, kind):
    p = I.project(I.load("retail")["tables"], target=target)
    d = build_design(p)
    rows = [[*t.split("."), n, C.render_type(ct, target).lower(), "YES" if nul else "NO"]
            for t, cols in C.expected(d).items() for n, ct, nul in cols]
    req = ConnectionRequest(kind=kind, server="x", database="y", auth="entra_default")
    assert C.compare(d, req, _Fake([tuple(r) for r in rows])).differences == []
    dim = d.gold_by_name("dim_store")
    text = [c.name for c in dim.columns if c.ctype.base == "varchar" and c.role == "attribute"]
    for r in rows:
        if r[1] == "dim_store" and r[2] == text[0]:
            r[3] = "varchar(3)"                 # too small: widen
        if r[1] == "dim_store" and r[2] == text[1]:
            r[3] = "varchar(max)"               # bigger already: leave
        if r[1] == "dim_date" and r[2] == "full_date":
            r[3] = "varchar(20)"                # another kind: by hand
    rows.append(["gold", "dim_store", "must_fill", "int", "NO"])
    got = C.compare(d, req, _Fake([tuple(r) for r in rows]))
    by = {(x.column): x for x in got.differences}
    assert by[text[0]].kind == ("wider" if target == "tsql" else "type")
    assert "Nothing to do" in by[text[1]].note
    assert by["full_date"].kind == "type" and by["must_fill"].kind == "blocks_load"
    live = "\n".join(x for x in got.sql.splitlines() if not x.startswith("--"))
    assert ("ALTER COLUMN" in live) is (target == "tsql")
    assert "DROP " not in live and "must_fill" not in live and "full_date" not in live
    for batch in live.split("\nGO\n"):
        if batch.strip():
            sqlglot.parse(batch, read="tsql")
    with pytest.raises(ValueError):
        C.compare(d, ConnectionRequest(kind="postgres"))


def _db_project(target="duckdb", server=None, **out):
    p = I.project(I.load("retail")["tables"], target=target)
    p.sources = {"s": SourceInfo(kind="db", connection={
        "kind": "duckdb" if not server else "sqlserver", "server": server, "database": "pos"})}
    for k, v in out.items():
        setattr(p.output, k, v)
    return p


def test_missing_rows_script_finds_what_did_not_arrive(tmp_path):
    p = _db_project()
    files = bundle_files(p)
    src, wh = tmp_path / "s.duckdb", tmp_path / "w.duckdb"
    _build(wh, files)
    con = duckdb.connect(str(src))
    con.execute("CREATE SCHEMA dbo")
    d = build_design(p)
    for s in d.silver:
        cols = ", ".join(f'"{n}" {C.render_type(t, "duckdb")}' for n, t, _ in s.bronze_columns)
        con.execute(f'CREATE TABLE dbo."{s.table}" ({cols})')
    st = next(s for s in d.silver if s.table == "stores")
    key = next(c.bronze for c in st.columns if c.name == st.natural_key[0])
    for i in (1, 2, 3):
        con.execute(f'INSERT INTO dbo.stores ("{key}") VALUES ({i})')
    con.close()
    con = duckdb.connect(str(wh))
    for i in (1, 3, 9):
        con.execute(f'INSERT INTO bronze."{st.bronze_name}" ("{key}") VALUES ({i})')
    con.close()
    script = tmp_path / "find.py"
    script.write_text(files["checks/find_missing_rows.py"])
    env = {**os.environ, "DW_SOURCE_S": str(src), "DW_WAREHOUSE": str(wh)}
    r = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env, capture_output=True,
                       text=True)
    assert r.returncode == 1 and "1 of 3 source rows missing, 1 in the warehouse" in r.stdout, \
        r.stdout + r.stderr
    import openpyxl
    book = openpyxl.load_workbook(tmp_path / "missing_rows.xlsx")
    assert [c.value for c in book.worksheets[1]["A"]] == [key, 2]
    r = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True,
                       env={k: v for k, v in env.items() if k != "DW_WAREHOUSE"})
    assert "Set DW_WAREHOUSE first" in r.stderr
    p.sources = {}
    assert "checks/find_missing_rows.py" not in bundle_files(p)


def test_external_tables():
    p = _db_project("tsql", "shop.database.windows.net", external_tables=True, load_columns=True)
    t = p.schema_.tables[0]
    t.columns[-1].data_type = "xml"
    p.extracts = {"s": "changes"}
    files = bundle_files(p)
    sql, first = files["sql/08_external_tables.sql"], files["sql/08a_run_in_source_first.sql"]
    d = build_design(p)
    assert sql.count("CREATE EXTERNAL TABLE [ext]") == len(d.silver)
    assert "SOURCE database" in first and f"[{t.name}_ext]" in first and f"N'{t.name}_ext'" in sql
    assert "TRUNCATE" not in sql and ("@since_" in sql or "EXCEPT" in sql)
    assert "[dw_run_id]" in sql and "dw_loaded_at" in files["sql/01_bronze_tables.sql"]
    p.extracts = {"s": "full"}
    assert "TRUNCATE TABLE [bronze]" in bundle_files(p)["sql/08_external_tables.sql"]
    p.target = "fabric"
    assert "sql/08_external_tables.sql" not in bundle_files(p)


# ---------------------------------------------------------------- pipelines
def _walk(acts):
    names = {a["name"] for a in acts}
    assert len(names) == len(acts)
    for a in acts:
        assert len(a["name"]) <= 55 and {x["activity"] for x in a["dependsOn"]} <= names
        yield a
        tp = a.get("typeProperties", {})
        for k in ("activities", "ifTrueActivities"):
            yield from _walk(tp.get(k, []))


@pytest.mark.parametrize("target", ["tsql", "fabric", "spark"])
@pytest.mark.parametrize("on", [False, True])
def test_pipeline_shape(target, on):
    p = I.project(I.load("retail")["tables"], target=target)
    p.sources = {"s": SourceInfo(kind="file", files={
        "stores": {"name": "stores.csv", "delimiter": ";"},
        "products": {"name": "p.xlsx", "sheet": "Items"}})}
    p.extracts = {"s": "full"}
    p.output.output = "pipeline"
    p.output.file_folders = p.output.failure_alert = p.output.load_columns = on
    files = bundle_files(p)
    fabric = target != "tsql"
    root = "pipeline/fabric/pl_load_warehouse.DataPipeline/"
    path = root + "pipeline-content.json" if fabric else \
        "pipeline/adf/pipeline/pl_load_warehouse.json"
    body = json.loads(files[path])
    assert list(body) == (["properties"] if fabric else ["name", "properties"])
    acts = list(_walk(body["properties"]["activities"]))
    text = files[path]
    assert "@param." not in "".join(v for k, v in files.items() if k.startswith("pipeline/"))
    if fabric:
        plat = json.loads(files[root + ".platform"])
        assert plat["metadata"]["type"] == "DataPipeline" and plat["config"]["version"] == "2.0"
        assert "referenceName" not in text
    else:
        refs = set(re.findall(r'"referenceName": "(d?s?l?s?_[^"]+|ds_[^"]+|ls_[^"]+)"',
                              "".join(files.values())))
        have = {k.split("/")[-1][:-5] for k in files if k.startswith("pipeline/adf/")}
        assert refs <= have, refs - have
        for k, v in files.items():
            if "/dataset/" in k:
                ds = json.loads(v)["properties"]
                used = set(re.findall(r"@dataset\(\)\.(\w+)", v))
                assert used == set(ds.get("parameters", {}))
    names = {a["name"] for a in acts}
    assert len(names) == len(acts)          # ADF: unique in the whole pipeline, loops included
    assert ({"Archive text file", "Set aside text file", "Stop on bad text file", "Any text files"} <= names) is on
    assert ("Tell the team" in names) is on and ("dw_run_id" in text) is on
    if on:
        bronze = next(a for a in acts if a["name"] == "Copy text file to bronze")
        assert "modifiedDatetimeEnd" in json.dumps(bronze)
        items = next(a for a in acts if a["name"] == "Land text files")["typeProperties"]["items"]
        rows = json.loads(re.search(r"@json\('(.*)'\)", items["value"]).group(1))
        assert {"stores", "returns"} <= {r["folder"] for r in rows}
        assert next(r for r in rows if r["folder"] == "stores")["delimiter"] == ";"
        assert "http" not in next(a for a in acts if a["name"] == "Tell the team")[
            "typeProperties"].get("url", {}).get("value", "")       # no address is ever stored
