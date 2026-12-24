#!/usr/bin/env python3
"""Copy source tables and files into bronze.

    python warehouse.py load --env dev                  runs this first, then loads gold
    python sources/load_tables.py --env dev [table ...]     on its own, or only some tables
    python sources/load_tables.py --env dev --check     look, copy nothing

Where each source is lives in settings/<env>.toml under [source.<name>]. A source without that
section is left alone: you fill its bronze tables yourself.

Databases are only read. "full" tables replace what bronze has, "changes" tables add the rows
changed since the newest one in bronze. Files are found by name in the source's folder:
Orders.csv, or Orders_2026-03-01.csv and so on. One table is one transaction. An empty source
never empties bronze. It ends with code 1 if any table failed.

Needs the driver of the source: pyodbc, psycopg, oracledb, pymysql, snowflake-connector-python,
duckdb, or openpyxl for Excel.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import decimal
import hashlib
import io
import os
import pathlib
import re
import sys
import tempfile
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import warehouse as W  # noqa: E402  (warehouse.py next to this folder)

TABLES: list = []       # filled in by DW Wizard

CHUNK = 20_000
KEYS_AT_MOST = 1_000_000        # up to here the keys themselves are compared, not only counted
FILE_LOG = "source_files"


class Bad(Exception):
    """A message a person can act on. Never holds a value from a row."""


# ---------------------------------------------------------------- reading databases
def connect(engine: str, s: dict, name: str):
    def driver(module: str, package: str = ""):
        try:
            return __import__(module, fromlist=["x"])
        except ImportError:
            raise Bad(f"This needs: pip install {package or module}") from None

    def need(*keys):
        for k in keys:
            if not s.get(k):
                raise Bad(f"[source.{name}] {k} is missing in the settings file")
    password = W.secret(s.get("password_from"), f"password of {name}")
    if engine in ("sqlserver", "azuresql", "fabric"):
        need("server", "database")
        pyodbc = driver("pyodbc")
        return pyodbc.connect(W.odbc_text(s) + "ApplicationIntent=ReadOnly;", readonly=True,
                              timeout=60)
    if engine == "duckdb":
        need("path")
        path = pathlib.Path(s["path"])
        return driver("duckdb").connect(str(path if path.is_absolute() else ROOT / path),
                                        read_only=True)
    need("server", "user")
    if engine == "postgres":
        con = driver("psycopg", "psycopg[binary]").connect(
            host=s["server"], port=s.get("port", 5432), dbname=s.get("database"),
            user=s["user"], password=password or None, connect_timeout=30)
        con.read_only = True
        return con
    if engine == "oracle":
        dsn = s["server"] if "/" in str(s["server"]) or not s.get("database") else \
            f"{s['server']}:{s.get('port', 1521)}/{s['database']}"
        con = driver("oracledb").connect(user=s["user"], password=password, dsn=dsn)
        con.cursor().execute("SET TRANSACTION READ ONLY")
        return con
    if engine in ("mysql", "mariadb"):
        pymysql = driver("pymysql")
        con = pymysql.connect(host=s["server"], port=int(s.get("port", 3306)), user=s["user"],
                              password=password, database=s.get("database") or None,
                              charset="utf8mb4", connect_timeout=30,
                              cursorclass=pymysql.cursors.SSCursor)
        con.cursor().execute("SET SESSION TRANSACTION READ ONLY")
        return con
    if engine == "snowflake":
        keys = {k: s[k] for k in ("database", "warehouse", "role") if s.get(k)}
        if s.get("key_file"):
            keys["private_key_file"] = s["key_file"]
            if password:
                keys["private_key_file_pwd"] = password
        else:
            keys["password"] = password
        return driver("snowflake.connector", "snowflake-connector-python").connect(
            account=s["server"], user=s["user"], **keys)
    raise Bad(f"{engine} sources cannot be read by this file")


def quoted(engine: str, name: str) -> str:
    if engine in ("mysql", "mariadb"):
        return "`" + name.replace("`", "``") + "`"
    if engine in ("sqlserver", "azuresql", "fabric"):
        return "[" + name.replace("]", "]]") + "]"
    return '"' + name.replace('"', '""') + '"'


MARK = {"postgres": "%s", "mysql": "%s", "mariadb": "%s", "snowflake": "%s", "oracle": ":1"}


def query(t: dict, since) -> tuple[str, list]:
    engine = t["engine"]
    cols = ", ".join(quoted(engine, c) for c, _ in t["columns"])
    sql = f"SELECT {cols} FROM {quoted(engine, t['schema'])}.{quoted(engine, t['table'])}"
    if engine in ("postgres", "mysql", "mariadb", "snowflake"):
        sql = sql.replace("%", "%%") if since is not None else sql
    if since is None:
        return sql, []
    col = quoted(engine, t["newest"])
    return f"{sql} WHERE {col} >= {MARK.get(engine, '?')} OR {col} IS NULL", [since]


def database_rows(con, t: dict, since):
    cur = con.cursor()
    sql, values = query(t, since)
    cur.execute(sql, values) if values else cur.execute(sql)
    while rows := cur.fetchmany(CHUNK):
        yield [list(r) for r in rows]


# ---------------------------------------------------------------- reading files
def folder_of(s: dict, name: str) -> pathlib.Path:
    folder = pathlib.Path(s.get("folder") or f"data/{name}")
    return folder if folder.is_absolute() else ROOT / folder


def files_of(t: dict, s: dict) -> list[pathlib.Path]:
    """The table's files, oldest first: Orders.csv, Orders_2026-03-01.csv, Orders 2.csv."""
    folder = folder_of(s, t["source"])
    stem, _, ext = t["file"].rpartition(".")
    same = re.compile(re.escape(stem) + r"([ _.-]?\d.*)?\." + re.escape(ext), re.I)
    found = [f for f in folder.glob("*") if f.is_file() and same.fullmatch(f.name)] \
        if folder.is_dir() else []
    if not found:
        raise Bad(f"no file {t['file']} in {folder}")
    found.sort(key=lambda f: (f.stat().st_mtime, f.name))
    return found


def headers(raw: list) -> list[str]:
    out: list[str] = []
    for i, h in enumerate(raw, 1):
        name = re.sub(r"\s+", " ", str(h or "")).strip() or f"column_{i}"
        base, n = name, 2
        while name.lower() in {x.lower() for x in out}:
            name, n = f"{base}_{n}", n + 1
        out.append(name)
    return out


def text_of(path: pathlib.Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-16",) if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig",):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("cp1252", errors="replace")      # Excel's "CSV" on Windows


def cell(v):
    if v is None or isinstance(v, str):
        return v if v and v.strip() else None
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, dt.datetime):
        return v.isoformat(sep=" ")
    if isinstance(v, (dt.date, dt.time)):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def file_rows(t: dict, path: pathlib.Path, notes: list[str]):
    """Rows in the order of t["columns"]. Columns are matched by name, not by place."""
    book = None
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError:
            raise Bad("Excel files need: pip install openpyxl") from None
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheet = t.get("detail")
        if sheet and sheet not in book.sheetnames and len(book.sheetnames) > 1:
            raise Bad(f"{path.name} has no sheet {sheet}")
        it = (book[sheet] if sheet in book.sheetnames else book.worksheets[0]).iter_rows(
            values_only=True)
    else:
        it = csv.reader(io.StringIO(text_of(path), newline=""), delimiter=t.get("detail") or ",")
    try:
        head = next((r for r in it if any(str(c or "").strip() for c in r)), None)
        if head is None:
            raise Bad(f"{path.name} is empty")
        names = headers(list(head))
        at = {n.lower(): i for i, n in enumerate(names)}
        gone = [c for c, _ in t["columns"] if c.lower() not in at]
        if gone:
            raise Bad(f"{path.name} has no column {', '.join(gone)}")
        new = [n for n in names if n.lower() not in {c.lower() for c, _ in t["columns"]}
               and not n.startswith("column_")]
        if new:
            notes.append(f"{path.name} has columns the design does not use: {', '.join(new[:10])}")
        order = [at[c.lower()] for c, _ in t["columns"]]
        rows = []
        for r in it:
            if not any(str(c if c is not None else "").strip() for c in r):
                continue
            rows.append([cell(r[i]) if i < len(r) else None for i in order])
            if len(rows) >= CHUNK:
                yield rows
                rows = []
        if rows:
            yield rows
    finally:
        if book:
            book.close()


# ---------------------------------------------------------------- values
def convert(value, kind: str):
    """A source value as the Python value its bronze column takes."""
    if isinstance(value, memoryview):
        value = bytes(value)
    if value is None or (value == "" and kind != "varchar"):
        return None
    if kind in ("int", "bigint", "smallint"):
        number = decimal.Decimal(str(int(value) if isinstance(value, bool) else value).strip())
        if number != number.to_integral_value():
            raise ValueError
        size = {"smallint": 15, "int": 31, "bigint": 63}[kind]
        if not -2 ** size <= number < 2 ** size:
            raise ValueError
        return int(number)
    if kind == "decimal":
        number = decimal.Decimal(str(value).strip())
        if not number.is_finite():
            raise ValueError
        return number
    if kind == "float":
        return float(value)
    if kind == "boolean":
        if isinstance(value, bytes):        # MySQL bit(1)
            value = int.from_bytes(value, "big")
        word = str(value).strip().lower()
        if word not in ("true", "false", "1", "0", "y", "n", "yes", "no", "t", "f"):
            raise ValueError
        return word in ("true", "1", "y", "yes", "t")
    if kind == "date":
        if isinstance(value, dt.datetime):
            return value.date()
        return value if isinstance(value, dt.date) else dt.date.fromisoformat(
            str(value).strip()[:10])
    if kind == "datetime":
        if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
            return dt.datetime(value.year, value.month, value.day)
        when = value if isinstance(value, dt.datetime) else dt.datetime.fromisoformat(
            str(value).strip().replace("Z", "+00:00"))
        return when.astimezone(dt.timezone.utc).replace(tzinfo=None) if when.tzinfo else when
    if kind == "time":
        if isinstance(value, dt.timedelta):
            value = (dt.datetime.min + value).time()
        return value if isinstance(value, dt.time) else dt.time.fromisoformat(str(value).strip())
    if kind == "binary":
        return value if isinstance(value, bytes) else str(value).encode()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return cell(value) if not isinstance(value, str) else value


def converted(t: dict, chunks, misfits: dict[str, int]):
    kinds = [k for _, k in t["columns"]]
    names = [c for c, _ in t["columns"]]
    for rows in chunks:
        for r in rows:
            for i, kind in enumerate(kinds):
                try:
                    r[i] = convert(r[i], kind)
                except (ValueError, ArithmeticError, TypeError, OverflowError):
                    r[i] = None
                    misfits[names[i]] = misfits.get(names[i], 0) + 1
        yield rows


# ---------------------------------------------------------------- writing bronze
class Bronze:
    def __init__(self, cfg: dict):
        self.db = W.Warehouse(cfg)
        self.con, self.sql_server = self.db.con, W.SQL_SERVER
        self.types: dict[str, list[str]] = {}

    def name(self, table: str, schema: str = "bronze") -> str:
        return W.quoted(f"{schema}.{table}")

    def col(self, name: str) -> str:
        return "[" + name.replace("]", "]]") + "]" if self.sql_server else \
            '"' + name.replace('"', '""') + '"'

    def begin(self) -> None:
        if self.sql_server:
            self.con.autocommit = False
        else:
            self.con.execute("BEGIN")

    def end(self, ok: bool) -> None:
        if self.sql_server:
            self.con.commit() if ok else self.con.rollback()
            self.con.autocommit = True
        else:
            self.con.execute("COMMIT" if ok else "ROLLBACK")

    def count(self, table: str) -> int:
        return self.db.rows(f"SELECT COUNT(*) FROM {self.name(table)}")[0][0]

    def insert(self, table: str, columns: list[str], kinds: list[str], rows: list[list]) -> None:
        cols = ", ".join(map(self.col, columns))
        if self.sql_server:
            cur = self.con.cursor()
            cur.fast_executemany = True
            cur.executemany(f"INSERT INTO {self.name(table)} ({cols}) VALUES "
                            f"({', '.join('?' * len(columns))})", rows)
            return
        # DuckDB takes rows one by one very slowly. A file is about a hundred times faster.
        with tempfile.TemporaryDirectory() as folder:
            path = pathlib.Path(folder) / "rows.csv"
            with path.open("w", newline="", encoding="utf-8") as f:
                out = csv.writer(f, quoting=csv.QUOTE_ALL)
                for r in rows:
                    out.writerow(["\\N" if v is None else "~" + (v.hex() if isinstance(v, bytes)
                                                                 else str(v)) for v in r])
            names = [f"c{i}" for i in range(len(columns))]
            values = [f"unhex(substr({c}, 2))" if k == "binary" else f"substr({c}, 2)"
                      for c, k in zip(names, kinds)]
            spec = ", ".join(f"'{c}': 'VARCHAR'" for c in names)
            text = str(path).replace("'", "''")
            self.con.execute(
                f"INSERT INTO {self.name(table)} ({cols}) SELECT {', '.join(values)} FROM "
                f"read_csv('{text}', header = false, columns = {{{spec}}}, nullstr = '\\N', "
                "quote = '\"', escape = '\"', delim = ',', max_line_size = 100000000, "
                "parallel = false)")


def since_value(db: Bronze, t: dict):
    """The newest value in bronze, less the overlap. None: copy everything."""
    newest = db.db.rows(f"SELECT MAX({db.col(t['newest'])}) FROM {db.name(t['bronze'])}")[0][0]
    if newest is None:
        return None
    if isinstance(newest, dt.datetime):
        return newest - dt.timedelta(minutes=t["overlap"])
    return newest - dt.timedelta(days=max(1, -(-t["overlap"] // 1440)))     # rounded up


def write(db: Bronze, t: dict, chunks, run: str, came_from: str, replace: bool,
          misfits: dict[str, int], after=None) -> int:
    """One table, one transaction. replace: bronze is emptied first, but only when the source
    really sent rows."""
    columns, kinds = [c for c, _ in t["columns"]], [k for _, k in t["columns"]]
    stamp = []
    if t.get("stamp"):
        columns = columns + ["dw_run_id", "dw_source_file", "dw_loaded_at"]
        kinds = kinds + ["varchar", "varchar", "datetime"]
        stamp = [run, came_from, W.now()]
    chunks = converted(t, chunks, misfits)
    first = next(chunks, None)
    if first is None and replace and db.count(t["bronze"]):
        raise Bad("the source sent no rows. Bronze was left as it was")
    total = 0
    db.begin()
    try:
        if replace:
            db.db.rows(f"DELETE FROM {db.name(t['bronze'])}")
        elif t.get("newest") and first is not None:     # rows without a date come every run
            db.db.rows(f"DELETE FROM {db.name(t['bronze'])} WHERE {db.col(t['newest'])} IS NULL")
        while first is not None:
            db.insert(t["bronze"], columns, kinds, [r + stamp for r in first] if stamp else first)
            total += len(first)
            first = next(chunks, None)
        if after:
            after()
        db.end(True)
    except BaseException:
        db.end(False)
        raise
    return total


# ---------------------------------------------------------------- did everything arrive?
def source_name(t: dict) -> str:
    e = t["engine"]
    return f"{quoted(e, t['schema'])}.{quoted(e, t['table'])}"


def source_count(con, t: dict, by_key: bool = False) -> int:
    """Rows in the source table, or its different keys."""
    sql = f"SELECT COUNT(*) FROM {source_name(t)}"
    if by_key:
        keys = [quoted(t["engine"], k) for k in t["keys"]]
        sql = (f"SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(keys)} FROM {source_name(t)} "
               f"WHERE {' AND '.join(k + ' IS NOT NULL' for k in keys)}) x")
    cur = con.cursor()
    cur.execute(sql)
    return int(cur.fetchall()[0][0])


def arrived(db: Bronze, t: dict) -> int:
    """How many of the source's rows bronze holds: all of them after a full copy, else its
    different keys (bronze also keeps older copies)."""
    if t["full"] or not t["keys"]:
        return db.count(t["bronze"])
    keys = [db.col(k) for k in t["keys"]]
    return db.db.rows(f"SELECT COUNT(*) FROM (SELECT DISTINCT {', '.join(keys)} FROM "
                      f"{db.name(t['bronze'])} WHERE "
                      f"{' AND '.join(k + ' IS NOT NULL' for k in keys)}) AS x")[0][0]


def save_count(db: Bronze, t: dict, rows: int) -> None:
    """For ops.row_counts, which compares every layer after the load."""
    try:
        table = db.name("source_rows", "ops")
        db.db.rows(f"DELETE FROM {table} WHERE bronze_table = ?", t["bronze"])
        db.db.rows(f"INSERT INTO {table} (bronze_table, source_rows, counted_at) "
                   "VALUES (?, ?, ?)", t["bronze"], rows, W.now())
    except Exception:
        pass            # a warehouse deployed before v0.13 has no such table: deploy adds it


def key_sets(db: Bronze, con, t: dict) -> tuple[set, set, int]:
    """(the source's keys, bronze's keys, source keys that do not fit bronze's type). Only keys
    that are filled in, and never written or shown anywhere."""
    kinds = dict(t["columns"])
    kinds = [kinds[k] for k in t["keys"]]

    def key(row):
        got = [convert(v, k) for v, k in zip(row, kinds)]
        return None if None in got else tuple(bytes(v) if isinstance(v, bytearray) else v
                                              for v in got)
    cols = [quoted(t["engine"], k) for k in t["keys"]]
    cur, there, unfit = con.cursor(), set(), 0
    cur.execute(f"SELECT DISTINCT {', '.join(cols)} FROM {source_name(t)} WHERE "
                + " AND ".join(c + " IS NOT NULL" for c in cols))
    while rows := cur.fetchmany(CHUNK):
        for r in rows:
            try:
                there.add(key(r))
            except (ValueError, ArithmeticError, TypeError, OverflowError):
                unfit += 1
    there.discard(None)
    cols = [db.col(k) for k in t["keys"]]
    here = {key(r) for r in db.db.rows(
        f"SELECT DISTINCT {', '.join(cols)} FROM {db.name(t['bronze'])} WHERE "
        + " AND ".join(c + " IS NOT NULL" for c in cols))}
    return there, here, unfit


def missing(db: Bronze, con, t: dict, counted: int) -> tuple[int, int, int]:
    """(rows that did not arrive, how many of them another copy can bring, rows of the source).
    Asked again before saying so: rows can be deleted while a table is copied, and a source can
    hold a key twice. A table copied by changes keeps rows the source has deleted since, and
    those would hide missing ones in a count, so there the keys are compared."""
    here = arrived(db, t)
    by_key = bool(t["keys"]) and not t["full"]
    if by_key and max(counted, here) <= KEYS_AT_MOST:
        there, have, unfit = key_sets(db, con, t)
        late = len(there - have)
        return late + unfit, late, min(counted, len(there) + unfit)
    if counted > here:
        counted = min(counted, source_count(con, t, by_key=by_key))
    late = max(0, counted - here)
    return late, late, counted


# ---------------------------------------------------------------- the load
def load_file_table(db: Bronze, t: dict, s: dict, run: str, notes: list[str],
                    misfits: dict[str, int]) -> str:
    found = files_of(t, s)
    if t["full"]:
        path = found[-1]
        if len(found) > 1:
            notes.append(f"{len(found)} files match, the newest was used: {path.name}")
        n = write(db, t, file_rows(t, path, notes), run, path.name, True, misfits)
        save_count(db, t, n)
        return f"{n:,} rows from {path.name}"
    log = db.name(FILE_LOG, "ops")
    db.db.rows(f"IF OBJECT_ID(N'ops.{FILE_LOG}') IS NULL CREATE TABLE {log} (bronze_table "
               "VARCHAR(300) NOT NULL, checksum VARCHAR(64) NOT NULL, file_name VARCHAR(400), "
               "loaded_at DATETIME2(6))" if db.sql_server else
               f"CREATE TABLE IF NOT EXISTS {log} (bronze_table VARCHAR, checksum VARCHAR, "
               "file_name VARCHAR, loaded_at TIMESTAMP)")
    done = {r[0] for r in db.db.rows(f"SELECT checksum FROM {log} WHERE bronze_table = ?",
                                     t["bronze"])}
    said = []
    for path in found:
        mark = hashlib.sha256(path.read_bytes()).hexdigest()
        if mark in done:
            continue
        n = write(db, t, file_rows(t, path, notes), run, path.name, False, misfits,
                  after=lambda: db.db.rows(f"INSERT INTO {log} VALUES (?, ?, ?, ?)", t["bronze"],
                                           mark, path.name[:400], W.now()))
        done.add(mark)          # the same file twice in one folder counts once
        said.append(f"{n:,} rows from {path.name}")
    return ", ".join(said) or "nothing new (every file was loaded before)"


def load(cfg: dict, wanted: list[str]) -> int:
    places = cfg.get("source") or {}
    wanted = [w.lower() for w in wanted]
    todo = [t for t in TABLES if not wanted or t["table"].lower() in wanted]
    for name in sorted({t["source"] for t in todo if t["source"] not in places}):
        W.say(f"  {name}: no [source.{name}] in the settings file, so its tables are not copied. "
              "You fill them yourself.")
    todo = [t for t in todo if t["source"] in places]
    if not todo:
        return 0
    db, run, failed = Bronze(cfg), str(uuid.uuid4()), []
    open_: dict = {}
    for t in todo:
        label, notes, misfits = f"{t['source']}.{t['table']}", [], {}
        try:
            s = places[t["source"]]
            if t["engine"] == "file":
                said = load_file_table(db, t, s, run, notes, misfits)
            else:
                if t["source"] not in open_:
                    open_[t["source"]] = None       # a source that is down is tried once
                    open_[t["source"]] = connect(t["engine"], s, t["source"])
                con = open_[t["source"]]
                if con is None:
                    raise Bad("the source could not be opened")
                since = since_value(db, t) if t.get("newest") and not t["full"] else None
                counted = source_count(con, t) if t["count"] else None
                n = write(db, t, database_rows(con, t, since), run, label, since is None, misfits)
                if since is not None and not n and not (counted or source_count(con, t)):
                    notes.append("the source has no rows at all. Bronze was left as it was: "
                                 "check the source if you did not expect that")
                if counted is not None:
                    gone, late, counted = missing(db, con, t, counted)
                    if late and since is not None:
                        # They changed without a newer date, or were saved late. Copy the whole
                        # table once more on top of what bronze has: silver drops the repeats.
                        notes.append(f"{late:,} rows of the source were never copied, because "
                                     f"their {t['newest']} was older than the last load. The "
                                     "whole table was copied again")
                        again: dict[str, int] = {}
                        write(db, t, database_rows(con, t, None), run, label, False, again)
                        gone, late, counted = missing(db, con, t, counted)
                    if gone:
                        notes.append(f"{gone:,} of {counted:,} rows in the source did not arrive")
                    save_count(db, t, counted)
                said = f"{n:,} rows" + (f" changed since {since:%Y-%m-%d %H:%M}"
                                        if since is not None else "")
            W.say(f"  {label}: {said}")
            for column, n in misfits.items():
                W.say(f"    ! {column}: {n:,} value(s) do not fit its type and were left empty")
            for n in dict.fromkeys(notes):
                W.say(f"    ! {n}")
        except Exception as error:      # one table failing must not stop the others
            text = str(error) if isinstance(error, (Bad, W.Problem)) else \
                f"{type(error).__name__}: {str(error)[:400]}"
            W.say(f"  FAILED {label}: {text}")
            failed.append(label)
            con = open_.get(t["source"])
            try:
                if con is not None and t["engine"] == "postgres":
                    con.rollback()
            except Exception:
                pass
    if failed:
        W.say(f"FAILED: {', '.join(failed)}")
    return 1 if failed else 0


def check(cfg: dict) -> int:
    """Can every table be read, with the columns the design needs? Copies nothing."""
    places, bad, open_ = cfg.get("source") or {}, 0, {}
    for t in TABLES:
        if t["source"] not in places:
            continue
        label = f"{t['source']}.{t['table']}"
        try:
            s = places[t["source"]]
            if t["engine"] == "file":
                path = files_of(t, s)[-1]
                next(file_rows(t, path, []), None)
                W.say(f"  ok       {label}: {path.name}")
                continue
            if t["source"] not in open_:
                open_[t["source"]] = None
                open_[t["source"]] = connect(t["engine"], s, t["source"])
            if open_[t["source"]] is None:
                raise Bad("the source could not be opened")
            cur = open_[t["source"]].cursor()
            cur.execute(query(t, None)[0] + " WHERE 1 = 0")
            cur.fetchall()
            W.say(f"  ok       {label}")
        except Exception as error:
            bad += 1
            W.say(f"  PROBLEM  {label}: " + (str(error) if isinstance(error, (Bad, W.Problem))
                                            else f"{type(error).__name__}: {str(error)[:300]}"))
            con = open_.get(t["source"])
            if con is not None and t["engine"] == "postgres":
                con.rollback()
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Copy source tables and files into bronze")
    ap.add_argument("--env", default=os.environ.get("DW_ENV", ""))
    ap.add_argument("--check", action="store_true", help="look, copy nothing")
    ap.add_argument("tables", nargs="*", help="only these tables")
    args = ap.parse_args(argv)
    try:
        if not re.fullmatch(r"[a-z0-9_-]+", args.env):
            raise Bad("Say which environment: --env dev")
        cfg = W.read_settings(args.env)
        return check(cfg) if args.check else load(cfg, args.tables)
    except Exception as error:
        W.say(f"FAILED: {error if isinstance(error, (Bad, W.Problem)) else type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
