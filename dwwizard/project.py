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
    kind: Literal["csv", "db", "json", "demo", "file"]
    connection: Optional[dict[str, Any]] = None     # db only, password removed
    entity: Optional[str] = None                    # json only
    files: Optional[dict[str, dict[str, str]]] = None   # file: table -> {"name", "delimiter"}
    payload: Any = None                             # json only: the pasted sample

    @field_validator("connection")
    @classmethod
    def _no_secrets(cls, v: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """A hand-edited file or API call must not carry a password into the outputs."""
        if v is None:
            return None
        secret = re.compile(r"pass|pwd|secret|token|(api|access|account)_?key", re.I)
        return {k: x for k, x in v.items() if not secret.search(k)}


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
    time_zone: str = "UTC"                  # whose "today" a snapshot date uses (IANA name)


class FactSettings(BaseModel):
    asof_column: Optional[str] = None       # source column used for SCD2 lookups
    # Overrides the rules' fact type (step 2).
    fact_type: Optional[Literal["transaction", "periodic_snapshot", "accumulating_snapshot",
                                "current_state", "factless"]] = None
    snapshot_each_load: bool = False        # current state: keep one row per load date
    append_only: bool = False               # event log: rows never change once loaded
    # Row gone from a full-copy source. None: stock levels go to zero, other facts keep it.
    on_missing: Optional[Literal["keep", "zero"]] = None
    bridge_group: Optional[str] = None      # bridges: source column whose members share weight 1


# ---------------------------------------------------------------- step 6
class Check(BaseModel):
    id: str
    table: str                              # gold or silver table name, e.g. gold.dim_customer
    kind: Literal["not_null", "unique", "relationship", "accepted_values", "range",
                  "freshness", "row_count", "condition", "sums_to_one", "converts"]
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


class OutputSettings(BaseModel):
    output: Literal["sql", "dbt", "pipeline"] = "sql"
    dq_framework: Optional[str] = None      # default follows the output
    project_name: str = "dw_wizard"
    # Bronze tables also record the run, the file and the time each row came from.
    load_columns: bool = False
    file_folders: bool = False      # pipelines: Input -> Archived, or UnProcessed on failure
    failure_alert: bool = False     # pipelines: post to a webhook when a step fails
    external_tables: bool = False   # SQL Server: read Azure SQL sources through external tables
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
    # What each load of a source puts in bronze. "full": bronze is emptied and refilled with
    # every row, so a missing row was deleted. "changes" (default, the safe one): new and
    # changed rows are added to what bronze holds, so a missing row means nothing.
    extracts: dict[str, Literal["full", "changes"]] = Field(default_factory=dict)
    # Column that says which copy of a row is newest, per table key. Missing = found by name.
    latest_columns: dict[str, str] = Field(default_factory=dict)
    rules: list[Rule] = Field(default_factory=list)
    checks: list[Check] = Field(default_factory=list)
    output: OutputSettings = Field(default_factory=OutputSettings)

    model_config = {"populate_by_name": True}
