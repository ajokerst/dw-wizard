"""Resolve a Project into a concrete warehouse design.

Bronze: one landing table per source table, original column names.
Silver: one view per bronze table, standardized names, business rules applied.
Gold:   dimensions (with SCD columns), facts, bridges, and dim_date.

Every generator (DDL, loads, DQ, dbt, pipeline, design doc) reads this
structure, so they always agree with each other.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from typing import Optional

from .config import settings
from .models import HeaderLine, TableKind
from .naming import STANDARDS, lint_column, standardize
from .project import Project
from .suggest import AUDIT_COLUMNS, measure_additivity, resolve_ref

TARGETS = ("tsql", "fabric", "spark", "duckdb")
DEFAULT_KEY_STRATEGY = {"tsql": "identity", "fabric": "identity", "spark": "hash",
                        "duckdb": "identity"}
KEY_STRATEGIES = {
    "tsql": {"identity": "BIGINT IDENTITY(1,1)",
             "hash": "64-bit hash of the natural key (HASHBYTES SHA2_256)"},
    "fabric": {"identity": "BIGINT IDENTITY (no seed or increment; values not sequential)",
               "hash": "64-bit hash of the natural key (HASHBYTES SHA2_256)"},
    "spark": {"hash": "64-bit hash of the natural key (xxhash64)"},
    "duckdb": {"identity": "Sequence (nextval)", "hash": "64-bit hash of the natural key"},
}


# ---------------------------------------------------------------- types
@dataclass(frozen=True)
class CType:
    base: str                       # int bigint smallint boolean decimal float date
    length: Optional[int] = None    # datetime time varchar ; length None = max
    precision: Optional[int] = None
    scale: Optional[int] = None
    unicode: bool = False

    def __str__(self) -> str:
        if self.base == "binary":
            return f"binary({self.length or 'max'})"
        if self.base == "varchar":
            return f"{'n' if self.unicode else ''}varchar({self.length or 'max'})"
        if self.base == "decimal":
            return f"decimal({self.precision},{self.scale})"
        return self.base

    @property
    def is_numeric(self) -> bool:
        return self.base in ("int", "bigint", "smallint", "decimal", "float")

    @property
    def is_temporal(self) -> bool:
        return self.base in ("date", "datetime")


_PARAMS = re.compile(r"\(([^)]*)\)")


def canonical(source_type: str) -> CType:
    t = source_type.strip().lower()
    params = [p.strip() for p in (_PARAMS.search(t).group(1).split(",")
                                  if _PARAMS.search(t) else []) if p.strip()]
    base = " ".join(_PARAMS.sub("", t).split())
    cfg = settings()["types"]
    if "unsigned" in base.split():      # MySQL / MariaDB: needs the next size up
        base = " ".join(w for w in base.split() if w not in ("unsigned", "zerofill"))
        if base == "bigint":
            return CType("decimal", precision=20, scale=0)
        base = {"tinyint": "smallint", "smallint": "int", "mediumint": "int", "int": "bigint",
                "integer": "bigint"}.get(base, base)
    if base == "tinyint" and params == ["1"]:       # MySQL's true / false
        return CType("boolean")
    if base in ("int", "integer", "int4", "mediumint", "year"):
        return CType("int")
    if base in ("bigint", "int8", "long"):
        return CType("bigint")
    if base in ("smallint", "int2", "tinyint", "byte", "short"):
        return CType("smallint")
    if base in ("bit", "boolean", "bool"):
        return CType("boolean")
    if base in ("decimal", "numeric", "number", "dec"):
        if params and params[0].isdigit():
            return CType("decimal", precision=min(int(params[0]), 38),
                         scale=int(params[1]) if len(params) > 1 and params[1].isdigit() else 0)
        return CType("decimal", precision=cfg["decimal_precision"], scale=cfg["decimal_scale"])
    if base == "money":
        return CType("decimal", precision=19, scale=4)
    if base == "smallmoney":
        return CType("decimal", precision=10, scale=4)
    if base in ("float", "double", "real", "double precision", "float8", "float4",
                "binary_float", "binary_double"):
        return CType("float")
    if base == "date":
        return CType("date")
    if base.startswith(("datetime", "smalldatetime", "timestamp")):
        return CType("datetime")
    if base.startswith("time"):
        return CType("time")
    if base in ("varbinary", "binary", "image", "blob", "bytea", "rowversion", "raw",
                "tinyblob", "mediumblob", "longblob"):
        size = int(params[0]) if params and params[0].isdigit() and int(params[0]) <= 8000 \
            else None
        return CType("binary", length=size if base != "image" else None)
    if base in ("geography", "geometry", "hierarchyid", "sql_variant"):
        return CType("varchar", length=None)        # land as text (WKT for spatial)
    if base in ("uniqueidentifier", "uuid"):
        return CType("varchar", length=36)
    if base in ("text", "ntext", "string", "json", "jsonb", "xml", "clob", "nclob", "tinytext",
                "mediumtext", "longtext", "variant", "object", "array", "xmltype"):
        return CType("varchar", length=None, unicode=base == "ntext")
    if base in ("varchar", "nvarchar", "char", "nchar", "character varying", "character",
                "bpchar", "varchar2", "nvarchar2"):
        length = int(params[0]) if params and params[0].isdigit() else \
            None if params and params[0] == "max" else cfg["varchar_length"]
        return CType("varchar", length=length, unicode=base.startswith("n"))
    return CType("varchar", length=cfg["varchar_length"])


def render_type(ct: CType, target: str) -> str:
    b = ct.base
    if target in ("tsql", "fabric"):
        simple = {"int": "INT", "bigint": "BIGINT", "smallint": "SMALLINT", "boolean": "BIT",
                  "float": "FLOAT", "date": "DATE", "datetime": "DATETIME2(6)",
                  "time": "TIME(6)"}
        if b in simple:
            return simple[b]
        if b == "decimal":
            return f"DECIMAL({ct.precision},{ct.scale})"
        if b == "binary":
            return f"VARBINARY({ct.length or 'MAX'})"
        size = ct.length if ct.length else ("MAX" if target == "tsql" or not ct.length else "8000")
        return f"{'N' if ct.unicode and target == 'tsql' else ''}VARCHAR({size})"
    if target == "spark":
        simple = {"int": "INT", "bigint": "BIGINT", "smallint": "SMALLINT",
                  "boolean": "BOOLEAN", "float": "DOUBLE", "date": "DATE",
                  "datetime": "TIMESTAMP", "time": "STRING", "varchar": "STRING",
                  "binary": "BINARY"}
        return simple.get(b) or f"DECIMAL({ct.precision},{ct.scale})"
    simple = {"int": "INTEGER", "bigint": "BIGINT", "smallint": "SMALLINT",
              "boolean": "BOOLEAN", "float": "DOUBLE", "date": "DATE",
              "datetime": "TIMESTAMP", "time": "TIME", "varchar": "VARCHAR",
              "binary": "BLOB"}
    return simple.get(b) or f"DECIMAL({ct.precision},{ct.scale})"


def _converts(source_type: str, data_type: str) -> bool:
    """Does silver have to cast? A shorter text type does not: cutting a value short would
    hide it, while a gold column that is too small fails the load out loud."""
    a, b = canonical(source_type), canonical(data_type)
    return a.base != b.base or (b.base == "decimal" and a != b)


# ---------------------------------------------------------------- structures
@dataclass
class SCol:
    name: str
    ctype: CType
    nullable: bool = True
    bronze: Optional[str] = None        # source column; None for derived columns
    rule_id: Optional[str] = None
    fold: Optional[tuple[str, str]] = None   # copied from a lookup: (join alias, its column)
    expr: Optional[str] = None          # derived from another column: SQL with {b} for it
    expr_of: Optional[str] = None       # the bronze column {b} stands for
    secret: bool = False                # encrypted: silver and gold hold a code, not the value
    match: Optional["Match"] = None     # the ID that recognizes a record across sources

    @property
    def meanings(self) -> set[str]:
        """The column's name in full words, by its standard name and by its source name.
        Rules about meaning read these, so they work under every naming standard."""
        return {self.name, standardize(self.name)} | \
            ({standardize(self.bronze)} if self.bronze else set())

    @property
    def is_audit(self) -> bool:
        return bool(self.meanings & AUDIT_COLUMNS)


@dataclass
class Match:
    """How one source's record gets the ID it shares with the same record in another source."""
    parts: list[str]                    # source columns; all filled: their values are the ID
    key: str                            # its own key column, for a record with an empty part
    source: str
    ignore_punctuation: bool = False
    hashed: bool = False                # personal data: a number instead of the value


@dataclass
class Member:
    """One source's silver view inside a shared table."""
    view: str
    key: str                            # its own key column
    picks: dict[str, str]               # column of the shared view -> column of this view
    newest: Optional[str] = None


@dataclass
class STable:
    key: str
    source: str
    schema_name: str
    table: str
    bronze_name: str
    name: str                           # silver view name
    columns: list[SCol]
    bronze_columns: list[tuple[str, CType, bool]]   # (name, type, nullable)
    natural_key: list[str]              # silver column names
    dedupe: bool = False
    # Lookups folded in: (alias, lookup silver view, this view's column, lookup key column)
    folds: list[tuple[str, str, str, str]] = field(default_factory=list)
    order_by: Optional[str] = None      # silver column telling which duplicate is newest
    extract: str = "changes"            # full | changes (what a load leaves in bronze)
    casts: dict[str, CType] = field(default_factory=dict)   # bronze column -> type silver gives it
    rule_abbr: Optional[dict[str, str]] = None      # abbreviations to spell out in rule outputs
    # Tables with a filter rule: the silver SELECT without the filters (every bronze row), so
    # the loads can tell "filtered out" from "not there". DuckDB syntax.
    unfiltered: Optional[str] = None
    members: list[Member] = field(default_factory=list)     # a shared table (Design.shared)
    plain: dict[str, CType] = field(default_factory=dict)   # its types before they read as text

    def col(self, name: str) -> Optional[SCol]:
        return next((c for c in self.columns if c.name == name), None)


@dataclass
class GCol:
    name: str
    ctype: CType
    role: str           # sk nk attribute key date_key measure degenerate scd_from scd_to
    nullable: bool = True   # scd_current previous current
    silver: Optional[str] = None
    src: str = "s"          # facts: alias the column is read from ("h" header, "l" summed lines)
    expr: Optional[str] = None  # facts: calculated column (lag days, snapshot date)


@dataclass
class Link:
    silver_col: str
    key_col: str                # column in this gold table
    dim: str                    # gold dim name
    dim_sk: str
    dim_nk: str
    dim_history: bool           # dim keeps Type 2 rows: join as-of a date
    role: Optional[str] = None
    unknown_value: str = "-1"
    pairs: list[tuple[str, str]] = field(default_factory=list)   # (fact silver col, dim nk col)
    unknown_values: list[str] = field(default_factory=list)      # unknown literal per dim nk col
    src: str = "s"                      # alias the fact columns come from ("h": the header)
    src_silver: Optional[str] = None    # silver view behind that alias
    # "As of load" key: an update keeps it while the row still points at the same member.
    # Names the key column whose member decides (its own, or a mini-dimension's base).
    sticky: Optional[str] = None
    # A shared dimension is found through the source's own table: fact column -> its key there.
    own_col: Optional[str] = None
    own_view: Optional[str] = None
    own_key: Optional[str] = None


@dataclass
class Join:
    """Extra silver view a fact reads: its header ("h") or its summed lines ("l")."""
    alias: str
    silver: str
    on: list[tuple[str, str]]                       # (column in the joined view, column in "s")
    sums: list[tuple[str, str]] = field(default_factory=list)   # (line column, output name)
    count_as: Optional[str] = None                  # output name for the line count
    maxes: list[str] = field(default_factory=list)  # grouped columns taken with MAX
    src: str = "s"                                  # alias the "on" columns come from
    widen: list[str] = field(default_factory=list)  # integer line columns summed as BIGINT


@dataclass
class GTable:
    key: str
    kind: str                   # dimension lookup fact bridge
    name: str
    silver: str
    columns: list[GCol]
    sk: Optional[str] = None
    natural_key: list[str] = field(default_factory=list)
    scd_type: int = 1
    tracked: list[str] = field(default_factory=list)
    links: list[Link] = field(default_factory=list)
    grain: list[str] = field(default_factory=list)
    date_keys: list[tuple[str, str]] = field(default_factory=list)   # (gold date col, key col)
    date_src: dict[str, tuple[str, str]] = field(default_factory=dict)  # key col -> (alias, silver col)
    joins: list[Join] = field(default_factory=list)
    asof: Optional[str] = None
    asof_src: str = "s"
    fact_type: Optional[str] = None     # transaction periodic_snapshot accumulating_snapshot
    #                                     current_state factless
    load_mode: str = "append"           # append | upsert (update changed rows, add new ones)
    grain_expr: dict[str, str] = field(default_factory=dict)   # grain col -> SQL (snapshot date)
    allocated: dict[str, str] = field(default_factory=dict)    # gold col -> header column
    bridge_group: list[str] = field(default_factory=list)     # bridges: weighting group
    append_only: bool = False           # loaded rows never change (only Unknown keys repair)
    zero_missing: list[str] = field(default_factory=list)  # amounts zeroed when the row is gone
    window_days: Optional[int] = None   # only compare rows this recent on each load
    window_dates: list[str] = field(default_factory=list)   # date columns, the row's own first
    window_today: str = ""              # SQL for today in the project's time zone
    reload_date: Optional[tuple[str, str]] = None   # (alias, silver date) to reload a range by
    junk_cols: list[tuple[str, str]] = field(default_factory=list)  # junk dim: (nk, fact label)
    scd_label: Optional[int] = None     # Kimball type shown in docs when it differs (5, 7)
    durable_key: Optional[str] = None   # Type 7: column holding the durable key
    mini: Optional[str] = None          # base dim: name of its mini-dimension
    outrigger: Optional[str] = None     # Type 5 base dim: current profile key column
    mini_of: Optional[str] = None       # mini-dimension: name of its base dimension
    history: Optional[str] = None       # Type 4 history table name
    effective_col: Optional[str] = None  # silver column giving the change date for SCD history

    @property
    def is_dim(self) -> bool:
        return self.kind in ("dimension", "lookup")


@dataclass
class Design:
    target: str
    key_strategy: str
    unknown_member: bool
    silver: list[STable]
    gold: list[GTable]
    date_dim: bool
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)      # design decisions worth reading
    load_columns: bool = False                          # bronze also keeps LOAD_COLUMNS
    audit_dim: bool = False                             # gold.dim_audit, audit_key on facts
    removed: dict[str, set[str]] = field(default_factory=dict)    # personal data left out
    secrets: list[tuple[str, str, CType]] = field(default_factory=list)  # encrypted columns
    hidden: set[str] = field(default_factory=set)        # "layer.table.column" holding a code
    shared: list[STable] = field(default_factory=list)   # silver views that join sources (step 2)

    @property
    def views(self) -> list[STable]:
        """Every silver view. d.silver alone is the tables that have a bronze table."""
        return self.silver + self.shared

    def view(self, name: str) -> Optional[STable]:
        return next((s for s in self.views if s.name == name), None)

    def silver_by_key(self, key: str) -> Optional[STable]:
        return next((s for s in self.silver if s.key == key), None)

    def gold_by_name(self, name: str) -> Optional[GTable]:
        return next((g for g in self.gold if g.name == name), None)


# ---------------------------------------------------------------- helpers
def _qi(name: str) -> str:
    """Quoted identifier for calculated-column SQL (DuckDB syntax, as sqlgen uses)."""
    return '"' + name.replace('"', '""') + '"'


def table_key(source: str, schema_name: str, name: str) -> str:
    return f"{source}.{schema_name}.{name}".lower()


FLAG_NAME = re.compile(r"(^(is|has|can|was|allow|allows)_|(^|_)flag(_|$)|_(ind|indicator|yn)$)")


def _flag_named(c: "SCol") -> bool:
    return any(FLAG_NAME.search(m) for m in c.meanings)


def _is_flag(c: "SCol") -> bool:
    """A yes/no or one-letter code column: boolean type, a flag-like name on a small
    type, or a one-character code."""
    t = c.ctype
    if t.base == "boolean":
        return True
    if _flag_named(c) and (t.base in ("int", "smallint") or
                                     (t.base == "varchar" and (t.length or 99) <= 3)):
        return True
    return t.base == "varchar" and t.length == 1


def _flag_label(c: "SCol") -> str:
    """Readable text for a flag ({b} is the source column): Yes / No / Unknown for
    yes-no values, the code itself otherwise."""
    if c.ctype.base == "boolean":
        return "CASE WHEN {b} IS NULL THEN 'Unknown' WHEN {b} = TRUE THEN 'Yes' ELSE 'No' END"
    txt = "UPPER(TRIM(__CAST({b}, 'varchar(50)')))"
    if _flag_named(c):
        return (f"CASE WHEN {{b}} IS NULL THEN 'Unknown' WHEN {txt} IN ('1', 'Y', 'YES', 'T', "
                f"'TRUE') THEN 'Yes' WHEN {txt} IN ('0', 'N', 'NO', 'F', 'FALSE') THEN 'No' "
                f"ELSE TRIM(__CAST({{b}}, 'varchar(50)')) END")
    return "COALESCE(NULLIF(TRIM(__CAST({b}, 'varchar(50)')), ''), 'Unknown')"


def _mini_dimension(s: "STable", base: "GTable", cols: list[str], single_key: bool,
                    warnings: list[str], ks: str = "key") -> Optional["GTable"]:
    """Kimball mini-dimension: the base dimension's fast-changing columns as text labels,
    one row per combination seen. Labels are added to the base silver view."""
    if not single_key:
        warnings.append(f"{base.name}: mini-dimension needs a one-column natural key; skipped")
        return None
    junk_cols, gcols = [], []
    taken = {c.name for c in s.columns}
    for name in cols:
        c = s.col(name)
        if c is None or not c.bronze:
            warnings.append(f"{base.name}: {name} is copied from a lookup and cannot move to "
                            "the mini-dimension; it stays on the dimension")
            continue
        label = f"{name}_profile"
        while label in taken:
            label += "_2"
        taken.add(label)
        expr = c.expr if c.expr and c.ctype.base == "varchar" else \
            "COALESCE(NULLIF(TRIM(__CAST({b}, 'varchar(100)')), ''), 'Unknown')"
        s.columns.append(SCol(label, CType("varchar", length=100), nullable=False, expr=expr,
                              expr_of=c.bronze))
        junk_cols.append((name, label))
        gcols.append(GCol(name, CType("varchar", length=100), "nk", nullable=False, silver=label))
    if not junk_cols:
        return None
    sk = f"{s.name}_profile_{ks}"
    return GTable(key=f"{base.key}#mini", kind="dimension", name=f"dim_{s.name}_profile",
                  silver=s.name, columns=[GCol(sk, CType("bigint"), "sk", nullable=False)] +
                  gcols, sk=sk, natural_key=[n for n, _ in junk_cols], scd_type=1,
                  junk_cols=junk_cols, mini_of=base.name)


def _make_readable(s: "STable", nk: list[str]) -> None:
    """Kimball-readable dimension attributes, set in the silver view: empty text becomes
    'Unknown' and yes/no flags become Yes / No / Unknown, so report filters and labels
    never show a blank or a 1/0. Keys, numbers and dates are left alone."""
    for c in s.columns:
        if c.name in nk or c.expr or c.rule_id:
            continue
        t = c.ctype
        flag_len = 7 if t.base == "boolean" else 50     # an odd number keeps its own text
        if t.base == "boolean" or (_flag_named(c) and t.base in ("int", "smallint")):
            c.expr = _flag_label(c)
        elif t.base == "varchar":
            c.expr = "CASE WHEN {b} IS NULL OR TRIM({b}) = '' THEN 'Unknown' ELSE {b} END"
            if t.length is not None and t.length < 7:
                c.ctype = CType("varchar", length=7, unicode=t.unicode)
            c.nullable = False
            continue
        else:
            continue
        c.ctype = CType("varchar", length=flag_len, unicode=t.unicode)
        c.nullable = False
    for c in s.columns:
        if c.expr and not c.fold:
            c.expr_of = c.bronze


def unknown_literal(ct: CType) -> str:
    """Natural-key value of the unknown member row, as SQL."""
    if ct.is_numeric:
        return "-1"
    if ct.is_temporal:
        return "'1900-01-01'"
    if ct.base == "boolean":
        return "FALSE"
    return "'-1'"


SOURCE_TYPE = {"boolean": "bit"}       # canonical type -> the word naming.py looks for

# Zones offered for snapshot dates: IANA name -> the name SQL Server and Fabric use.
TIME_ZONES = {
    "UTC": "UTC", "America/New_York": "Eastern Standard Time",
    "America/Chicago": "Central Standard Time", "America/Denver": "Mountain Standard Time",
    "America/Phoenix": "US Mountain Standard Time",
    "America/Los_Angeles": "Pacific Standard Time", "America/Anchorage": "Alaskan Standard Time",
    "Pacific/Honolulu": "Hawaiian Standard Time", "America/Toronto": "Eastern Standard Time",
    "America/Sao_Paulo": "E. South America Standard Time", "Europe/London": "GMT Standard Time",
    "Europe/Paris": "Romance Standard Time", "Europe/Berlin": "W. Europe Standard Time",
    "Asia/Kolkata": "India Standard Time", "Asia/Singapore": "Singapore Standard Time",
    "Asia/Tokyo": "Tokyo Standard Time", "Australia/Sydney": "AUS Eastern Standard Time",
}

# Planned dates are promises, not milestones: compared with what happened, never chained.
PLANNED = re.compile(r"(^|_)(due|expected|planned|plan|scheduled|promised|estimated|est|eta|etd|"
                     r"target|required|requested|budgeted|forecast)(_|$)")


def _milestone_lags(dates: list[tuple[str, str, str]]) -> list[tuple]:
    """Pairs of (from, to) worth measuring, each an (alias, column, gold name).

    Actual milestones: each step, plus first to last. A planned date is compared with the
    actual date it names (scheduled_end -> actual_end), else with the last actual one, so
    the lag reads "days late". Column order is the only clue to the order of steps."""
    actual = [x for x in dates if not PLANNED.search(x[1])]
    planned = [x for x in dates if PLANNED.search(x[1])]
    out = list(zip(actual, actual[1:]))
    if len(actual) > 2:
        out.append((actual[0], actual[-1]))
    skip = {"date", "time", "datetime", "at", "on", "timestamp", "actual", "dt", "ts", "tm"}

    def stems(name: str) -> set[str]:
        return {w for w in PLANNED.sub("_", name).split("_") if w and w not in skip}
    for pl in planned:
        same = [a for a in actual if stems(pl[1]) and stems(pl[1]) == stems(a[1])]
        target = same[0] if same else (actual[-1] if len(actual) > 1 else None)
        if target:
            out.append((pl, target))
    return out


# Columns that say when a row last changed, best first.
LATEST_NAMES = ("last_edited_when", "last_modified", "last_modified_date", "last_modified_at",
                "modified_at", "modified_on", "modified_date", "last_updated", "last_updated_at",
                "updated_at", "updated_on", "updated_date", "last_edited_date", "last_edited_on",
                "changed_at", "changed_on", "sys_start_time", "valid_from", "load_dts",
                "load_date", "etl_load_date", "inserted_at")


def _latest_column(cols: list["SCol"]) -> Optional[str]:
    names = {m: c.name for c in cols if c.bronze and c.ctype.is_temporal for m in c.meanings}
    return next((names[n] for n in LATEST_NAMES if n in names), None)


def rule_output_type(rule, cols: dict[str, SCol]) -> CType:
    if rule.kind == "derive":
        p, s = settings()["types"]["decimal_precision"], settings()["types"]["decimal_scale"]
        return CType("decimal", precision=p, scale=s)
    return CType("varchar", length=settings()["types"]["varchar_length"])


def build_design(p: Project) -> Design:
    from . import conform, security         # they import this module
    full, p = p, security.without_removed(p)
    if p.target not in TARGETS:
        raise ValueError(f"Unknown target {p.target}")
    strategy = p.keys.strategy if p.keys.strategy in KEY_STRATEGIES[p.target] \
        else DEFAULT_KEY_STRATEGY[p.target]
    warnings: list[str] = []
    if strategy != p.keys.strategy:
        warnings.append(f"Key strategy '{p.keys.strategy}' is not offered for {p.target}; "
                        f"using '{strategy}'")
    # Full words spells out rule outputs too (net_amt -> net_amount); the others keep them.
    rule_abbr = {} if p.naming and p.naming.standard != "readable" else None
    ks = STANDARDS[p.naming.standard if p.naming else "readable"]["key"]      # key | sk
    sugg = {s.key: s for s in (p.suggestions.tables if p.suggestions else [])}
    naming = {k.lower(): v for k, v in (p.naming.tables.items() if p.naming else [])}

    # ---- history / archive copies stay out (step 2 lists them)
    tables = [t for t in p.schema_.tables
              if not (sugg.get(table_key(t.source, t.schema_name, t.name)) and
                      sugg[table_key(t.source, t.schema_name, t.name)].history_of)]
    skipped = len(p.schema_.tables) - len(tables)
    if skipped:
        warnings.append(f"{skipped} history/archive cop{'y' if skipped == 1 else 'ies'} left out "
                        "of the warehouse (see step 2 notes)")

    def picked_kind(k: str) -> str:
        kind = p.kind_overrides.get(k) or (sugg[k].kind if k in sugg else TableKind.UNKNOWN)
        return kind.value if isinstance(kind, TableKind) else str(kind)

    notes: list[str] = []
    excluded = [t for t in tables
                if picked_kind(table_key(t.source, t.schema_name, t.name)) == "exclude"]
    if excluded:
        tables = [t for t in tables if t not in excluded]
        notes.append("Excluded in step 2 (not loaded at all): "
                     + ", ".join(sorted(t.name for t in excluded)))

    # ---- silver names, unique across sources
    base_names: dict[str, str] = {}
    for t in tables:
        k = table_key(t.source, t.schema_name, t.name)
        n = naming.get(k)
        base_names[k] = standardize(n.standard_name if n and n.standard_name else t.name)
    counts: dict[str, int] = {}
    for v in base_names.values():
        counts[v] = counts.get(v, 0) + 1
    groups = conform.usable(p, full, tables, picked_kind, warnings)
    joined = {m.table for g in groups for m in g.members}
    for t in tables:
        k = table_key(t.source, t.schema_name, t.name)
        if counts[base_names[k]] > 1 or k in joined:
            base_names[k] = f"{standardize(t.source)}_{base_names[k]}"
    if "date" in base_names.values():
        warnings.append("A source table is named 'date'; it clashes with dim_date. Rename it in step 3.")

    # ---- silver
    silver: list[STable] = []
    for t in tables:
        k = table_key(t.source, t.schema_name, t.name)
        nmap = naming.get(k).columns if naming.get(k) else {}
        cols, seen = [], set()
        spatial = [c.name for c in t.columns
                   if c.data_type.lower().split("(")[0] in ("geography", "geometry")]
        if spatial:
            warnings.append(f"{k}: spatial column(s) {', '.join(spatial)} land as text; extract "
                            "them as well-known text (for SQL Server, column.STAsText())")
        for c in t.columns:
            # A name from step 3 is used as written; only a missing one is worked out here.
            name = standardize(nmap[c.name], {}) if nmap.get(c.name) else standardize(c.name)
            if name in seen:
                warnings.append(f"{k}: two columns standardize to '{name}'; fix it in step 3")
                name = f"{name}_{c.ordinal}"
            seen.add(name)
            cols.append(SCol(name=name, ctype=canonical(c.data_type), nullable=c.nullable,
                             bronze=c.name))
        by_bronze = {c.bronze: c for c in cols}
        rule_cols = {c.name: c for c in cols}
        for r in p.rules:
            if r.table == k and r.enabled and r.output and r.kind in ("derive", "combine",
                                                                    "map_values"):
                out = standardize(r.output, rule_abbr)
                if out in rule_cols:
                    if r.kind == "map_values":
                        continue          # mapping into an existing column replaces it
                    warnings.append(f"{k}: rule output '{out}' already exists; rule skipped")
                    continue
                c = SCol(name=out, ctype=rule_output_type(r, rule_cols), bronze=None,
                         rule_id=r.id)
                cols.append(c)
                rule_cols[out] = c
        for r in p.rules:
            # Mapping values onto an existing column turns it into text (true -> Active).
            if r.table == k and r.enabled and r.kind == "map_values" and r.mappings:
                hit = rule_cols.get(standardize(r.output, rule_abbr)) if r.output else by_bronze.get(r.column)
                if hit is not None and hit.bronze and (hit.ctype.base != "varchar" or
                                                       hit.ctype.length is not None):
                    longest = max([len(m.get("to") or "") for m in r.mappings] +
                                  [len(r.else_value or ""), hit.ctype.length or 50])
                    hit.ctype = CType("varchar", length=longest, unicode=True)
        pk = [by_bronze[c.name].name for c in t.columns if c.is_primary_key]
        if k in sugg and (sugg[k].natural_key or sugg[k].grain):
            # The step 2 suggestion carries the declared or inferred key and any edits
            # the user made to the natural key (dims) or grain (facts, bridges).
            inferred = sugg[k].natural_key or sugg[k].grain
            pk = [by_bronze[n].name for n in inferred if n in by_bronze]
        silver.append(STable(
            key=k, source=t.source, schema_name=t.schema_name, table=t.name,
            bronze_name=f"{standardize(t.source)}__{standardize(t.schema_name)}__"
                        f"{standardize(t.name)}",
            name=base_names[k], columns=cols,
            bronze_columns=[(c.name, canonical(c.source_type or c.data_type), c.nullable)
                            for c in t.columns],
            casts={c.name: canonical(c.data_type) for c in t.columns
                   if c.source_type and _converts(c.source_type, c.data_type)},
            natural_key=pk, dedupe=p.keys.dedupe_silver and bool(pk),
            order_by=(by_bronze[p.latest_columns[k]].name
                      if p.latest_columns.get(k) in by_bronze else _latest_column(cols)),
            extract=p.extracts.get(t.source, "changes"), rule_abbr=rule_abbr))
    by_key = {s.key: s for s in silver}
    for src in sorted({s.source for s in silver if p.extracts.get(s.source) == "changes"}):
        blind = [s.name for s in silver if s.source == src and s.dedupe and not s.order_by]
        if blind:
            warnings.append(f"{src}: loads add changed rows to bronze, but {', '.join(blind)} "
                            "has no last-changed column, so the newest copy cannot be told "
                            "apart. Pick the column in step 4b. Generated pipelines copy a "
                            "database table like this in full; for files, merge by key when "
                            "landing")

    if p.naming and p.naming.standard != "readable":
        off = []
        for s in silver:
            types = {n: t for n, t, _ in s.bronze_columns} | s.casts
            off += [f"{s.name}.{c.name}" for c in s.columns if c.bronze and lint_column(
                c.name, SOURCE_TYPE.get(types[c.bronze].base, types[c.bronze].base), s.table,
                p.naming.standard, p.naming.abbreviations, p.naming.shorten)]
        if off:
            notes.append(f"Names outside the {STANDARDS[p.naming.standard]['name']}: "
                         + ", ".join(off[:20]) + (f" and {len(off) - 20} more" if len(off) > 20
                                                  else ""))

    # ---- gold kinds
    kinds: dict[str, str] = {k: picked_kind(k) for k in by_key}
    for k, kind in kinds.items():
        if kind == "unknown":
            warnings.append(f"{k} has no type (step 2); it stays in silver only")

    # ---- lookups folded into the dimension that uses them (no snowflake)
    folded_away: set[str] = set()
    if p.keys.fold_lookups:
        folded_away = _fold_lookups(p, tables, by_key, kinds, sugg, notes) - joined
        silver = _children_first(silver)
    shared: list[STable] = []
    shared_of: dict[str, STable] = {}       # every member's key -> the shared table
    for sg in groups:
        made = conform.shared_table(sg, by_key, {s.name for s in silver + shared}, full,
                                    warnings, notes)
        if made is not None:
            shared.append(made)
            shared_of |= {m.table: made for m in sg.members}

    # Tables with a filter rule, switched on or off: a rule switched off keeps the dimension's
    # is_deleted column, so the flags can be cleared.
    has_filter = {r.table for r in p.rules if r.kind == "filter"}

    # ---- dimensions first (facts need their keys)
    gold: list[GTable] = []
    dims: dict[str, GTable] = {}
    for k, kind in kinds.items():
        if kind not in ("dimension", "lookup") or k in folded_away:
            continue
        s, own = by_key[k], by_key[k]
        if k in shared_of:
            s = shared_of[k]
            if s.key != k:              # built once, with the first source's choices
                continue
        choice = p.scd.get(k)
        scd = choice.type if choice else (sugg[k].suggested_scd if k in sugg and
                                          sugg[k].suggested_scd is not None else 1)
        nk = list(s.natural_key)
        if not nk:
            nk = [s.columns[0].name]
            warnings.append(f"{s.name}: no primary key; using '{nk[0]}' as the natural key")
        if p.keys.readable_dims:
            _make_readable(s, nk)
        bronze_to_silver = {c.bronze: c.name for c in own.columns if c.bronze}
        if s is not own:
            seen_as = {v: n for n, v in s.members[0].picks.items()}
            bronze_to_silver = {b: seen_as[n] for b, n in bronze_to_silver.items()
                                if n in seen_as}
        tracked = [bronze_to_silver[c] for c in (choice.tracked if choice else
                                                 sugg[k].scd_tracked if k in sugg else [])
                   if c in bronze_to_silver and bronze_to_silver[c] not in nk]
        mini_cols = [bronze_to_silver[c] for c in (choice.mini if choice else [])
                     if c in bronze_to_silver and bronze_to_silver[c] not in nk]
        label = scd if scd in (5, 7) else None
        if scd == 5 and not mini_cols:
            warnings.append(f"dim_{s.name}: Type 5 needs mini-dimension columns; none picked, "
                            "using Type 1")
            scd, label = 1, None
        elif scd == 5:
            scd = 1
        elif scd == 7:
            scd = 2
        tracked = [c for c in tracked if c not in mini_cols]
        if scd in (2, 3, 4, 6) and not tracked:
            warnings.append(f"dim_{s.name}: Type {label or scd} needs tracked columns; none "
                            "picked, using Type 1")
            scd, label = 1, None
        sk = f"{s.name}_{ks}"
        cols = [GCol(sk, CType("bigint"), "sk", nullable=False)]
        cols += [GCol(c.name, c.ctype, "nk", nullable=False, silver=c.name)
                 for c in s.columns if c.name in nk]
        cols += [GCol(c.name, c.ctype, "attribute", silver=c.name)
                 for c in s.columns if c.name not in nk and c.name not in mini_cols
                 and not (c.expr and not c.bronze and not c.fold)]
        durable = f"{s.name}_durable_{ks}" if label == 7 else None
        if durable:
            cols.append(GCol(durable, CType("bigint"), "durable", nullable=False))
        outrigger = f"current_{s.name}_profile_{ks}" if label == 5 else None
        if outrigger:
            cols.append(GCol(outrigger, CType("bigint"), "outrigger"))
        if scd in (2, 6):
            cols += [GCol("effective_from", CType("datetime"), "scd_from", nullable=False),
                     GCol("effective_to", CType("datetime"), "scd_to", nullable=False),
                     GCol("is_current", CType("boolean"), "scd_current", nullable=False)]
        if scd == 3:
            cols += [GCol(f"previous_{c}", s.col(c).ctype, "previous", silver=c) for c in tracked]
        if scd == 6:
            cols += [GCol(f"current_{c}", s.col(c).ctype, "current", silver=c) for c in tracked]
        if p.keys.mark_deleted and (s.extract == "full" or k in has_filter) and \
                not any(c.name.lower() == "is_deleted" for c in cols):
            cols.append(GCol("is_deleted", CType("boolean"), "deleted", nullable=False))
        g = GTable(key=k, kind=kind, name=f"dim_{s.name}", silver=s.name, columns=cols, sk=sk,
                   natural_key=nk, scd_type=scd, tracked=tracked,
                   history=f"dim_{s.name}_history" if scd == 4 else None,
                   scd_label=label, durable_key=durable, outrigger=outrigger)
        effective_col = None
        ec_choice = choice.effective_column if choice else None
        if ec_choice:
            if scd not in (2, 4, 6):
                warnings.append(f"{g.name}: effective date column only applies to Type 2, 4 and 6; "
                                "ignored")
            else:
                ec = bronze_to_silver.get(ec_choice)
                if not ec:
                    warnings.append(f"{g.name}: effective date column '{ec_choice}' not found; "
                                    "using load time")
                elif not s.col(ec).ctype.is_temporal:
                    warnings.append(f"{g.name}: effective date column '{ec}' is not a date or "
                                    "datetime; using load time")
                else:
                    effective_col = ec
        g.effective_col = effective_col
        if len(nk) > 1:
            warnings.append(f"{g.name}: composite natural key ({', '.join(nk)}); facts link to it "
                            "only when they carry every key column")
        dims[k] = g
        for member, made in shared_of.items():
            if made is s:
                dims[member] = g
        gold.append(g)
        if mini_cols:
            mg = _mini_dimension(s, g, mini_cols, len(nk) == 1, warnings, ks)
            if mg:
                g.mini = mg.name
                gold.append(mg)
                notes.append(f"{mg.name}: mini-dimension of {g.name} "
                             f"({', '.join(mini_cols)}), one row per combination seen; facts "
                             f"get its key as of load" + (f", and {g.name}.{outrigger} holds "
                                                          "the current one" if outrigger else ""))
        if durable:
            notes.append(f"{g.name}: Type 7, facts carry {durable} too; join it to "
                         f"{g.name}_current for today's values")

    # ---- header/line pairs (step 2, Grain): which facts fold a header in, which sum lines
    pairs: dict[str, HeaderLine] = {}
    for hl in (p.suggestions.header_lines if p.suggestions else []):
        if hl.line in by_key and hl.header in by_key and hl.line not in pairs \
                and kinds.get(hl.line) == "fact" and kinds.get(hl.header) == "fact":
            pairs[hl.line] = hl
    fold: dict[str, HeaderLine] = {}        # line key -> pair: copy the header onto lines
    allocate: set[str] = set()              # line keys that also share out header amounts
    sums: dict[str, HeaderLine] = {}        # header key -> pair: sum the lines per header
    skip_gold: set[str] = set()
    keep_header: set[str] = set()
    for line, hl in pairs.items():
        choice = p.grain_choices.get(line, "line")
        hname, lname = by_key[hl.header].name, by_key[line].name
        if choice in ("line", "both", "allocate"):
            fold[line] = hl
            if choice == "allocate":
                allocate.add(line)
                skip_gold.add(hl.header)
                notes.append(f"fact_{lname}: one row per line, with {hname} dimensions copied "
                             f"on and {hname} amounts shared out across its lines; no separate "
                             f"fact_{hname}")
            elif choice == "line":
                skip_gold.add(hl.header)
                notes.append(f"fact_{lname}: one row per line, with {hname} dimensions and "
                             f"dates copied onto each line; no separate fact_{hname}")
            else:
                keep_header.add(hl.header)
                notes.append(f"fact_{lname} (one row per line, {hname} dimensions copied on) "
                             f"and fact_{hname} (one row per {hname}) are both built")
        elif choice == "header":
            sums.setdefault(hl.header, hl)
            keep_header.add(hl.header)
            skip_gold.add(line)
            notes.append(f"fact_{hname}: one row per {hname}, with {lname} amounts summed; "
                         f"no separate fact_{lname}")
        else:
            notes.append(f"fact_{hname} and fact_{lname} are built separately; fact_{lname} "
                         f"keeps only its own columns and the {hname} number")
    skip_gold -= keep_header

    # ---- junk dimensions: a fact's yes/no flags and short codes, as one small dimension
    # of the combinations seen, instead of many tiny dimensions or flags left on the fact.
    junk: dict[str, tuple[GTable, set[str]]] = {}
    if p.keys.junk_dims:
        for k, kind in kinds.items():
            if kind != "fact" or k in skip_gold:
                continue
            s = by_key[k]
            sug = sugg.get(k)
            b2s = {c.bronze: c.name for c in s.columns if c.bronze}
            busy = set(s.natural_key) | {b2s.get(x) for x in (sug.measures if sug else [])} | \
                {b2s.get(dl.column) for dl in (sug.dimension_links if sug else [])} | \
                {b2s.get(x) for x in (sug.degenerate_dims if sug else [])}
            flags = [c for c in s.columns if c.bronze and not c.fold and c.name not in busy
                     and not c.is_audit and _is_flag(c)]
            # A header copied onto its lines brings its flags too (they would otherwise be
            # lost: header text stays in silver). They reach the line's silver view through
            # a join on the header key, like a folded lookup.
            h_flags: list[SCol] = []
            hl = fold.get(k)
            if hl is not None:
                hs = by_key[hl.header]
                hsug = sugg.get(hl.header)
                h_b2s = {c.bronze: c.name for c in hs.columns if c.bronze}
                h_busy = set(hs.natural_key) | \
                    {h_b2s.get(x) for x in (hsug.measures if hsug else [])} | \
                    {h_b2s.get(dl.column) for dl in (hsug.dimension_links if hsug else [])} | \
                    {h_b2s.get(x) for x in (hsug.degenerate_dims if hsug else [])}
                line_fk, header_pk = b2s.get(hl.line_column), h_b2s.get(hl.header_column)
                if line_fk and header_pk:
                    h_flags = [c for c in hs.columns if c.bronze and not c.fold
                               and c.name not in h_busy and not c.is_audit
                               and _is_flag(c)]
            if len(flags) + len(h_flags) < 2:
                continue
            junk_cols, gcols = [], []
            sk = f"{s.name}_flags_{ks}"
            taken = {c.name for c in s.columns}
            nk_taken: set[str] = set()
            if h_flags:
                alias = f"hf_{hs.name}"
                s.folds.append((alias, hs.name, line_fk, header_pk))
            for c in flags + h_flags:
                from_header = c in h_flags
                nk_name = c.name if c.name not in nk_taken else f"{hs.name}_{c.name}"
                nk_taken.add(nk_name)
                label = f"{nk_name}_label"
                while label in taken:
                    label += "_2"
                taken.add(label)
                if from_header:
                    s.columns.append(SCol(label, CType("varchar", length=50), nullable=False,
                                          expr=_flag_label(c), fold=(alias, c.name)))
                else:
                    s.columns.append(SCol(label, CType("varchar", length=50), nullable=False,
                                          expr=_flag_label(c), expr_of=c.bronze))
                c = SCol(nk_name, c.ctype)
                junk_cols.append((c.name, label))
                gcols.append(GCol(c.name, CType("varchar", length=50), "nk", nullable=False,
                                  silver=label))
            g = GTable(key=f"{k}#flags", kind="dimension", name=f"dim_{s.name}_flags",
                       silver=s.name, columns=[GCol(sk, CType("bigint"), "sk",
                                                    nullable=False)] + gcols,
                       sk=sk, natural_key=[n for n, _ in junk_cols], scd_type=1,
                       junk_cols=junk_cols)
            gold.append(g)
            junk[k] = (g, {c.name for c in flags})
            src = f"{s.name} flags ({', '.join(c.name for c in flags)})" if flags else ""
            if h_flags:
                src += (" and " if src else "") + \
                    f"{hs.name} flags ({', '.join(c.name for c in h_flags)})"
            notes.append(f"{g.name}: junk dimension of {src}, one row per combination seen; "
                         f"fact_{s.name} links to it instead of carrying the flags")

    # ---- facts and bridges
    any_dates = False
    today = f"__TODAY('{p.keys.time_zone}')"
    if p.keys.time_zone not in TIME_ZONES:
        warnings.append(f"Time zone '{p.keys.time_zone}' is not one the wizard knows; "
                        "snapshot dates use UTC")
        today = "__TODAY('UTC')"

    def adds_up(table: str, col: str) -> bool:
        """Same rule step 2 shows: prices, rates and readings are never summed."""
        return measure_additivity(table, col) != "non_additive"
    for k, kind in kinds.items():
        if kind not in ("fact", "bridge") or k in skip_gold:
            continue
        s = by_key[k]
        sug = sugg.get(k)
        hl = fold.get(k)
        hs = by_key[hl.header] if hl else None
        hsug = sugg.get(hl.header) if hl else None
        sources = [("s", s, sug)] + ([("h", hs, hsug)] if hl else [])
        links: list[Link] = []
        joins_pre: list[Join] = []          # joins the links need (mini-dimension profiles)
        gold_by_name = {x.name: x for x in gold}
        linked: dict[str, set[str]] = {"s": set(), "h": set()}
        # Single-column keys: one link per foreign key column (role-playing links stay
        # separate). Composite keys: group the columns of one link set so all key parts
        # join together. A folded header's links come along with alias "h".
        composite_groups: dict[tuple[str, str, str], dict] = {}
        link_items: list[tuple[object, str, str, STable]] = []
        for alias, src, src_sug in sources:
            b2s = {c.bronze: c.name for c in src.columns if c.bronze}
            for dl in (src_sug.dimension_links if src_sug else []):
                col = b2s.get(dl.column)
                target = dims.get(dl.dimension_key or "")
                if not col or target is None:
                    continue
                if dl.dimension_key in shared_of:
                    link_items.append((dl, col, alias, src))
                    continue
                if len(target.natural_key) == 1:
                    link_items.append((dl, col, alias, src))
                else:
                    composite_groups.setdefault((target.key, dl.role or "", alias), {
                        "target": target, "items": [], "alias": alias, "src": src}
                    )["items"].append((dl, col))

        def _add_link(target, pairs_, role, unknowns, alias, src, own=None):
            # own: (fact column, view, key) in the source's own table of a shared dimension
            first_col, first_nk = pairs_[0]
            named_by, named_to = (own[0], own[2]) if own else (first_col, first_nk)
            if alias == "h" and any(lk.dim == target.name and lk.role == role and
                                    lk.silver_col == first_col for lk in links):
                return                          # the line already links that dimension
            base = target.name[4:]
            nk_stem = re.sub(r"_(id|key|code|cd|num|no)$", "", named_to)
            col_stem = re.sub(r"_(id|key|code|cd|num|no)$", "", named_by)
            if role:                            # inferred role: origin_location_key
                key_col = f"{role}_{base}_{ks}"
            elif col_stem in (nk_stem, base):   # plain link: customer_id -> customer_key
                key_col = f"{base}_{ks}"
            else:                               # salesperson_person_id -> salesperson_person_key
                key_col = f"{col_stem}_{ks}"
            if any(lk.key_col == key_col for lk in links):
                key_col = f"{named_by}_{ks}"
            if any(lk.key_col == key_col for lk in links):
                key_col = f"{src.name}_{named_by}_{ks}"
            links.append(Link(silver_col=first_col, key_col=key_col, dim=target.name,
                              dim_sk=target.sk, dim_nk=first_nk,
                              dim_history=target.scd_type in (2, 6), role=role,
                              sticky=key_col if target.scd_type in (2, 6) else None,
                              unknown_value=unknowns[0], pairs=pairs_,
                              unknown_values=unknowns, src=alias, src_silver=src.name,
                              own_col=own[0] if own else None, own_view=own[1] if own else None,
                              own_key=own[2] if own else None))
            linked[alias].update(col for col, _ in pairs_)
            if own:
                linked[alias].add(own[0])

        for dl, col, alias, src in link_items:
            target = dims[dl.dimension_key or ""]
            nk = target.natural_key[0]
            nk_type = next(c.ctype for c in target.columns if c.name == nk)
            own = None
            if dl.dimension_key in shared_of:       # through the source's own table to the ID
                member = by_key[dl.dimension_key]
                own = (col, member.name, member.natural_key[0])
                col = conform.fact_column(src, col, member, nk)
            _add_link(target, [(col, nk)], dl.role, [unknown_literal(nk_type)], alias, src, own)

        for grp in composite_groups.values():
            target = grp["target"]
            tgt_bronze_to_silver = {c.bronze: c.name for c in by_key[target.key].columns
                                    if c.bronze}
            nk_types = {c.name: c.ctype for c in target.columns if c.role == "nk"}
            by_nk: dict[str, str] = {}
            for dl, col in grp["items"]:
                nk_name = tgt_bronze_to_silver.get(dl.dim_column) if dl.dim_column else None
                if nk_name not in nk_types:
                    nk_name = col if col in nk_types else None
                if nk_name is None or nk_name in by_nk:
                    continue
                by_nk[nk_name] = col
            missing = [nk for nk in target.natural_key if nk not in by_nk]
            if missing:
                warnings.append(
                    f"{grp['src'].name}: only part of the composite key of {target.name} is "
                    f"linked ({', '.join(missing)} missing); link skipped")
                continue
            pairs_ = [(by_nk[nk], nk) for nk in target.natural_key]
            unknowns = [unknown_literal(nk_types[nk]) for nk in target.natural_key]
            _add_link(target, pairs_, grp["items"][0][0].role, unknowns, grp["alias"],
                      grp["src"])

        jd = junk.get(k)
        if jd:
            jg, _ = jd
            links.append(Link(silver_col=jg.junk_cols[0][1], key_col=jg.sk, dim=jg.name,
                              dim_sk=jg.sk, dim_nk=jg.junk_cols[0][0], dim_history=False,
                              unknown_value="'-1'", pairs=[(lbl, n) for n, lbl in jg.junk_cols],
                              unknown_values=["'-1'"] * len(jg.junk_cols), src="s",
                              src_silver=s.name))
            linked["s"].update(lbl for _, lbl in jg.junk_cols)
        junk_raw = jd[1] if jd else set()
        # Mini-dimensions: the base dimension's current profile, as of this load.
        for i, lk in enumerate(list(links), start=1):
            base = gold_by_name.get(lk.dim)
            mg = gold_by_name.get(base.mini) if base is not None and base.mini else None
            if mg is None or len(lk.pairs or [lk.silver_col]) != 1:
                continue
            alias = f"p{i}"
            joins_pre.append(Join(alias=alias, silver=base.silver,
                                  on=[(base.natural_key[0], lk.silver_col)],
                                  maxes=[lbl for _, lbl in mg.junk_cols], src=lk.src))
            key_col = lk.key_col.removesuffix(f"_{ks}") + f"_profile_{ks}"
            links.append(Link(silver_col=mg.junk_cols[0][1], key_col=key_col, dim=mg.name,
                              dim_sk=mg.sk, dim_nk=mg.junk_cols[0][0], dim_history=False,
                              unknown_value="'-1'",
                              pairs=[(lbl, n) for n, lbl in mg.junk_cols],
                              unknown_values=["'-1'"] * len(mg.junk_cols), src=alias,
                              src_silver=base.silver, sticky=lk.key_col))
        bronze_to_silver = {c.bronze: c.name for c in s.columns if c.bronze}
        measures = {bronze_to_silver.get(m) for m in (sug.measures if sug else [])}
        degenerate = {bronze_to_silver.get(m) for m in (sug.degenerate_dims if sug else [])}
        grain = list(s.natural_key)
        if not grain:
            warnings.append(f"{s.name}: no primary key, so the fact grain is unknown; the "
                            "load treats a row as already loaded when every column matches")
        cols = [GCol(lk.key_col, CType("bigint"), "key", nullable=False) for lk in links]
        used = {c.name for c in cols}
        for lk in links:
            dim_g = gold_by_name.get(lk.dim)
            if dim_g is not None and dim_g.durable_key:
                # Type 7: the durable key, read from the same dimension row the version
                # key comes from, so orphans get the unknown member's durable key too.
                name = lk.key_col.removesuffix(f"_{ks}") + f"_durable_{ks}"
                cols.append(GCol(name, CType("bigint"), "durable", silver=lk.key_col))
                used.add(name)
        date_keys: list[tuple[str, str]] = []
        date_src: dict[str, tuple[str, str]] = {}
        business_dates: list[tuple[str, str]] = []      # (alias, silver col), not audit columns

        def _unique(name: str, stem: str) -> str:
            if name in used:
                name = f"{stem}_{name}"
            while name in used:
                name += "_2"
            used.add(name)
            return name

        audit_dates: list[tuple[str, str]] = []           # (alias, silver col)

        def _add_date(alias: str, c: SCol, stem: str) -> None:
            nonlocal any_dates
            name = _unique(c.name, stem)
            if c.is_audit:
                # Row bookkeeping (LastEditedWhen, ValidFrom...) is not a business date:
                # keep the value, but no date key and no dim_date role.
                cols.append(GCol(name, c.ctype, "attribute", silver=c.name, src=alias))
                audit_dates.append((alias, c.name))
                return
            key_col = _unique(f"{name}_key", stem)
            cols.append(GCol(key_col, CType("int"), "date_key", nullable=False, src=alias))
            cols.append(GCol(name, c.ctype, "attribute", silver=c.name, src=alias))
            date_keys.append((name, key_col))
            date_src[key_col] = (alias, c.name)
            if not c.is_audit:
                business_dates.append((alias, c.name))
            any_dates = True

        def _add_grain_date(c: SCol) -> None:
            """A date in the key (a snapshot day): keep it in the grain, and give it a date
            key and first call on as-of lookups like any other business date."""
            nonlocal any_dates
            name = _unique(c.name, s.name)
            key_col = _unique(f"{name}_key", s.name)
            cols.append(GCol(key_col, CType("int"), "date_key", nullable=False))
            cols.append(GCol(name, c.ctype, "grain", nullable=False, silver=c.name))
            date_keys.append((name, key_col))
            date_src[key_col] = ("s", c.name)
            business_dates.insert(0, ("s", c.name))
            any_dates = True

        for c in s.columns:
            if c.name in junk_raw or (c.expr and not c.bronze):
                continue        # flags moved to the junk dimension; labels feed its link
            if c.name in linked["s"] and c.name not in grain:
                continue        # replaced by its dimension key (grain columns stay)
            if c.ctype.is_temporal and c.name not in grain:
                _add_date("s", c, s.name)
                continue
            if c.ctype.base in ("date", "datetime") and c.name in grain:
                _add_grain_date(c)
                continue
            role = "grain" if c.name in grain else "measure" if (
                (c.name in measures or c.rule_id) and c.ctype.is_numeric) else \
                "degenerate" if c.name in degenerate else "attribute"
            # Only keys and grain are NOT NULL in gold; a bad source value becomes a
            # failed data quality check instead of a failed load.
            cols.append(GCol(_unique(c.name, s.name), c.ctype, role,
                             nullable=role != "grain", silver=c.name))

        # Profiles of a copied header's dimensions read the header, so they join after it.
        joins: list[Join] = [j for j in joins_pre if j.src != "h"]

        def _allocate(header_cols: list[str]) -> None:
            """Share each additive header amount across its lines, in proportion to the
            line's own amount (extended price, line total...), or equally when the lines
            have no amount or it sums to zero."""
            add = [m for m in header_cols if hs.col(m) and hs.col(m).ctype.is_numeric
                   and adds_up(hs.table, m)]
            if not add:
                return
            line_nums = [c.name for c in s.columns if c.name in measures and c.ctype.is_numeric
                         and adds_up(s.table, c.name)]
            basis = next((m for pat in (r"extended|line_?total|amount|net|gross|value|"
                                        r"revenue|sales|cost", r"qty|quantity|units|count")
                          for m in line_nums if re.search(pat, standardize(m))), None)
            line_fk = bronze_to_silver.get(hl.line_column)
            total = _unique("allocation_basis_total", s.name)
            count = _unique("allocation_line_count", s.name)
            joins.append(Join(alias="a", silver=s.name, on=[(line_fk, line_fk)],
                              sums=[(basis, total)] if basis else [], count_as=count))
            if basis:
                share = (f'CASE WHEN COALESCE(CAST("a".{_qi(total)} AS DOUBLE), 0) = 0 '
                         f'THEN 1.0 / "a".{_qi(count)} '
                         f'ELSE COALESCE(CAST("s".{_qi(basis)} AS DOUBLE), 0) / '
                         f'CAST("a".{_qi(total)} AS DOUBLE) END')
            else:
                share = f'1.0 / "a".{_qi(count)}'
            for m in add:
                ct = hs.col(m).ctype
                out_t = CType("decimal", precision=min(38, (ct.precision or 18) + 4),
                              scale=min(10, (ct.scale or 2) + 4)) \
                    if ct.base in ("decimal", "int", "bigint", "smallint") else ct
                name = _unique(f"allocated_{m}", s.name)
                alloc_map[name] = m
                cols.append(GCol(name, out_t, "measure",
                                 expr=f'CAST(CAST("h".{_qi(m)} AS DOUBLE) * {share} AS '
                                      f'DECIMAL({out_t.precision}, {out_t.scale}))'
                                 if out_t.base == "decimal" else
                                 f'CAST("h".{_qi(m)} AS DOUBLE) * {share}'))
            notes.append(f"fact_{s.name}: {hs.name} {', '.join(add)} shared out across lines "
                         + (f"by {basis}" if basis else "equally") +
                         "; rows are refreshed when lines are added later")

        alloc_map: dict[str, str] = {}
        if hl:
            # Header folded onto each line: its dimension keys (added above), its dates
            # and its degenerate numbers. Header amounts would repeat on every line, so
            # they stay off; header text attributes stay in silver.
            h_b2s = {c.bronze: c.name for c in hs.columns if c.bronze}
            line_fk, header_pk = bronze_to_silver.get(hl.line_column), h_b2s.get(hl.header_column)
            if not line_fk or not header_pk:
                warnings.append(f"{s.name}: link column to {hs.name} not found; header not copied")
            else:
                joins.append(Join(alias="h", silver=hs.name, on=[(header_pk, line_fk)]))
                joins += [j for j in joins_pre if j.src == "h"]
                h_degen = {h_b2s.get(m) for m in (hsug.degenerate_dims if hsug else [])}
                for c in hs.columns:
                    if c.name in linked["h"] or c.name == header_pk:
                        continue
                    if c.ctype.is_temporal and not c.is_audit:
                        _add_date("h", c, hs.name)
                    elif c.name in h_degen:
                        cols.append(GCol(_unique(c.name, hs.name), c.ctype, "degenerate",
                                         silver=c.name, src="h"))
                left_off = [h_b2s[m] for m in (hsug.measures if hsug else []) if m in h_b2s]
                if left_off and k in allocate:
                    _allocate(left_off)
                elif left_off and k not in keep_header and hl.header not in keep_header:
                    notes.append(f"fact_{s.name}: {hs.name} amounts left off because they "
                                 f"would repeat on every line ({', '.join(left_off)}); "
                                 "choose 'Both facts' in step 2 to keep a header fact")

        sl = sums.get(k)
        if sl:
            # Header grain: sum the additive line amounts per header and count the lines.
            ls = by_key[sl.line]
            lsug = sugg.get(sl.line)
            l_b2s = {c.bronze: c.name for c in ls.columns if c.bronze}
            line_fk, header_pk = l_b2s.get(sl.line_column), bronze_to_silver.get(sl.header_column)
            if not line_fk or not header_pk:
                warnings.append(f"{s.name}: link column from {ls.name} not found; lines not summed")
            else:
                summed, skipped, widen = [], [], []
                for m in (lsug.measures if lsug else []):
                    col = l_b2s.get(m)
                    lc = ls.col(col) if col else None
                    if not lc or not lc.ctype.is_numeric:
                        continue
                    if not adds_up(ls.table, col):
                        skipped.append(col)
                        continue
                    out = _unique(f"total_{col}", ls.name)
                    ctype = CType("bigint") if lc.ctype.base in ("int", "smallint", "tinyint") \
                        else lc.ctype
                    cols.append(GCol(out, ctype, "measure", silver=out, src="l"))
                    summed.append((col, out))
                    if ctype.base == "bigint":
                        widen.append(col)
                count_as = _unique(f"{ls.name}_count", ls.name)
                cols.append(GCol(count_as, CType("bigint"), "measure", silver=count_as, src="l"))
                joins.append(Join(alias="l", silver=ls.name, on=[(line_fk, header_pk)],
                                  sums=summed, count_as=count_as, widen=widen))
                if skipped:
                    notes.append(f"fact_{s.name}: {ls.name} {', '.join(skipped)} not summed "
                                 "(prices and rates do not add up)")

        asof_setting = p.facts.get(k).asof_column if p.facts.get(k) else None
        asof = bronze_to_silver.get(asof_setting) if asof_setting else None
        asof_src = "s"
        if asof is None and any(lk.dim_history for lk in links):
            # The line's own business date first, then the header's, then any date.
            pick = sorted(business_dates, key=lambda x: x[0] != "s") or audit_dates
            if pick:
                asof_src, asof = pick[0]
            else:
                warnings.append(f"{s.name}: no date column for as-of lookups to Type 2 dims; "
                                "joins use the current row")
        fs = p.facts.get(k)
        ftype = None
        # Facts follow the source: a corrected row is updated in place. Only facts marked
        # append-only (event logs) keep what was first loaded.
        append_only = bool(fs and fs.append_only) and bool(grain)
        load_mode = "upsert" if grain else "append"
        grain_expr: dict[str, str] = {}
        if kind == "fact":
            ftype = (fs.fact_type if fs and fs.fact_type else None) or \
                (sug.fact_type if sug and sug.fact_type else "transaction")
            if ftype == "accumulating_snapshot":
                # One row per process instance, updated as milestones complete; lag measures
                # count whole days between consecutive milestones.
                gold_of = {(src, col): c.name for c in cols for src, col in
                           [(c.src, c.silver)] if c.role == "attribute" and c.silver}
                milestones = [(a_, c_, gold_of.get((a_, c_), c_)) for a_, c_ in business_dates]
                lags = []
                for (a1, c1, n1), (a2, c2, n2) in _milestone_lags(milestones):
                    name = _unique(f"days_{n1}_to_{n2}", s.name)
                    cols.append(GCol(name, CType("int"), "measure",
                                     expr=f'__DAYS("{a1}".{_qi(c1)}, "{a2}".{_qi(c2)})'))
                    lags.append(name)
                notes.append(f"fact_{s.name}: accumulating snapshot, rows are updated as "
                             "milestones complete" + (f"; lag days: {', '.join(lags)}" if lags
                                                      else ""))
            elif ftype in ("current_state", "periodic_snapshot"):
                has_period = any(c.ctype.is_temporal and c.name in grain for c in s.columns)
                if ftype == "current_state" and not (fs and fs.snapshot_each_load):
                    notes.append(f"fact_{s.name}: current state, one row per "
                                 f"{', '.join(grain) or 'row'} kept up to date (tick 'snapshot "
                                 "each load' in step 2 to keep daily history)")
                elif not has_period:
                    # Capture the table each load: one row per key per load date.
                    name = _unique("snapshot_date", s.name)
                    key_col = _unique("snapshot_date_key", s.name)
                    cols.insert(len(links), GCol(name, CType("date"), "grain", nullable=False,
                                                 expr=today))
                    cols.insert(len(links), GCol(key_col, CType("int"), "date_key",
                                                 nullable=False))
                    date_keys.append((name, key_col))
                    date_src[key_col] = ("=", today)
                    grain = grain + [name]
                    grain_expr[name] = today
                    any_dates = True
                    notes.append(f"fact_{s.name}: periodic snapshot, one row per "
                                 f"{', '.join(grain)} ({p.keys.time_zone} date); a second "
                                 "load on the same day corrects that day's rows")
        bridge_group: list[str] = []
        if kind == "bridge" and grain:
            # Kimball weighting factor: each member of a group gets 1 / group size, so a
            # fact amount spread across the group through the bridge adds up exactly once.
            # Dated bridges weigh members per start date.
            by_col = {c.name: c for c in s.columns}
            picked = bronze_to_silver.get(fs.bridge_group) if fs and fs.bridge_group else None
            ends = [(bronze_to_silver[dl.column], dl.dimension_key)
                    for dl in (sug.dimension_links if sug else [])
                    if dl.column in bronze_to_silver]
            if not picked and ends:
                # The side facts reach the bridge from: a link to a fact (an order), else
                # the dimension most facts use. Never the bridge's own row id.
                def pull(end: tuple[str, Optional[str]]) -> int:
                    if kinds.get(end[1] or "") == "fact":
                        return 1000
                    return sum(1 for o in sugg.values() if kinds.get(o.key) == "fact" and
                               any(x.dimension_key == end[1] for x in o.dimension_links))
                picked = max(ends, key=pull)[0]         # first one on a tie
            bridge_group = [picked or grain[0]] + [
                c for c in grain if c in by_col and by_col[c].ctype.is_temporal and c != picked]
            if set(grain) <= set(bridge_group):
                warnings.append(f"bridge_{s.name}: every row is its own group "
                                f"({', '.join(bridge_group)}), so weighting_factor is always 1. "
                                "Pick the group column in step 2")
            size = _unique("group_size", s.name)
            joins.append(Join(alias="w", silver=s.name, on=[(c, c) for c in bridge_group],
                              count_as=size))
            cols.append(GCol(_unique("weighting_factor", s.name), CType("decimal", precision=9,
                                                                         scale=6),
                             "measure", expr=f'CAST(1.0 / "w".{_qi(size)} AS DECIMAL(9, 6))'))
            notes.append(f"bridge_{s.name}: weighting_factor = 1 / members per "
                         f"{', '.join(bridge_group)}; multiply a fact amount by it to avoid "
                         "double counting")
        if p.keys.audit_dim:
            cols.append(GCol(_unique("audit_key", s.name), CType("bigint"), "audit",
                             expr="__AUDIT__"))
        # Rows that left a full-copy source. Stock levels must drop to zero; other facts
        # keep their history unless you say otherwise. Shares and weights always go to
        # zero, because the rows that remain already carry the whole amount.
        zero_missing: list[str] = []
        if s.extract == "full" and grain and not append_only and not grain_expr:
            stock = ftype == "current_state"
            want_zero = (fs.on_missing == "zero") if fs and fs.on_missing else stock
            zero_missing = [c.name for c in cols if c.role == "measure" and (
                c.name in alloc_map or c.name.startswith("weighting_factor") or
                (want_zero and not c.name.startswith("days_") and c.src != "l"
                 and adds_up(s.table, c.name)))]
            if zero_missing:
                notes.append(f"{'bridge' if kind == 'bridge' else 'fact'}_{s.name}: when a row "
                             f"is gone from the source, {', '.join(zero_missing)} become 0")
        if append_only:
            notes.append(f"fact_{s.name}: append-only, loaded rows never change; only keys that "
                         "pointed at the unknown member are filled in later")
        if append_only:
            for lk in links:
                lk.sticky = lk.key_col
        prefix = "bridge_" if kind == "bridge" else "fact_"
        window_days, window_dates = None, []
        dated = [(n, date_src[key]) for n, key in date_keys if date_src[key][0] in "sh"]
        dated.sort(key=lambda x: (x[1] != (asof_src, asof), x[1][0] != "s"))
        # A date range can be reloaded when every row's values depend on that row alone
        # (shared header amounts need all lines, which a header date keeps together).
        reload_date = dated[0][1] if dated and kind == "fact" and grain and not grain_expr \
            and (not alloc_map or dated[0][1][0] == "h") else None
        if fs and fs.compare_days:
            # Compare only recent rows, unless an older row can be wrong without changing.
            why = ("a bridge's weights depend on every member of the group"
                   if kind == "bridge" else
                   "it has no grain, so loaded rows are never compared" if not grain else
                   "an accumulating snapshot is updated long after its first date"
                   if ftype == "accumulating_snapshot" else
                   "current state rows can change at any age"
                   if ftype == "current_state" and not grain_expr else
                   "a snapshot each load only ever matches today's rows" if grain_expr else
                   "shared header amounts must still add up when a line arrives late"
                   if alloc_map else
                   "summed line totals change when a line arrives late"
                   if any(j.alias == "l" for j in joins) else
                   "it has no date column to go by" if not dated else "")
            if why:
                warnings.append(f"{prefix}{s.name}: 'only compare the last N days' is not used "
                                f"because {why}. Every row is compared.")
            else:
                window_days, own = fs.compare_days, dated[0][0]
                window_dates = [own] + [c.name for c in cols if c.name != own and c.silver
                                        and c.role in ("attribute", "grain") and c.src in "sh"
                                        and c.ctype.is_temporal]
                notes.append(
                    f"{prefix}{s.name}: each load compares rows whose {own} is in the last "
                    f"{window_days} days before the newest loaded one (or empty, or with "
                    "another date that recent), plus rows waiting for a late dimension "
                    "member. New rows always load. A correction to an older row is not picked "
                    "up until a full compare: clear the setting in step 2, generate again, run "
                    "the load once, then set it back.")
        gold.append(GTable(key=k, kind=kind, name=prefix + s.name, silver=s.name, columns=cols,
                           links=links, grain=grain, date_keys=date_keys, date_src=date_src,
                           joins=joins, asof=asof, asof_src=asof_src, fact_type=ftype,
                           load_mode=load_mode, grain_expr=grain_expr, allocated=alloc_map,
                           bridge_group=bridge_group, append_only=append_only,
                           zero_missing=zero_missing, window_days=window_days,
                           window_dates=window_dates, window_today=today,
                           reload_date=reload_date))

    d = Design(target=p.target, key_strategy=strategy, unknown_member=p.keys.unknown_member,
               silver=_children_first(silver), gold=gold, date_dim=any_dates,
               warnings=warnings, notes=notes, load_columns=p.output.load_columns,
               audit_dim=p.keys.audit_dim and any(g.kind in ("fact", "bridge") for g in gold),
               shared=shared)
    upper = bool(p.naming and p.naming.standard == "upper")
    back = {v: k for k, v in reversed(p.naming.abbreviations.items())} \
        if p.naming and p.naming.shorten else {}
    if upper or back:
        d = _restyle_columns(d, upper, back)
    security.protect(d, full)
    # After the renaming, so the SELECT spells every column the way the silver view does.
    from .sqlgen import unfiltered_select       # sqlgen imports this module
    for s in d.silver:
        if any(r.enabled and r.kind == "filter" and r.table == s.key for r in p.rules):
            s.unfiltered = unfiltered_select(s, p.rules)
    return d


# Columns every warehouse has under the same name, whatever the standard.
FIXED_COLUMNS = {"effective_from", "effective_to", "is_current", "audit_key", "date_key",
                 "is_deleted"}
# Fields that name tables, views, sources or source columns, not warehouse columns.
_NOT_COLUMNS = {
    SCol: {"bronze", "rule_id", "expr_of", "fold", "match"}, GCol: {"role", "src"},
    Member: {"view"},
    STable: {"key", "source", "schema_name", "table", "bronze_name", "name", "bronze_columns",
             "folds", "extract", "casts", "rule_abbr", "unfiltered"},
    Link: {"dim", "role", "unknown_value", "unknown_values", "src", "src_silver", "own_view"},
    Join: {"alias", "silver", "src"},
    GTable: {"key", "kind", "name", "silver", "asof_src", "fact_type", "load_mode", "mini",
             "mini_of", "history", "date_src", "grain_expr", "window_today", "reload_date"},
}


def _restyle_columns(d: Design, upper: bool, short: dict[str, str]) -> Design:
    """Capitals (UPPER_CASE standard) and your short words, in one pass at the end so the rules
    above only ever see one spelling. A column must be spelled alike everywhere: Fabric
    Warehouse tells ID and id apart. Step 3 already shortened the source columns, and a name
    you typed there stays as typed; this pass shortens the names made here (customer_sk)."""
    typed = {c.name for s in d.views for c in s.columns if c.bronze and not c.expr_of}
    # A source column that happens to be called is_deleted follows the standard like any other.
    own_flag = {"is_deleted"} & {c.name for s in d.views for c in s.columns}
    every = {c.name for t in d.views + d.gold for c in t.columns}
    styled: dict[str, str] = {}
    for n in every if short else ():
        new = "_".join(short.get(w, w) for w in n.split("_"))
        if n not in typed and n not in FIXED_COLUMNS and new not in every and \
                new not in styled.values():
            styled[n] = new

    def name(n: str) -> str:
        n = styled.get(n, n)
        return n.upper() if upper and n not in FIXED_COLUMNS - own_flag else n

    def sql(e: str) -> str:         # quoted names; the ones before a dot are table aliases
        return re.sub(r'"([^"]+)"(\.?)', lambda m: m.group(0) if m.group(2) else
                      f'"{name(m.group(1))}"', e)

    def walk(v, field_name: str = ""):
        if isinstance(v, str):
            return sql(v) if field_name == "expr" else name(v)
        if isinstance(v, CType):
            return v
        if isinstance(v, (list, tuple)):
            return type(v)(walk(x, field_name) for x in v)
        if isinstance(v, dict):
            return {name(k): walk(x, field_name) for k, x in v.items()}
        if isinstance(v, GCol) and v.role == "deleted":
            return v                    # the warehouse's own column keeps its fixed name
        if dataclasses.is_dataclass(v):
            skip = _NOT_COLUMNS[type(v)]
            new = {f.name: walk(getattr(v, f.name), f.name) for f in dataclasses.fields(v)
                   if f.name not in skip}
            if isinstance(v, SCol) and v.fold:
                new["fold"] = (v.fold[0], name(v.fold[1]))
            if isinstance(v, STable):
                new["folds"] = [(a, view, name(fk), name(pk)) for a, view, fk, pk in v.folds]
            if isinstance(v, GTable):
                new["date_src"] = {name(k): (a, c if a == "=" else name(c))
                                   for k, (a, c) in v.date_src.items()}
                new["grain_expr"] = {name(k): e for k, e in v.grain_expr.items()}
                if v.reload_date:
                    new["reload_date"] = (v.reload_date[0], name(v.reload_date[1]))
            return dataclasses.replace(v, **new)
        return v
    return dataclasses.replace(d, silver=walk(d.silver), gold=walk(d.gold),
                               shared=walk(d.shared))


# ---------------------------------------------------------------- lookup folding
SPATIAL_OR_BLOB = ("geography", "geometry", "varbinary", "binary", "image", "hierarchyid")


def _fold_lookups(p: Project, tables: list, by_key: dict[str, STable], kinds: dict[str, str],
                  sugg: dict, notes: list[str]) -> set[str]:
    """Copy lookup columns into the dimensions that point at them.

    A lookup or dimension table L is folded into dimension D when D has a foreign key to
    L's single-column key and either L is a lookup (code/description) or D is the only
    table pointing at L. L stops being a dimension of its own when only dimensions that
    fold it point at it (no fact or bridge, no other table) and you did not set its type
    yourself. Returns the keys of tables that are no longer separate dimensions.
    """
    from .models import Schema
    schema = Schema(tables=list(tables))
    tkey = {id(t): table_key(t.source, t.schema_name, t.name) for t in tables}
    refs: dict[str, list[tuple[str, str]]] = {}         # child key -> [(parent key, column)]
    for t in tables:
        pk = tkey[id(t)]
        for c in t.columns:
            if not c.foreign_key or standardize(c.name) in AUDIT_COLUMNS:
                continue
            target = resolve_ref(schema, t, c.foreign_key.ref_table)
            if target is not None and target is not t:
                refs.setdefault(tkey[id(target)], []).append((pk, c.name))
    # Facts that link to a table through step 2 links count as users too.
    for k, sg in sugg.items():
        if kinds.get(k) in ("fact", "bridge"):
            for dl in sg.dimension_links:
                if dl.dimension_key:
                    refs.setdefault(dl.dimension_key, []).append((k, dl.column))

    plan: dict[str, list[tuple[str, str]]] = {}         # parent -> [(child, parent column)]
    for child, users in refs.items():
        if kinds.get(child) not in ("dimension", "lookup") or child not in by_key:
            continue
        cs = by_key[child]
        if len(cs.natural_key) != 1:
            continue
        parents = {u for u, _ in users}
        for parent, col in users:
            if kinds.get(parent) not in ("dimension", "lookup") or parent not in by_key:
                continue
            if kinds[child] == "lookup" or parents == {parent}:
                plan.setdefault(parent, []).append((child, col))
    if not plan:
        return set()

    done: set[str] = set()
    away: set[str] = set()

    def fold_into(parent: str, stack: tuple[str, ...] = ()) -> None:
        if parent in done or parent in stack:
            return
        for child, _ in plan.get(parent, []):
            fold_into(child, stack + (parent,))           # the lookup's own folds first
        ps = by_key[parent]
        b2s = {c.bronze: c.name for c in ps.columns if c.bronze}
        used = {c.name for c in ps.columns}
        copied: list[str] = []
        for i, (child, col) in enumerate(plan.get(parent, []), start=1):
            if child in stack or child == parent:
                continue
            cs = by_key[child]
            fk = b2s.get(col)
            if not fk:
                continue
            alias = f"f{i}"
            stem = re.sub(r"_(id|key|code|cd|num|no)$", "", fk)
            child_stem = cs.name
            src_cols = {cc.name: cc for cc in tables_by_key(tables, child).columns}
            added = []
            for c in cs.columns:
                if c.name in cs.natural_key or c.is_audit:
                    continue
                raw = src_cols.get(c.bronze) if c.bronze else None
                if raw is not None and (raw.foreign_key or raw.data_type.lower().split("(")[0]
                                        in SPATIAL_OR_BLOB):
                    continue                    # the lookup's own links; spatial / binary
                if c.fold:
                    name = c.name               # already named by its own lookup (country_name)
                else:
                    rest = c.name[len(child_stem) + 1:] if c.name.startswith(child_stem + "_") \
                        else c.name
                    # unit_package + name -> unit_package_name; status + status_description
                    # -> status_description (no doubled stem)
                    name = rest if rest == stem or rest.startswith(stem + "_") \
                        else f"{stem}_{rest}"
                while name in used:
                    name += "_2"
                used.add(name)
                ps.columns.append(SCol(name=name, ctype=c.ctype, nullable=True,
                                       fold=(alias, c.name)))
                added.append(name)
            if added:
                ps.folds.append((alias, cs.name, fk, cs.natural_key[0]))
                copied.append(f"{', '.join(added)} from {cs.table}")
        if copied:
            notes.append(f"{ps.name}: copied {'; '.join(copied)} (lookup folded in)")
        done.add(parent)

    for parent in list(plan):
        fold_into(parent)
    for child, users in refs.items():
        folders = {pa for pa, lst in plan.items() for ch, _ in lst if ch == child}
        if child in by_key and folders and {u for u, _ in users} <= folders \
                and child not in p.kind_overrides:
            away.add(child)
    if away:
        notes.append("Folded into their dimension, so no separate dimension: "
                     + ", ".join(sorted(by_key[k].table for k in away)))
    return away


def tables_by_key(tables: list, key: str):
    return next(t for t in tables if table_key(t.source, t.schema_name, t.name) == key)


def _children_first(silver: list[STable]) -> list[STable]:
    """Silver views that read other silver views (folded lookups) come after them."""
    by_name = {s.name: s for s in silver}
    out: list[STable] = []
    seen: set[str] = set()

    def visit(s: STable) -> None:
        if s.name in seen:
            return
        seen.add(s.name)
        for _, view, _, _ in s.folds:
            if view in by_name:
                visit(by_name[view])
        out.append(s)
    for s in silver:
        visit(s)
    return out
