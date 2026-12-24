"""Better column types, worked out from the values themselves.

Sources often store everything as text: dates in varchar(255), numbers in nvarchar(max).
This module looks at the values (sample rows, a whole data file, or a read-only scan of the
source table) and suggests a tighter type. A suggestion never touches the source or bronze:
bronze lands the source's own type, and silver converts.

Rules that keep it safe:
- A code with a leading zero (00123) stays text, or the zero would be lost.
- Blank text is "no value", not a zero and not 1900-01-01.
- Only unambiguous dates (2026-03-04) are offered; 03/04/2026 is reported, not guessed.
- Columns that join to each other get the same kind of type, or the join would break.
- A suggestion from sample rows says so: the rows not seen may not fit.

Only counts leave this module, never values.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Optional

from pydantic import BaseModel, Field

from .design import canonical
from .ingest.db_metadata import ConnectionRequest, SourceKind, _connect
from .models import Schema, Table
from .naming import standardize

TEXT = {"varchar", "nvarchar", "char", "nchar", "text", "ntext", "string", "character varying",
        "character", "bpchar", "clob"}
STAMP = ("datetime", "smalldatetime", "timestamp")
INT_SIZES = (("smallint", 32767), ("int", 2147483647), ("bigint", 9223372036854775807))
FLAG = re.compile(r"(^(is|has|can|was|allow|allows)_|(^|_)flag(_|$)|_(ind|indicator|yn)$|"
                  r"^(active|enabled|deleted|locked|void|voided|taxable)$)")
NOT_A_NUMBER = re.compile(r"(^|_)(zip|postal|phone|fax|mobile|sku|upc|ean|gtin|ssn|ein|vin|npi|"
                          r"isbn|account|routing|barcode)(_|$)")
BUCKETS = (50, 100, 255, 500, 1000, 2000, 4000)      # never tiny: next month's value may be longer

_INT = re.compile(r"-?\d{1,19}")
_ZERO = re.compile(r"-?0\d+(\.\d+)?")
_DEC = re.compile(r"-?\d{1,28}(\.\d{1,10})?")
_DATE = re.compile(r"\d{4}-\d\d-\d\d")
_STAMP = re.compile(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d(\.\d{1,7})?)?")
_TIME = re.compile(r"\d\d:\d\d(:\d\d(\.\d{1,7})?)?")
_SLASH = re.compile(r"\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}.*")


class Stats(BaseModel):
    """Counts for one column. `filled` leaves out NULL and blank text."""
    rows: int = 0
    filled: int = 0
    max_len: int = 0
    ints: int = 0
    medium: int = 0         # integers that fit int
    zeros: int = 0          # leading zeros
    decimals: int = 0
    whole: int = 0          # most digits before the point
    scale: int = 0          # most digits after the point
    dates: int = 0
    stamps: int = 0
    times: int = 0
    slashes: int = 0        # 03/04/2026: day or month first?
    bits: int = 0           # 0 / 1
    words: int = 0          # true / false
    wide: int = 0           # characters outside plain ASCII
    midnight: int = 0       # datetime columns: no time of day


class TypeSuggestion(BaseModel):
    table: str                      # source.schema.table, as in the schema
    column: str
    current: str
    suggested: str
    why: str
    rows: int = 0                   # rows looked at
    complete: bool = False          # every row was seen (whole file or full scan)
    convert: bool = True            # False: same kind, only shorter


class TypeReport(BaseModel):
    suggestions: list[TypeSuggestion] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


def base_of(data_type: str) -> str:
    return data_type.lower().split("(")[0].strip()


def is_text(data_type: str) -> bool:
    return base_of(data_type) in TEXT


# ---------------------------------------------------------------- counting
def _real_date(v: str) -> bool:
    import datetime as dt
    try:
        dt.date.fromisoformat(v[:10])
        if len(v) > 10:
            dt.time.fromisoformat(v[11:][:15])
        return True
    except ValueError:
        return False


def _real_time(v: str) -> bool:
    import datetime as dt
    try:
        dt.time.fromisoformat(v[:15])
        return True
    except ValueError:
        return False


def count_values(values: Iterable[Any], stamp: bool = False) -> Stats:
    s = Stats()
    for raw in values:
        s.rows += 1
        if raw is None:
            continue
        v = str(raw).strip()
        if not v:
            continue
        s.filled += 1
        s.max_len = max(s.max_len, len(v))
        if stamp:
            s.midnight += bool(re.fullmatch(r"\d{4}-\d\d-\d\d([ T]00:00(:00(\.0+)?)?)?", v))
            continue
        if _INT.fullmatch(v) and abs(int(v)) <= INT_SIZES[2][1]:
            s.ints += 1
            s.medium += abs(int(v)) <= INT_SIZES[1][1]
            s.bits += v in ("0", "1")
        s.zeros += bool(_ZERO.fullmatch(v))
        if _DEC.fullmatch(v):
            s.decimals += 1
            whole, _, frac = v.lstrip("-").partition(".")
            s.whole, s.scale = max(s.whole, len(whole)), max(s.scale, len(frac))
        s.dates += bool(_DATE.fullmatch(v)) and _real_date(v)
        s.stamps += bool(_STAMP.fullmatch(v)) and _real_date(v)
        s.times += bool(_TIME.fullmatch(v)) and _real_time(v)
        s.slashes += bool(_SLASH.fullmatch(v))
        s.words += v.lower() in ("true", "false")
        s.wide += not v.isascii()
    return s


# ---------------------------------------------------------------- deciding
def _bucket(n: int) -> Optional[int]:
    need = -(-n * 3 // 2)                   # half as much again
    return next((b for b in BUCKETS if need <= b), None)


def decide(column: str, data_type: str, s: Stats, joins: bool = False,
           complete: bool = False) -> tuple[Optional[str], str]:
    """(suggested type or None, why). `joins`: the column is a key or points at one."""
    n, name = s.filled, standardize(column)
    if n == 0:
        return None, ""
    if base_of(data_type).startswith(STAMP):
        if n == s.midnight:
            return "date", "no value has a time of day"
        return None, ""
    if not is_text(data_type):
        return None, ""
    if s.words == n:
        return "bit", "only true and false"
    if s.bits == n and FLAG.search(name) and not joins:
        return "bit", "only 0 and 1, and the name reads as a flag"
    if s.zeros == 0:
        if s.ints == n:
            if NOT_A_NUMBER.search(name) and not joins:
                return _shorter(data_type, s, complete, "digits only, but it reads as a code "
                                "(phone, zip, account), so it stays text")
            size = "int" if s.medium == n else "bigint"       # never smallint: leave room to grow
            return size, "every value is a whole number"
        if s.decimals == n:
            scale = next(x for x in (2, 4, 6, 10) if s.scale <= x)
            precision = 18 if s.whole + scale <= 18 else 28 if s.whole + scale <= 28 else 38
            return f"decimal({precision},{scale})", \
                f"every value is a number, up to {s.scale} decimal places"
    if s.dates == n:
        return "date", "every value is a date (yyyy-mm-dd)"
    if s.dates + s.stamps == n:
        return "datetime2", "every value is a date and time"
    if s.times == n:
        return "time", "every value is a time of day"
    return _shorter(data_type, s, complete,
                    "has codes with leading zeros, so it stays text" if s.zeros and
                    s.ints == n else "")


def _shorter(data_type: str, s: Stats, complete: bool, note: str) -> tuple[Optional[str], str]:
    """A smaller text type, only when every row was seen: a sample cannot prove a length."""
    ct = canonical(data_type)
    size = _bucket(s.max_len)
    if not complete or size is None or (ct.length is not None and ct.length <= size):
        return None, note
    kind = "nvarchar" if ct.unicode and s.wide else "varchar"
    return f"{kind}({size})", (note + "; " if note else "") + \
        f"longest value is {s.max_len} characters" + \
        ("" if kind == "nvarchar" or not ct.unicode else ", all plain characters")


def _family(t: Optional[str], current: str) -> str:
    base = base_of(t or current)
    if base in ("smallint", "int", "bigint"):
        return "int"
    if base in ("decimal", "numeric"):
        return "decimal"
    return "text" if base in TEXT else base


def _groups(schema: Schema) -> tuple[list[set[tuple[str, str]]], set[tuple[str, str]]]:
    """Columns that join to each other, and every column that is a key or points at one."""
    from .suggest import suggest
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x
    keys = {t.full_name.lower(): t for t in schema.tables}
    linked: set[tuple[str, str]] = set()
    for t in schema.tables:
        linked |= {(t.full_name.lower(), c.name) for c in t.columns if c.is_primary_key}
    for sg in suggest(schema).tables:
        for dl in sg.dimension_links:
            ref = keys.get((dl.dimension_key or "").lower())
            if ref is None:
                continue
            col = dl.dim_column or (ref.primary_key[0].name if len(ref.primary_key) == 1 else None)
            if col:
                a, b = (sg.key.lower(), dl.column), (ref.full_name.lower(), col)
                parent[find(a)] = find(b)
                linked |= {a, b}
    out: dict[tuple[str, str], set] = {}
    for x in list(parent):
        out.setdefault(find(x), set()).add(x)
    return [g for g in out.values() if len(g) > 1], linked


def suggest_types(schema: Schema, stats: dict[str, dict[str, Stats]],
                  complete: bool = False) -> TypeReport:
    """`stats`: table key (lowercase) -> column -> counts."""
    report = TypeReport()
    groups, linked = _groups(schema)
    picks: dict[tuple[str, str], tuple[Optional[str], str]] = {}
    info: dict[tuple[str, str], tuple[Table, str]] = {}
    unclear, blank = [], []
    for t in schema.tables:
        key = t.full_name.lower()
        cols = {k.lower(): v for k, v in stats.get(key, {}).items()}
        for c in t.columns:
            info[(key, c.name)] = (t, c.data_type)
            s = cols.get(c.name.lower())
            if s is None:
                continue
            picks[(key, c.name)] = decide(c.name, c.data_type, s, (key, c.name) in linked,
                                          complete)
            if is_text(c.data_type) and s.filled and s.slashes == s.filled:
                unclear.append(f"{t.name}.{c.name}")
            if s.rows and not s.filled:
                blank.append(f"{t.name}.{c.name}")
    # A join only works when both sides are the same kind.
    for g in groups:
        kinds = {_family(picks.get(m, (None, ""))[0], info[m][1]) for m in g if m in info}
        changed = [m for m in g if picks.get(m, (None, ""))[0]]
        if len(kinds) > 1 and changed:
            for m in changed:
                if _family(picks[m][0], info[m][1]) != "text":
                    picks[m] = (None, "")
            names = ", ".join(sorted(f"{info[m][0].name}.{m[1]}" for m in g if m in info))
            report.notes.append(f"Left as they are, because the columns they join to are a "
                                f"different kind or have no rows here: {names}")
        elif kinds == {"int"}:
            order = [x for x, _ in INT_SIZES]
            top = max((base_of(picks.get(m, (None, ""))[0] or info[m][1]) for m in g
                       if m in info), key=lambda b: order.index(b) if b in order else 1)
            for m in changed:
                picks[m] = (top, picks[m][1])
    for (key, col), (new, why) in picks.items():
        t, current = info[(key, col)]
        if new and canonical(new) != canonical(current):
            s = next(v for k, v in stats[key].items() if k.lower() == col.lower())
            report.suggestions.append(TypeSuggestion(
                table=t.full_name, column=col, current=current, suggested=new, why=why,
                rows=s.rows, complete=complete,
                convert=canonical(new).base != canonical(current).base))
    if unclear:
        report.notes.append("Dates written day/month or month/day cannot be told apart safely: "
                            + ", ".join(unclear[:10]) + ". They stay text; tell the source to "
                            "send yyyy-mm-dd, or pick the type yourself")
    if blank:
        report.notes.append("No values to judge by: " + ", ".join(blank[:10])
                            + (f" and {len(blank) - 10} more" if len(blank) > 10 else ""))
    return report


def from_samples(schema: Schema, samples: dict, complete: bool = False) -> TypeReport:
    """`samples`: table key (lowercase) -> SampleTable."""
    stats: dict[str, dict[str, Stats]] = {}
    for t in schema.tables:
        tab = samples.get(t.full_name.lower())
        if tab is None:
            continue
        types = {c.name.lower(): base_of(c.data_type) for c in t.columns}
        stats[t.full_name.lower()] = {
            c: count_values((r[i] for r in tab.rows), types.get(c.lower(), "").startswith(STAMP))
            for i, c in enumerate(tab.columns)}
    return suggest_types(schema, stats, complete)


# ---------------------------------------------------------------- full scan (read only)
def _counts_sql(kind: SourceKind, col: str, stamp: bool) -> list[str]:
    """Aggregates for one column, in the order of FIELDS. Nothing but counts comes back."""
    ms = kind in (SourceKind.SQLSERVER, SourceKind.FABRIC)
    if ms:
        c = "[" + col.replace("]", "]]") + "]"
        v = f"LTRIM(RTRIM(CAST({c} AS NVARCHAR(MAX))))" if kind == SourceKind.SQLSERVER else \
            f"LTRIM(RTRIM(CAST({c} AS VARCHAR(8000))))"
    else:
        c = '"' + col.replace('"', '""') + '"'
        v = f"TRIM(CAST({c} AS VARCHAR))"

    def n(cond: str) -> str:
        return f"SUM(CASE WHEN {cond} THEN 1 ELSE 0 END)"
    out = [n(f"{v} <> ''")]
    if stamp:
        whole = f"CAST({c} AS TIME) = '00:00:00'"
        return out + [n(whole)]
    d = "[0-9]"
    ymd = f"{d}{d}{d}{d}-{d}{d}-{d}{d}"
    if ms:
        digits = f"({v} <> '' AND {v} NOT LIKE '%[^0-9-]%' AND {v} NOT LIKE '_%-%')"
        big = f"TRY_CAST({v} AS BIGINT)"
        num = (f"({v} <> '' AND {v} NOT LIKE '%[^0-9.-]%' AND {v} NOT LIKE '_%-%' AND {v} NOT "
               f"LIKE '%.%.%' AND {v} NOT LIKE '.%' AND {v} NOT LIKE '-.%' AND {v} NOT LIKE '%.' "
               f"AND TRY_CAST({v} AS DECIMAL(38,10)) IS NOT NULL)")
        dot = f"CHARINDEX('.', {v})"
        frac = f"CASE WHEN {num} AND {dot} > 0 THEN LEN({v}) - {dot} ELSE 0 END"
        lead = f"CASE WHEN {num} THEN CASE WHEN {dot} > 0 THEN {dot} - 1 ELSE LEN({v}) END ELSE 0 END"
        return out + [
            f"MAX(LEN({v}))",
            n(f"{digits} AND {big} IS NOT NULL"),
            n(f"{digits} AND TRY_CAST({v} AS INT) IS NOT NULL"),
            n(f"{num} AND ({v} LIKE '0{d}%' OR {v} LIKE '-0{d}%')"), n(num),
            f"MAX({lead})", f"MAX({frac})",
            n(f"{v} LIKE '{ymd}' AND TRY_CONVERT(DATE, {v}, 23) IS NOT NULL"),
            n(f"({v} LIKE '{ymd} {d}{d}:{d}{d}%' OR {v} LIKE '{ymd}T{d}{d}:{d}{d}%') AND "
              f"{v} NOT LIKE '%[^0-9T:. -]%' AND {v} NOT LIKE '____-__-__%-%' AND "
              f"TRY_CAST({v} AS DATETIME2) IS NOT NULL"),
            n(f"{v} LIKE '{d}{d}:{d}{d}%' AND {v} NOT LIKE '%[^0-9:.]%' AND "
              f"TRY_CAST({v} AS TIME) IS NOT NULL"),
            n(f"{v} LIKE '%{d}/%{d}/%{d}%' OR {v} LIKE '{d}{d}-{d}{d}-{d}{d}%'"),
            n(f"{v} IN ('0', '1')"), n(f"LOWER({v}) IN ('true', 'false')"),
            n(f"{v} COLLATE Latin1_General_BIN2 LIKE N'%[^ -~]%' COLLATE Latin1_General_BIN2"
              if kind == SourceKind.SQLSERVER else f"DATALENGTH({v}) > LEN({v})")]

    def rx(p: str) -> str:
        return f"{v} ~ '^({p})$'" if kind == SourceKind.POSTGRES else \
            f"REGEXP_FULL_MATCH({v}, '{p}')"
    size = f"CASE WHEN {rx('-?[0-9]{1,18}')} THEN ABS(CAST({v} AS BIGINT)) END"
    dec = "-?[0-9]{1,28}([.][0-9]{1,10})?"
    part = (lambda i: f"SPLIT_PART(REPLACE({v}, '-', ''), '.', {i})")
    day = "[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    tod = "([01][0-9]|2[0-3]):[0-5][0-9](:[0-5][0-9]([.][0-9]{1,7})?)?"
    return out + [
        f"MAX(LENGTH({v}))", n(rx("-?[0-9]{1,18}")),
        n(f"({size}) <= 2147483647"), n(rx("-?0[0-9]+([.][0-9]+)?")), n(rx(dec)),
        f"MAX(CASE WHEN {rx(dec)} THEN LENGTH({part(1)}) ELSE 0 END)",
        f"MAX(CASE WHEN {rx(dec)} THEN LENGTH({part(2)}) ELSE 0 END)",
        n(rx(day)), n(rx(f"{day}[ T]{tod}")), n(rx(tod)),
        n(rx("[0-9]{1,2}[/.-][0-9]{1,2}[/.-][0-9]{2,4}.*")), n(f"{v} IN ('0', '1')"),
        n(f"LOWER({v}) IN ('true', 'false')"),
        n(f"OCTET_LENGTH({v}) > LENGTH({v})" if kind == SourceKind.POSTGRES
          else f"STRLEN({v}) > LENGTH({v})")]


FIELDS = ["filled", "max_len", "ints", "medium", "zeros", "decimals", "whole", "scale",
          "dates", "stamps", "times", "slashes", "bits", "words", "wide"]


def scan_sql(kind: SourceKind, schema: str, table: str, cols: list[tuple[str, bool]]) -> str:
    """One pass over the table for `cols`: (name, is a datetime column)."""
    items = ["COUNT(*)"] + [x for c, stamp in cols for x in _counts_sql(kind, c, stamp)]
    if kind in (SourceKind.SQLSERVER, SourceKind.FABRIC):
        full = ".".join("[" + x.replace("]", "]]") + "]" for x in (schema, table))
    else:
        full = ".".join('"' + x.replace('"', '""') + '"' for x in (schema, table))
    body = ",\n  ".join(f"{x} AS a{i}" for i, x in enumerate(items))
    return f"SELECT\n  {body}\nFROM {full}"


def scan(req: ConnectionRequest, schema: Schema, connection: Any = None,
         per_query: int = 12) -> TypeReport:
    """Read every row of this source's tables, SELECT only, and return suggestions."""
    if req.kind not in (SourceKind.SQLSERVER, SourceKind.FABRIC, SourceKind.POSTGRES,
                        SourceKind.DUCKDB):
        raise ValueError(f"A full scan is not offered for {req.kind.value}: "
                         "check 1,000 rows instead")
    own = connection is None
    if own and req.kind in (SourceKind.SQLSERVER, SourceKind.FABRIC):
        import pyodbc
        from .ingest.db_metadata import odbc_connection_string
        connection = pyodbc.connect(odbc_connection_string(req) + "ApplicationIntent=ReadOnly;",
                                    timeout=30, readonly=True)
    elif own:
        connection = _connect(req)
        if req.kind == SourceKind.POSTGRES:
            connection.read_only = True
    stats: dict[str, dict[str, Stats]] = {}
    skipped: list[str] = []
    mine = [t for t in schema.tables if t.source == req.source_name]
    try:
        for t in mine:
            todo = [(c.name, not is_text(c.data_type)) for c in t.columns
                    if is_text(c.data_type) or base_of(c.data_type).startswith(STAMP)]
            got: dict[str, Stats] = {}
            try:
                for i in range(0, len(todo), per_query):
                    batch = todo[i:i + per_query]
                    cur = connection.cursor()
                    cur.execute(scan_sql(req.kind, t.schema_name, t.name, batch))
                    row = [int(x or 0) for x in cur.fetchone()]
                    at = 1
                    for name, stamp in batch:
                        names = ["filled", "midnight"] if stamp else FIELDS
                        got[name] = Stats(rows=row[0], **dict(zip(names, row[at:at + len(names)])))
                        at += len(names)
            except Exception as e:          # one unreadable table must not lose the others
                skipped.append(f"{t.name} ({type(e).__name__})")
                if req.kind == SourceKind.POSTGRES:
                    connection.rollback()
                continue
            stats[t.full_name.lower()] = got
    finally:
        if own:
            connection.close()
    report = suggest_types(schema, stats, complete=True)
    if skipped:
        report.notes.append("Could not scan: " + ", ".join(skipped))
    return report
