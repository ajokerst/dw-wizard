"""Core data models shared by every wizard step."""
from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


def one_line(value: str) -> str:
    """Names are copied into generated SQL and Python, often in comments: a line break
    there would turn the rest of the name into code."""
    if any(ord(ch) < 32 or ch in "\x7f\x85\u2028\u2029" for ch in value):
        raise ValueError(f"name has a line break or control character: {value!r}")
    return value


class ForeignKey(BaseModel):
    ref_table: str
    ref_column: str
    inferred: bool = False          # True when guessed from names, not declared
    role: Optional[str] = None      # e.g. "origin" for origin_location_id


class Column(BaseModel):
    name: str
    data_type: str                  # the type the warehouse uses (silver and gold)
    # What the source and bronze really hold, when silver converts it (text -> date).
    source_type: Optional[str] = None
    nullable: bool = True
    is_primary_key: bool = False
    foreign_key: Optional[ForeignKey] = None
    ordinal: int = 0

    _one_line = field_validator("name", "data_type", "source_type")(
        lambda v: v if v is None else one_line(v))


class Table(BaseModel):
    source: str = "default"
    schema_name: str = "dbo"
    name: str
    columns: list[Column] = Field(default_factory=list)

    _one_line = field_validator("source", "schema_name", "name")(one_line)

    @property
    def full_name(self) -> str:
        return f"{self.source}.{self.schema_name}.{self.name}"

    @property
    def primary_key(self) -> list[Column]:
        return [c for c in self.columns if c.is_primary_key]


class Schema(BaseModel):
    """The bronze layer: every source table the user brought in."""
    tables: list[Table] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    def get(self, name: str) -> Optional[Table]:
        for t in self.tables:
            if t.name.lower() == name.lower():
                return t
        return None


class TableKind(str, Enum):
    FACT = "fact"
    DIMENSION = "dimension"
    LOOKUP = "lookup"        # small code/description dimension
    BRIDGE = "bridge"        # many-to-many link table
    UNKNOWN = "unknown"
    EXCLUDE = "exclude"      # left out of the warehouse entirely (settings, sensor feeds...)


class DimLink(BaseModel):
    column: str
    dimension: str
    dimension_key: Optional[str] = None     # resolved source.schema.table
    dim_column: Optional[str] = None        # column referenced in the dimension (for composite keys)
    role: Optional[str] = None
    inferred: bool = False


class TableSuggestion(BaseModel):
    key: str = ""                           # source.schema.table, unique
    source: str = ""
    table: str
    kind: TableKind
    confidence: float                       # 0..1
    proposed_name: str                      # e.g. fact_orders, dim_customer
    reasons: list[str] = Field(default_factory=list)
    grain: list[str] = Field(default_factory=list)          # facts
    measures: list[str] = Field(default_factory=list)       # facts
    measure_additivity: dict[str, str] = Field(default_factory=dict)  # additive | semi_additive | non_additive
    # facts: transaction | periodic_snapshot | accumulating_snapshot | current_state | factless
    fact_type: Optional[str] = None
    dimension_links: list[DimLink] = Field(default_factory=list)
    degenerate_dims: list[str] = Field(default_factory=list)
    natural_key: list[str] = Field(default_factory=list)    # dims
    suggested_scd: Optional[int] = None                     # dims: 1 or 2 by default
    scd_tracked: list[str] = Field(default_factory=list)    # columns that trigger history
    scores: dict[str, float] = Field(default_factory=dict)
    history_of: Optional[str] = None        # key of the table this is a history copy of


class HeaderLine(BaseModel):
    """A header fact and its line table, e.g. Invoices + InvoiceLines."""
    header: str                             # table key
    line: str                               # table key
    header_table: str
    line_table: str
    line_column: str                        # line column pointing at the header
    header_column: str                      # header key it points at
    header_measures: list[str] = Field(default_factory=list)   # amounts only on the header


class Suggestions(BaseModel):
    tables: list[TableSuggestion]
    header_lines: list[HeaderLine] = Field(default_factory=list)
    add_date_dimension: bool
    bus_matrix: dict[str, list[str]]        # fact -> list of dims
    notes: list[str] = Field(default_factory=list)
