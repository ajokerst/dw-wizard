"""Optional bundle parts: external tables for Azure SQL sources, and the missing-row check."""
from __future__ import annotations

import json
import re
from pprint import pformat

from .design import Design, STable
from .pipelines import engine_of, source_kind
from .project import Project
from .sqlgen import qtable, qtarget

# Types an elastic query external table cannot have, and what to read them as instead.
WRAPPED = {"xml": "NVARCHAR(MAX)", "json": "NVARCHAR(MAX)", "text": "VARCHAR(MAX)",
           "ntext": "NVARCHAR(MAX)", "geography": None, "geometry": None,
           "hierarchyid": "NVARCHAR(4000)", "sql_variant": "NVARCHAR(4000)",
           "image": "VARBINARY(MAX)", "timestamp": "BINARY(8)", "rowversion": "BINARY(8)"}
TYPE_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9_ ]*(\(\s*(\d+|max)(\s*,\s*\d+)?\s*\))?", re.I)


def _line(text: object) -> str:
    """Text for a one-line comment."""
    return " ".join(str(text).split())


def _b(name: str) -> str:
    return qtarget(name, "tsql")


def _n(text: str) -> str:
    return "N'" + text.replace("'", "''") + "'"


def external_sources(d: Design, p: Project) -> list[STable]:
    return [s for s in d.silver if source_kind(p, s) == "db" and
            engine_of(p, s.source) in ("azuresql", "sqlserver")] if d.target == "tsql" else []


def external_table_files(d: Design, p: Project, header) -> dict[str, str]:
    """Elastic query: the warehouse reads the source database directly, no pipeline needed."""
    tables = external_sources(d, p)
    if not tables:
        return {}
    types = {(t.full_name.lower(), c.name): (c.source_type or c.data_type)
             for t in p.schema_.tables for c in t.columns}
    ext, load, wrap = [], [], []
    for src in sorted({s.source for s in tables}):
        conn = (p.sources[src].connection or {}) if src in p.sources else {}
        server, db = conn.get("server") or "REPLACE_SERVER", conn.get("database") or "REPLACE_DB"
        ext.append(f"""-- Source {src}. Elastic query works between Azure SQL databases only.
-- Run these four statements once, with your own values, then leave them commented out.
-- CREATE MASTER KEY ENCRYPTION BY PASSWORD = 'REPLACE_with_a_strong_password';
-- CREATE DATABASE SCOPED CREDENTIAL {_b('cred_' + src)}
--     WITH IDENTITY = 'REPLACE_login_that_can_only_read', SECRET = 'REPLACE_password';
-- CREATE EXTERNAL DATA SOURCE {_b('src_' + src)} WITH (TYPE = RDBMS,
--     LOCATION = {_n(str(server))}, DATABASE_NAME = {_n(str(db))},
--     CREDENTIAL = {_b('cred_' + src)});""")
    ext.append("IF SCHEMA_ID(N'ext') IS NULL EXEC(N'CREATE SCHEMA [ext]');")
    for s in tables:
        defs, picks, wrapped = [], [], False
        for name, _, _ in s.bronze_columns:
            raw = types.get((s.key, name), "nvarchar(4000)")
            base = raw.split("(")[0].strip().lower()
            if base in WRAPPED:
                wrapped = True
                as_type = WRAPPED[base] or "NVARCHAR(MAX)"
                read = f"{_b(name)}.STAsText()" if base in ("geography", "geometry") else _b(name)
                picks.append(f"CAST({read} AS {as_type}) AS {_b(name)}")
                defs.append(f"    {_b(name)} {as_type} NULL")
            else:
                picks.append(_b(name))
                # Only a plain type goes into the DDL; anything else is read as text.
                plain = TYPE_TEXT.fullmatch(raw.strip())
                defs.append(f"    {_b(name)} {raw.upper() if plain else 'NVARCHAR(MAX)'} NULL")
        obj = s.table + ("_ext" if wrapped else "")
        if wrapped:
            wrap.append(f"-- {s.source}: run in database "
                        f"{_line((p.sources[s.source].connection or {}).get('database') or s.source)}\n"
                        f"CREATE OR ALTER VIEW {_b(s.schema_name)}.{_b(obj)} AS\nSELECT "
                        + ",\n       ".join(picks)
                        + f"\nFROM {_b(s.schema_name)}.{_b(s.table)};")
        ext.append(f"IF OBJECT_ID(N'ext.{s.bronze_name}') IS NULL\n"
                   f"CREATE EXTERNAL TABLE {qtable('ext', s.bronze_name, 'tsql')} (\n"
                   + ",\n".join(defs) + f"\n) WITH (DATA_SOURCE = {_b('src_' + s.source)}, "
                   f"SCHEMA_NAME = {_n(s.schema_name)}, OBJECT_NAME = {_n(obj)});")
        bronze = qtable("bronze", s.bronze_name, "tsql")
        names = [_b(n) for n, _, _ in s.bronze_columns]
        cols = ", ".join(names)
        frm = qtable("ext", s.bronze_name, "tsql")
        stamp, values = "", ""
        if d.load_columns:
            stamp = ", [dw_run_id], [dw_source_file], [dw_loaded_at]"
            values = f", @run, {_n(f'{s.source}.{s.schema_name}.{s.table}')}, SYSUTCDATETIME()"
        newest = next((c.bronze for c in s.columns if c.name == s.order_by), None)
        if s.extract == "full" or s.source not in p.extracts:
            body = (f"    TRUNCATE TABLE {bronze};\n    INSERT INTO {bronze} ({cols}{stamp})\n"
                    f"    SELECT {cols}{values} FROM {frm};")
        elif newest:
            # Read the high mark first so it can be sent to the source as a filter.
            var = f"@since_{len(load)}"
            body = (f"    DECLARE {var} DATETIME2(6) = (SELECT MAX({_b(newest)}) FROM {bronze});\n"
                    f"    INSERT INTO {bronze} ({cols}{stamp})\n    SELECT {cols}{values} FROM "
                    f"{frm}\n    WHERE {var} IS NULL OR {_b(newest)} > {var};")
        else:
            body = (f"    -- No last-changed column: add only rows that are not there yet.\n"
                    f"    INSERT INTO {bronze} ({cols}{stamp})\n    SELECT {cols}{values} FROM (\n"
                    f"        SELECT {cols} FROM {frm}\n        EXCEPT\n"
                    f"        SELECT {cols} FROM {bronze}\n    ) AS n;")
        load.append(body)
    proc = ("CREATE OR ALTER PROCEDURE [bronze].[load_from_external]\nAS\nBEGIN\n"
            "    SET NOCOUNT ON;\n    SET XACT_ABORT ON;\n"
            + ("    DECLARE @run VARCHAR(100) = CONVERT(VARCHAR(36), NEWID());\n"
               if d.load_columns else "") + "\n" + "\n\n".join(
                   f"    BEGIN TRANSACTION;\n{b}\n    COMMIT TRANSACTION;" for b in load) + "\nEND;")
    files = {"sql/08_external_tables.sql": header(
        "External tables that read the source databases, and bronze.load_from_external to copy "
        "them into bronze. Run bronze.load_from_external, then gold.load_all.") + "\n"
        + "\nGO\n\n".join(ext + [proc]) + "\n"}
    if wrap:
        files["sql/08a_run_in_source_first.sql"] = (
            "-- Views for columns an external table cannot read (xml, geography, text...).\n"
            "-- Run in: the SOURCE database named above each view, before 08_external_tables.sql."
            "\n\n" + "\nGO\n\n".join(wrap) + "\n")
    return files


# ---------------------------------------------------------------- missing rows
ENGINES = ("sqlserver", "fabric", "postgres", "duckdb", "oracle", "mysql", "mariadb", "snowflake")


def _doc(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9 _.-]", "_", text)


def missing_rows_script(d: Design, p: Project) -> str | None:
    """A script that compares source keys with the keys that reached bronze."""
    tables = []
    for s in d.silver:
        if source_kind(p, s) != "db":
            continue
        keys = [c.bronze for n in s.natural_key for c in s.columns if c.name == n and c.bronze]
        if keys:
            tables.append({"source": s.source, "schema": s.schema_name, "table": s.table,
                           "bronze": s.bronze_name, "keys": keys,
                           "full": s.extract == "full"})
    if not tables:
        return None
    sources = {}
    for t in tables:
        info = p.sources[t["source"]].connection or {}
        kind = info.get("kind")
        sources[t["source"]] = {"kind": kind if kind in ENGINES else "sqlserver",
                                "server": info.get("server"), "database": info.get("database")}
    names = {n: "DW_SOURCE_" + "".join(ch if ch.isalnum() else "_" for ch in n).upper()
             for n in sources}
    # This text sits inside the script's docstring: keep quotes and backslashes out of it.
    settings = "\n".join(f"    {v}   connection to source '{_doc(n)}' ({sources[n]['kind']})"
                         for n, v in names.items())
    how = {"tsql": "sqlserver", "fabric": "sqlserver", "spark": "sqlserver",
           "duckdb": "duckdb"}[d.target]
    kinds = {v["kind"] for v in sources.values()}
    more = ""
    if kinds & {"oracle", "mysql", "mariadb", "snowflake"}:
        more = ("\nOracle, MySQL, MariaDB and Snowflake take the connection as JSON, for example\n"
                '  Oracle     {"user": "...", "password": "...", "dsn": "host:1521/service"}\n'
                '  MySQL      {"host": "...", "user": "...", "password": "...", "database": "..."}\n'
                '  Snowflake  {"account": "...", "user": "...", "password": "...",\n'
                '              "database": "...", "warehouse": "..."}\n'
                "Needs: pip install oracledb / pymysql / snowflake-connector-python\n")
    return f'''"""Find rows that are in a source but never reached the warehouse.

Reads key columns only, from both sides, and changes nothing. For each source table it
compares the keys in the source with the keys in bronze and lists the ones that are missing.

Set one environment variable per connection, so no password is ever in this file or in your
command history:
{settings}
    DW_WAREHOUSE   connection to the warehouse ({how})

Connection values: an ODBC string for SQL Server and Fabric
(Driver={{ODBC Driver 18 for SQL Server}};Server=...;Database=...;Authentication=
ActiveDirectoryInteractive;Encrypt=yes;), a psycopg string for Postgres, a file for DuckDB.
{more}
Run: python checks/find_missing_rows.py [table ...]
Writes missing_rows.xlsx, or a CSV per table when openpyxl is not installed.
Needs: pip install pyodbc openpyxl   (psycopg for Postgres, duckdb for DuckDB)

Rows added to the source since the last load show up as missing too: run it right after a load.
"""
import csv
import datetime
import decimal
import json
import os
import sys

TABLES = {pformat(tables, indent=4, sort_dicts=False)}
KIND = {json.dumps({n: v["kind"] for n, v in sources.items()}, indent=4)}
ENV = {json.dumps(names, indent=4)}
WAREHOUSE_KIND = {json.dumps(how)}
SHOW = 10_000       # most missing keys listed per table; the count is always complete


def connect(kind, variable):
    text = os.environ.get(variable)
    if not text:
        sys.exit(f"Set {{variable}} first (see the top of this file)")
    if kind == "postgres":
        import psycopg
        con = psycopg.connect(text)
        con.read_only = True
        return con
    if kind == "duckdb":
        import duckdb
        return duckdb.connect(text, read_only=True)
    if kind in ("oracle", "mysql", "mariadb", "snowflake"):
        options = json.loads(text)
        if kind == "snowflake":
            import snowflake.connector
            return snowflake.connector.connect(**options)
        if kind == "oracle":
            import oracledb
            con = oracledb.connect(**options)
            con.cursor().execute("SET TRANSACTION READ ONLY")
            return con
        import pymysql
        con = pymysql.connect(charset="utf8mb4", **options)
        con.cursor().execute("SET SESSION TRANSACTION READ ONLY")
        return con
    import pyodbc
    return pyodbc.connect(text + (";" if not text.endswith(";") else "")
                          + "ApplicationIntent=ReadOnly;", readonly=True, timeout=30)


def quoted(kind, name):
    if kind in ("mysql", "mariadb"):
        return "`" + name.replace("`", "``") + "`"
    return "[" + name.replace("]", "]]") + "]" if kind in ("sqlserver", "fabric") else \\
        '"' + name.replace('"', '""') + '"'


def plain(value):
    """One spelling per value, so 5, 5.0 and '5 ' from two engines compare as equal."""
    if value is None:
        return None
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (int, float, decimal.Decimal)):
        number = decimal.Decimal(str(value))
        return format(number.normalize(), "f") if number else "0"
    if isinstance(value, datetime.datetime):
        return value.replace(tzinfo=None).isoformat(timespec="milliseconds")
    if isinstance(value, datetime.date):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return str(value).rstrip().lower()      # SQL Server ignores case and trailing spaces


def keys(con, kind, schema, table, columns):
    """{{comparable key: key as stored}}"""
    cols = ", ".join(quoted(kind, c) for c in columns)
    cur = con.cursor()
    cur.execute(f"SELECT DISTINCT {{cols}} FROM {{quoted(kind, schema)}}.{{quoted(kind, table)}}")
    found = {{}}
    while rows := cur.fetchmany(50_000):
        for row in rows:
            found[tuple(plain(v) for v in row)] = tuple(row)
    return found


def main():
    wanted = {{x.lower() for x in sys.argv[1:]}}
    warehouse = connect(WAREHOUSE_KIND, "DW_WAREHOUSE")
    sources, summary, detail = {{}}, [], {{}}
    for t in TABLES:
        if wanted and t["table"].lower() not in wanted:
            continue
        name = t["source"]
        kind = KIND[name]
        label = f"{{name}}.{{t['schema']}}.{{t['table']}}"
        try:
            if name not in sources:
                sources[name] = connect(kind, ENV[name])
            here = keys(sources[name], kind, t["schema"], t["table"], t["keys"])
            there = keys(warehouse, WAREHOUSE_KIND, "bronze", t["bronze"], t["keys"])
        except SystemExit:
            raise
        except Exception as error:
            print(f"ERROR    {{label}}: {{error}}")
            summary.append([label, ", ".join(t["keys"]), "", "", "", "", f"error: {{error}}"])
            for con in (sources.get(name), warehouse):
                if hasattr(con, "rollback"):
                    con.rollback()
            continue
        missing = [here[k] for k in here if k not in there]
        gone = sum(1 for k in there if k not in here)
        state = "MISSING" if missing else "OK"
        print(f"{{state:8}} {{label}}: {{len(missing):,}} of {{len(here):,}} source rows missing"
              + (f", {{gone:,}} in the warehouse no longer in the source" if gone else ""))
        summary.append([label, ", ".join(t["keys"]), len(here), len(there), len(missing), gone,
                        state])
        if missing:
            detail[label] = [t["keys"]] + sorted(missing, key=str)[:SHOW]
    write(summary, detail)
    if any(row[-1] != "OK" for row in summary):
        sys.exit(1)


HEAD = ["Table", "Key", "In source", "In warehouse", "Missing", "Gone from source", "Result"]


def write(summary, detail):
    try:
        import openpyxl
    except ImportError:
        with open("missing_rows.csv", "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows([HEAD] + summary)
        for label, rows in detail.items():
            with open(f"missing_{{label}}.csv", "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerows(rows)
        print("Saved missing_rows.csv")
        return
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Summary"
    for row in [HEAD] + summary:
        sheet.append(row)
    for label, rows in detail.items():
        short = "".join("_" if ch in ':/\\\\?*[]' else ch for ch in label)[-28:]
        title, n = short, 2
        while title in book.sheetnames:
            title, n = f"{{short}}{{n}}", n + 1
        page = book.create_sheet(title)
        for row in rows:
            page.append([v if isinstance(v, (int, float, str, type(None))) else str(v)
                         for v in row])
            for cell in page[page.max_row]:
                if cell.data_type == "f":       # a key starting with = is text, not a formula
                    cell.data_type = "s"
    book.save("missing_rows.xlsx")
    print("Saved missing_rows.xlsx")


if __name__ == "__main__":
    main()
'''
