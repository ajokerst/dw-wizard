"""Choices the wizard offers: SCD types, outputs, DQ frameworks, targets."""
from __future__ import annotations

SCD_TYPES = [
    {"type": 0, "name": "Retain original",
     "what": "Value never changes after first load.",
     "use_when": "Original values matter, e.g. original credit score, signup date."},
    {"type": 1, "name": "Overwrite",
     "what": "Update the value in place. No history.",
     "use_when": "Corrections, or attributes nobody reports on historically."},
    {"type": 2, "name": "Add new row",
     "what": "New row per change with effective_from, effective_to, is_current.",
     "use_when": "Facts must join to the value that was true at the time."},
    {"type": 3, "name": "Add previous-value column",
     "what": "Keep current and prior value side by side in one row.",
     "use_when": "Only the last change matters, e.g. a one-time reorg."},
    {"type": 4, "name": "History table",
     "what": "The dimension keeps only current values; every version also goes to a "
             "separate dim_x_history table. (Kimball's own Type 4 is the mini-dimension: "
             "pick mini-dimension columns on any type below.)",
     "use_when": "Most reports want current values, but an audit or an analyst needs the "
                 "full change history."},
    {"type": 5, "name": "Mini-dimension + current profile key (4 + 1)",
     "what": "Fast-changing columns live in a mini-dimension of the combinations seen; facts "
             "get its key as of load, and the dimension carries the current profile key, "
             "overwritten in place.",
     "use_when": "Big dimensions (customers, patients) whose bands or scores change often, "
                 "and reports want both the profile at the time and the current one."},
    {"type": 6, "name": "Hybrid (1 + 2 + 3)",
     "what": "Type 2 rows plus a current-value column overwritten on every row.",
     "use_when": "Reports need both as-was and as-is views of one attribute."},
    {"type": 7, "name": "Dual keys (Type 2 + durable key)",
     "what": "Type 2 rows plus a durable key that stays the same across versions. Facts get "
             "both keys: the version key (as was) and the durable key, which joins to the "
             "dim_x_current view (as is).",
     "use_when": "Reports must switch between history as it was and as it is today without "
                 "rewriting facts."},
]

OUTPUTS = {
    "sql": "SQL scripts (DDL + load procedures)",
    "dbt": "dbt project (models, snapshots, tests)",
    "pipeline": "Pipeline definitions (ADF / Fabric)",
}

TARGETS = {
    "tsql": "Azure SQL / SQL Server",
    "fabric": "Fabric Warehouse",
    "spark": "Fabric Lakehouse (Spark SQL / Delta)",
    "duckdb": "Generic / DuckDB",
}

# First item is the default for that output.
DQ_FRAMEWORKS = {
    "dbt": ["dbt_tests", "great_expectations"],
    "sql": ["sql_checks", "great_expectations"],
    "pipeline": ["sql_checks", "great_expectations"],
}


def dq_options(output: str) -> list[str]:
    if output not in DQ_FRAMEWORKS:
        raise ValueError(f"Unknown output '{output}'. Choose from {sorted(OUTPUTS)}")
    return DQ_FRAMEWORKS[output]


def all_options() -> dict:
    return {"scd_types": SCD_TYPES, "outputs": OUTPUTS, "targets": TARGETS,
            "dq_frameworks": DQ_FRAMEWORKS, "design_doc": "always included"}
