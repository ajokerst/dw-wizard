"""The saved project: every choice made in the wizard, as one JSON document.

The front end holds this state and sends it to the design, test and output
endpoints. It never contains passwords or row data.
"""
from __future__ import annotations

import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from .models import Schema, Suggestions, TableKind

FORMAT = "dw-wizard-project"
VERSION = 1


class NamingTable(BaseModel):
    standard_name: str
    columns: dict[str, str] = Field(default_factory=dict)


class Naming(BaseModel):
    tables: dict[str, NamingTable] = Field(default_factory=dict)
    collisions: list[dict] = Field(default_factory=list)
    standard: Literal["readable", "house", "dbt", "upper"] = "readable"   # see naming.STANDARDS
    abbreviations: dict[str, str] = Field(default_factory=dict)     # yours: short -> full word
    shorten: bool = False       # use your list the other way too: full word -> short

    @field_validator("abbreviations")
    @classmethod
    def _words_only(cls, v: dict[str, str]) -> dict[str, str]:
        # They become parts of identifiers, so only letters and digits.
        return {k: w for k, w in v.items()
                if re.fullmatch(r"[A-Za-z0-9]+", k) and re.fullmatch(r"[A-Za-z0-9]+", w)}


class ScdChoice(BaseModel):
    type: int = 1
    tracked: list[str] = Field(default_factory=list)
    effective_column: Optional[str] = None      # source column giving the change date (SQL + dbt)
    mini: list[str] = Field(default_factory=list)   # columns moved to a mini-dimension


class SourceInfo(BaseModel):
    """How a source was loaded, so step 5 knows where sample rows come from."""
    kind: Literal["csv", "db", "json", "demo", "file", "rest"]
    connection: Optional[dict[str, Any]] = None     # db only, password removed
    # rest only: base_url, sign-in without its secret, endpoints and table mappings
    rest: Optional[dict[str, Any]] = None
    entity: Optional[str] = None                    # json only
    files: Optional[dict[str, dict[str, str]]] = None   # file: table -> {"name", "delimiter"}
    payload: Any = None                             # json only: the pasted sample

    @field_validator("connection")
    @classmethod
    def _no_secrets(cls, v: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """A hand-edited file or API call must not carry a password into the outputs."""
        secret = re.compile(r"pass|pwd|secret|token|(api|access|account)_?key", re.I)

        def clean(x: Any) -> Any:
            if isinstance(x, dict):     # token_url is an address, not a token
                return {k: clean(y) for k, y in x.items()
                        if k == "token_url" or not secret.search(k)}
            if isinstance(x, str):      # server names go into comments: always one line
                return re.sub(r"[\x00-\x1f\x7f\x85\u2028\u2029]+", " ", x)
            return [clean(y) for y in x] if isinstance(x, list) else x
        return clean(v)


# ---------------------------------------------------------------- step 4b
class RuleValue(BaseModel):
    """One side of a comparison or arithmetic: a column or a typed-in value."""
    column: Optional[str] = None
    value: Optional[str] = None


class Rule(BaseModel):
    """Point-and-click business rule, applied in silver.

    kind:
      filter      keep rows where <column> <op> <value>
      default     replace NULL in <column> with <value>
      clean_text  trim / upper / lower <column>
      map_values  CASE <column> WHEN from THEN to ... ELSE (keep | else_value)
      derive      <output> = <left> <op> <right>   (op: + - * /)
      combine     <output> = columns joined with <separator>
    """
    id: str
    table: str                                  # source.schema.table (lowercase)
    kind: Literal["filter", "default", "clean_text", "map_values", "derive", "combine"]
    column: Optional[str] = None                # source column name
    op: Optional[str] = None
    value: Optional[str] = None
    values: list[str] = Field(default_factory=list)          # filter in / not in
    actions: list[Literal["trim", "upper", "lower"]] = Field(default_factory=list)
    mappings: list[dict[str, str]] = Field(default_factory=list)  # [{"from":..,"to":..}]
    else_value: Optional[str] = None            # map_values: None keeps original
    output: Optional[str] = None                # derive / combine / map_values new column
    left: Optional[RuleValue] = None
    right: Optional[RuleValue] = None
    columns: list[str] = Field(default_factory=list)          # combine
    separator: str = " "
    enabled: bool = True


class KeySettings(BaseModel):
    strategy: Literal["identity", "hash"] = "identity"
    unknown_member: bool = True
    dedupe_silver: bool = True              # keep one row per natural key / grain
    fold_lookups: bool = True               # copy lookup columns into the dimension using them
    junk_dims: bool = True                  # 2+ yes/no or code flags on a fact -> one junk dim
    readable_dims: bool = True              # dims: empty text -> 'Unknown', flags -> Yes/No
    audit_dim: bool = False                 # gold.dim_audit: one row per load; facts get its key
    # Dimension rows that left a full-copy source, or that a filter rule removes, stay and get
    # is_deleted = true. Old facts still point at them.
    mark_deleted: bool = True
    time_zone: str = "UTC"                  # whose "today" a snapshot date uses (IANA name)


# ---------------------------------------------------------------- step 2: one thing, many sources
class SharedMember(BaseModel):
    """One source's table of something several sources keep."""
    table: str                              # source.schema.table (lowercase)
    match: list[str] = Field(default_factory=list)      # its columns that recognize a record
    # Its columns that mean the same as a column with another name in the first table.
    columns: dict[str, str] = Field(default_factory=dict)   # own column -> the first table's


class SharedTable(BaseModel):
    """Customers in the CRM and in the ERP: one dimension. The first table wins where both
    have a value."""
    id: str
    name: str                               # "customer" gives gold.dim_customer
    members: list[SharedMember] = Field(default_factory=list)
    ignore_punctuation: bool = False        # AB-12 34 matches AB1234
    on: bool = True


class FactSettings(BaseModel):
    asof_column: Optional[str] = None       # source column used for SCD2 lookups
    # Overrides the rules' fact type (step 2).
    fact_type: Optional[Literal["transaction", "periodic_snapshot", "accumulating_snapshot",
                                "current_state", "factless"]] = None
    snapshot_each_load: bool = False        # current state: keep one row per load date
    append_only: bool = False               # event log: rows never change once loaded
    # Row gone from a full-copy source. None: stock levels go to zero, other facts keep it.
    on_missing: Optional[Literal["keep", "zero"]] = None
    # Only compare rows this recent (by the fact's own date) on each load. None: every row.
    compare_days: Optional[int] = Field(default=None, ge=1)
    bridge_group: Optional[str] = None      # bridges: source column whose members share weight 1


# ---------------------------------------------------------------- step 6
class Check(BaseModel):
    id: str
    table: str                              # gold or silver table name, e.g. gold.dim_customer
    kind: Literal["not_null", "unique", "relationship", "accepted_values", "range",
                  "freshness", "row_count", "condition", "sums_to_one", "converts", "complete"]
    columns: list[str] = Field(default_factory=list)   # sums_to_one: value, then group
    ref_table: Optional[str] = None         # relationship
    ref_column: Optional[str] = None
    values: list[str] = Field(default_factory=list)       # accepted_values
    min: Optional[str] = None               # range / row_count
    max: Optional[str] = None
    max_age_days: Optional[int] = None      # freshness
    op: Optional[str] = None                # condition: rows must satisfy column op value
    value: Optional[str] = None
    severity: Literal["error", "warn"] = "error"
    origin: Literal["auto", "user"] = "auto"
    enabled: bool = True
    description: str = ""
    # clean consistent conformed current comprehensive. None: by kind (dq.AREA_OF).
    area: Optional[Literal["clean", "consistent", "conformed", "current",
                           "comprehensive"]] = None

    @field_validator("id")
    @classmethod
    def _safe_id(cls, v: str) -> str:
        # The id names dbt test files and is written into SQL and notebooks.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", v):
            raise ValueError("check id may only hold letters, digits, _ and -")
        return v

    @field_validator("description")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return " ".join(v.split())      # it goes into one-line SQL and Python comments


# ---------------------------------------------------------------- step 6b: metrics
class MetricFilter(BaseModel):
    """Only count rows where <column> <op> <value>. Same operators as a filter rule."""
    column: str                             # gold.fact column, or dim_customer.city through its link
    op: str = "="
    value: Optional[str] = None
    values: list[str] = Field(default_factory=list)


class Metric(BaseModel):
    """A named number the business uses, defined once and reused in SQL and Power BI."""
    id: str
    name: str                               # as people say it: "On-time %"
    kind: Literal["sum", "average", "min", "max", "count", "count_distinct", "ratio",
                  "difference"] = "sum"
    table: str = ""                         # gold fact, e.g. fact_load (empty for ratio, difference)
    column: Optional[str] = None            # gold column (not for count)
    filters: list[MetricFilter] = Field(default_factory=list)      # all must hold
    top: Optional[str] = None               # ratio: top / bottom. difference: top - bottom
    bottom: Optional[str] = None            # IDs of other metrics
    format: Literal["whole", "number", "currency", "percent"] = "number"
    description: str = ""
    enabled: bool = True


class Question(BaseModel):
    """What someone wants to know, and what the design needs to answer it."""
    id: str
    text: str                               # "Which customers are losing us money?"
    metrics: list[str] = Field(default_factory=list)        # metric IDs
    by: list[str] = Field(default_factory=list)     # dim_customer.customer_name, dim_date.month


# ---------------------------------------------------------------- step 4c: privacy and access
class ColumnPrivacy(BaseModel):
    """What to do with a source column that holds personal data."""
    table: str                              # source.schema.table (lowercase)
    column: str                             # source column name
    action: Literal["undecided", "remove", "keep", "not_personal"] = "undecided"
    kind: str = ""                          # email, phone, name, ...: why it was flagged
    roles: list[str] = Field(default_factory=list)      # keep: role IDs that see the real value
    encrypt: bool = False                   # keep: store it encrypted


class RowAccess(BaseModel):
    """A role sees only the fact rows of some members of a dimension."""
    dimension: str                          # gold dimension, e.g. dim_customer
    column: str                             # its column, e.g. region
    values: list[str] = Field(default_factory=list)     # fixed values for everyone in the role
    by_user: bool = False                   # true: looked up per person in a mapping table


class AccessRole(BaseModel):
    id: str
    name: str                               # "Sales team"
    members: list[str] = Field(default_factory=list)    # Entra group or user names
    tables: list[str] = Field(default_factory=list)     # gold tables; empty = all of gold
    rows: list[RowAccess] = Field(default_factory=list)


class SecuritySettings(BaseModel):
    limit_tables: bool = False              # roles read only the tables they list
    limit_rows: bool = False                # roles see only the rows they list
    roles: list[AccessRole] = Field(default_factory=list)
    columns: list[ColumnPrivacy] = Field(default_factory=list)


# ---------------------------------------------------------------- step 6c: data contracts
class SourcePromise(BaseModel):
    """What one source system promises. Checked on bronze before gold is loaded."""
    owner: str = ""                         # team or person to ask
    contact: str = ""                       # email or channel
    on_break: Literal["stop", "warn"] = "stop"      # stop: gold is not loaded
    # How old the data may be. Asked in step 6, which checks the facts after every load. A data
    # contract (step 6c) also checks each table that says when a row changed, before gold.
    max_age_days: Optional[int] = Field(default=None, ge=1)
    any_age: bool = False                   # asked and answered: never check its age


class TablePromise(BaseModel):
    """Changes to the suggested promises of one source table (key: table key)."""
    never_empty: Optional[list[str]] = None     # source columns. None: the suggested ones
    unique: bool = True                     # the key appears once (full copies only)
    min_rows: Optional[int] = Field(default=1, ge=0)    # rows bronze must hold
    allowed: dict[str, list[str]] = Field(default_factory=dict)     # column -> allowed values


class PublishedContract(BaseModel):
    """The warehouse contract as people were last told: what the next one is compared with."""
    version: str
    published_on: str = ""
    items: list[list[str]] = Field(default_factory=list)    # [kind, item, definition]


class ContractSettings(BaseModel):
    on: bool = False
    owner: str = ""                         # who answers for the warehouse
    contact: str = ""
    purpose: str = ""                       # what the tables are for
    refresh_hours: Optional[int] = Field(default=None, ge=1)    # a good load at least this often
    tables: Optional[list[str]] = None      # promised gold tables. None: every fact and dimension
    sources: dict[str, SourcePromise] = Field(default_factory=dict)
    promises: dict[str, TablePromise] = Field(default_factory=dict)
    published: Optional[PublishedContract] = None


class OutputSettings(BaseModel):
    output: Literal["sql", "dbt", "pipeline"] = "sql"
    dq_framework: Optional[str] = None      # default follows the output
    project_name: str = "dw_wizard"
    # Bronze tables also record the run, the file and the time each row came from.
    load_columns: bool = False
    file_folders: bool = False      # pipelines: Input -> Archived, or UnProcessed on failure
    failure_alert: bool = True      # pipelines: post to a webhook when a step fails
    power_bi: bool = False          # a Power BI project (semantic model) in the zip
    alert_to: str = ""              # email addresses for failures, separated by ;
    daily_at: Optional[str] = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    automation: Literal["none", "github", "azure_devops"] = "none"  # file that calls deploy
    external_tables: bool = False   # SQL Server: read Azure SQL sources through external tables
    stop_on_failed_checks: bool = True  # pipelines: a failed "error" check fails the run
    # Changes-only database sources: re-read this many minutes before the newest row in bronze,
    # so a row saved late is not missed. Silver drops the repeats.
    copy_overlap_minutes: int = Field(default=10, ge=0)
    # Remove older copies of a row from bronze after this many days. None: keep everything.
    # The newest copy of every row always stays.
    bronze_keep_days: Optional[int] = Field(default=None, ge=0)
    missing_rows: bool = True       # a script that lists source keys missing from the warehouse


class Project(BaseModel):
    format: str = FORMAT
    version: int = VERSION
    name: str = "dw_wizard"
    schema_: Schema = Field(default_factory=Schema, alias="schema")
    sources: dict[str, SourceInfo] = Field(default_factory=dict)
    suggestions: Optional[Suggestions] = None
    kind_overrides: dict[str, TableKind] = Field(default_factory=dict)
    # Header/line pairs, keyed by the line table key. Missing = "line".
    grain_choices: dict[str, Literal["line", "allocate", "header", "both", "separate"]] = Field(
        default_factory=dict)
    naming: Optional[Naming] = None
    scd: dict[str, ScdChoice] = Field(default_factory=dict)
    target: Literal["tsql", "fabric", "spark", "duckdb"] = "tsql"
    keys: KeySettings = Field(default_factory=KeySettings)
    facts: dict[str, FactSettings] = Field(default_factory=dict)
    shared: list[SharedTable] = Field(default_factory=list)
    # What each load of a source puts in bronze. "full": bronze is emptied and refilled with
    # every row, so a missing row was deleted. "changes" (default, the safe one): new and
    # changed rows are added to what bronze holds, so a missing row means nothing.
    extracts: dict[str, Literal["full", "changes"]] = Field(default_factory=dict)
    # Column that says which copy of a row is newest, per table key. Missing = found by name.
    latest_columns: dict[str, str] = Field(default_factory=dict)
    rules: list[Rule] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    metrics: list[Metric] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    contracts: ContractSettings = Field(default_factory=ContractSettings)
    output: OutputSettings = Field(default_factory=OutputSettings)

    model_config = {"populate_by_name": True}
