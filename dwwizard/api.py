"""FastAPI backend for the wizard. Run: uvicorn dwwizard.api:app --reload"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import dataclasses
import re
from typing import Optional

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, coltypes, compare, dq, llm_detect, llm_refine
from .config import config_file, sample_rows, settings
from .design import DEFAULT_KEY_STRATEGY, KEY_STRATEGIES, TIME_ZONES, build_design
from .ingest.csv_schema import SchemaCsvError, parse_csv_file, parse_csv_text
from .ingest.db_metadata import ConnectionRequest, read_schema
from .ingest import data_file
from .ingest.json_source import infer_from_json
from .lineage import lineage_html
from .models import Schema, Suggestions
from .naming import (STANDARDS, lint_column, parse_abbreviations,
                     standardize_schema_names)
from .options import all_options
from .output import _hdr, build_bundle, bundle_files
from .project import Check, Naming, Project
from .security import LocalOnly
from .sample import SampleTable, TestReport, json_rows, parse_sample_csv, pull_live, run_test
from .sqlgen import describe_rule, silver_views
from .suggest import column_prefix, suggest

app = FastAPI(title="DW Wizard", version=__version__)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173"],
                   allow_methods=["*"], allow_headers=["*"])
app.add_middleware(LocalOnly)


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "version": __version__}


@app.get("/api/options")
def options() -> dict:
    """SCD types, outputs, targets and DQ frameworks the wizard offers."""
    return all_options()


# ---------------------------------------------------------------- step 1: bronze
@app.post("/api/bronze/csv", response_model=Schema)
async def upload_csv(file: UploadFile = File(...), source: str = "default") -> Schema:
    """Load a CSV of table schemas."""
    try:
        text = (await file.read()).decode("utf-8-sig")
        return parse_csv_text(text, default_source=source)
    except (SchemaCsvError, UnicodeDecodeError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/bronze/connect", response_model=Schema)
def connect(req: ConnectionRequest) -> Schema:
    """Read table metadata from a live database. Read only."""
    try:
        return read_schema(req)
    except ImportError as e:
        raise HTTPException(status_code=501, detail=f"Driver not installed: {e}")
    except Exception as e:  # driver errors vary by engine
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}")


class JsonSourceRequest(BaseModel):
    name: str
    payload: Any
    source: str = "api"


@app.post("/api/bronze/json", response_model=Schema)
def json_source(req: JsonSourceRequest) -> Schema:
    """Infer tables from a sample API response."""
    try:
        return infer_from_json(req.name, req.payload, req.source)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class DataFileResult(BaseModel):
    schema_: Schema = Field(alias="schema")
    samples: dict[str, SampleTable]
    types: coltypes.TypeReport
    files: dict[str, dict[str, str]]        # table -> file name, delimiter or sheet

    model_config = {"populate_by_name": True}


@app.post("/api/bronze/datafile", response_model=DataFileResult)
async def upload_data_file(file: UploadFile = File(...), source: str = "files") -> DataFileResult:
    """Start from a CSV or Excel file: tables, a first slice of rows, and suggested types."""
    name = file.filename or "data.csv"
    try:
        schema, rows, whole, files = data_file.load(name, await file.read(), source)
    except (data_file.DataFileError, ValueError) as e:
        raise _bad(e)
    everything = {k: SampleTable(columns=c, rows=r) for k, (c, r) in rows.items()}
    report = coltypes.from_samples(schema, everything, complete=whole)
    limit = settings()["sample"]["rows_max"]
    return DataFileResult(
        schema=schema, types=report, files=files,
        samples={k: SampleTable(columns=t.columns, rows=t.rows[:limit]) for k, t
                 in everything.items()})


# ---------------------------------------------------------------- step 1: column types
class TypesRequest(BaseModel):
    schema_: Schema = Field(alias="schema")
    connection: Optional[ConnectionRequest] = None      # a live source, password for this call
    full_scan: bool = False                             # read every row, not a sample
    samples: dict[str, SampleTable] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}


@app.post("/api/types", response_model=coltypes.TypeReport)
def suggest_column_types(req: TypesRequest) -> coltypes.TypeReport:
    """Better types for text columns, from sample rows or a read-only scan. Counts only."""
    try:
        if req.connection is None:
            return coltypes.from_samples(req.schema_, req.samples)
        if req.full_scan:
            return coltypes.scan(req.connection, req.schema_)
        mine = [(t.schema_name, t.name) for t in req.schema_.tables
                if t.source == req.connection.source_name]
        rows = settings()["sample"]["rows_max"]
        return coltypes.from_samples(req.schema_, pull_live(req.connection, mine,
                                                            min(rows, 1000)))
    except ImportError as e:
        raise HTTPException(status_code=501, detail=f"Driver not installed: {e}")
    except Exception as e:  # driver errors vary by engine
        raise _bad(e)


# ---------------------------------------------------------------- step 2: LLM review
class LlmDetectRequest(BaseModel):
    schema_: Optional[Schema] = Field(default=None, alias="schema")
    suggestions: Optional[Suggestions] = None
    custom_url: Optional[str] = None
    custom_key: Optional[str] = None      # used for this call only, never stored

    model_config = {"populate_by_name": True}


@app.post("/api/llm/detect", response_model=llm_detect.Detection)
def llm_find(req: LlmDetectRequest) -> llm_detect.Detection:
    """Local LLM runtimes, their models, and the recommended one for the review."""
    tokens = llm_refine.prompt_tokens(req.schema_, req.suggestions) \
        if req.schema_ is not None and req.suggestions is not None else 0
    return llm_detect.detect(req.custom_url, req.custom_key, prompt_tokens=tokens)


class LlmReviewRequest(BaseModel):
    schema_: Schema = Field(alias="schema")
    suggestions: Suggestions
    target: Optional[llm_refine.LlmTarget] = None   # None: Anthropic if a key is set
    kind_overrides: dict[str, str] = Field(default_factory=dict)    # your step 2 changes
    grain_choices: dict[str, str] = Field(default_factory=dict)

    model_config = {"populate_by_name": True}


@app.post("/api/llm/review")
def llm_review(req: LlmReviewRequest) -> dict:
    """Review the current suggestions (with your edits). Sends metadata only."""
    return llm_refine.refine(req.schema_, req.suggestions, req.target,
                             req.kind_overrides, req.grain_choices)


# ---------------------------------------------------------------- step 2: model
class SuggestResponse(BaseModel):
    suggestions: Suggestions
    llm: dict


@app.post("/api/suggest", response_model=SuggestResponse)
def suggest_model(schema: Schema, use_llm: bool = False) -> SuggestResponse:
    """Facts, dims, lookups, bridges and a bus matrix."""
    result = suggest(schema)
    review = llm_refine.refine(schema, result) if use_llm else \
        {"enabled": False, "changes": [], "grain": [], "questions": []}
    return SuggestResponse(suggestions=result, llm=review)


# ---------------------------------------------------------------- step 3: naming
@app.post("/api/standardize")
def standardize_names(schema: Schema) -> dict:
    """Proposed silver/gold names plus collisions to resolve."""
    return standardize_schema_names({t.full_name: [c.name for c in t.columns]
                                     for t in schema.tables})


class NamingRequest(BaseModel):
    schema_: Schema = Field(alias="schema")
    standard: Literal["readable", "house", "dbt", "upper"] = "house"
    abbreviations: dict[str, str] = Field(default_factory=dict)     # short -> full word
    shorten: bool = False

    model_config = {"populate_by_name": True}


@app.post("/api/naming")
def propose_names(req: NamingRequest) -> dict:
    """Every table and column renamed to the chosen standard, plus collisions."""
    return standardize_schema_names(
        {t.full_name: [(c.name, c.data_type) for c in t.columns] for t in req.schema_.tables},
        req.abbreviations, req.standard,
        {t.full_name: column_prefix(t) for t in req.schema_.tables}, req.shorten)


@app.post("/api/naming/abbreviations")
async def import_abbreviations(file: UploadFile = File(...)) -> dict:
    """Your abbreviation list (CSV: word, abbreviation) as {short: full word}."""
    data = await file.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    found, skipped = parse_abbreviations(text)
    if not found:
        raise HTTPException(status_code=400, detail="No abbreviations found. The file needs two "
                            "columns: Word and Abbreviation")
    return {"abbreviations": found, "skipped": skipped}


class LintRequest(BaseModel):
    schema_: Schema = Field(alias="schema")
    naming: Naming

    model_config = {"populate_by_name": True}


@app.post("/api/naming/check")
def check_names(req: LintRequest) -> dict[str, dict[str, str]]:
    """{table: {source column: why its name breaks the standard}}, only for names that do."""
    n = req.naming
    out: dict[str, dict[str, str]] = {}
    for t in req.schema_.tables:
        spec = next((v for k, v in n.tables.items() if k.lower() == t.full_name.lower()), None)
        for c in t.columns if spec else []:
            why = lint_column(spec.columns.get(c.name, ""), c.data_type, t.name, n.standard,
                              n.abbreviations, n.shorten)
            if why:
                out.setdefault(t.full_name, {})[c.name] = why[0]
    return out


# ---------------------------------------------------------------- settings
@app.get("/api/config")
def config() -> dict:
    """Sample size, key strategies, rule and check vocab for the UI."""
    s = settings()
    return {"version": __version__,
            "config_file": str(config_file()) if config_file() else None,
            "sample_rows": s["sample"]["rows"], "sample_rows_max": s["sample"]["rows_max"],
            "key_strategies": KEY_STRATEGIES, "default_key_strategy": DEFAULT_KEY_STRATEGY,
            "check_kinds": dq.CHECK_KINDS, "time_zones": list(TIME_ZONES),
            "naming_standards": STANDARDS, "date_dimension": s["date_dimension"]}


def _bad(e: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------- step 4b: design
def design_summary(p: Project) -> dict:
    d = build_design(p)
    _, problems = silver_views(d, p)

    def ser(obj):
        out = dataclasses.asdict(obj)
        return _stringify(out)
    return {"target": d.target, "key_strategy": d.key_strategy, "date_dim": d.date_dim,
            "silver": [ser(s) for s in d.silver], "gold": [ser(g) for g in d.gold],
            "warnings": d.warnings + problems, "notes": d.notes,
            "rules": [{"id": r.id, "text": describe_rule(r)} for r in p.rules]}


def _stringify(v):
    if isinstance(v, dict):
        if set(v) >= {"base", "length", "precision", "scale", "unicode"}:
            from .design import CType
            return str(CType(**v))
        return {k: _stringify(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_stringify(x) for x in v]
    return v


@app.post("/api/design")
def design(p: Project) -> dict:
    """The resolved silver and gold design for the current project."""
    try:
        return design_summary(p)
    except (ValueError, KeyError) as e:
        raise _bad(e)


class LineageRequest(BaseModel):
    project: Project
    theme: str = "auto"


@app.post("/api/lineage")
def lineage_page(req: LineageRequest) -> Response:
    """The clickable lineage graph for the current design, as one page."""
    try:
        return Response(lineage_html(build_design(req.project), req.project, req.theme),
                        media_type="text/html")
    except (ValueError, KeyError) as e:
        raise _bad(e)


# ---------------------------------------------------------------- step 5: sample test
class LiveSampleRequest(BaseModel):
    connection: ConnectionRequest
    tables: list[tuple[str, str]]           # (schema, table)
    rows: Optional[int] = None


@app.post("/api/sample/live", response_model=dict[str, SampleTable])
def sample_live(req: LiveSampleRequest) -> dict[str, SampleTable]:
    """First N rows per table from a live source. Read only; credentials not stored."""
    try:
        return pull_live(req.connection, req.tables, req.rows)
    except ImportError as e:
        raise HTTPException(status_code=501, detail=f"Driver not installed: {e}")
    except Exception as e:  # driver errors vary by engine
        raise _bad(e)


@app.post("/api/sample/csv", response_model=SampleTable)
async def sample_csv(file: UploadFile = File(...)) -> SampleTable:
    """One sample CSV for one table (header row = column names)."""
    try:
        return parse_sample_csv((await file.read()).decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as e:
        raise _bad(e)


class JsonSampleRequest(BaseModel):
    entity: str
    payload: Any
    source: str = "api"


@app.post("/api/sample/json", response_model=dict[str, SampleTable])
def sample_json(req: JsonSampleRequest) -> dict[str, SampleTable]:
    """Rows from the JSON sample pasted in step 1."""
    try:
        return json_rows(req.entity, req.payload, req.source)
    except ValueError as e:
        raise _bad(e)


class TestRequest(BaseModel):
    project: Project
    samples: dict[str, SampleTable] = Field(default_factory=dict)
    samples2: dict[str, SampleTable] = Field(default_factory=dict)
    use_project_checks: bool = False


@app.post("/api/test", response_model=TestReport)
def test_design(req: TestRequest) -> TestReport:
    """Build bronze, silver and gold in DuckDB from the samples and report."""
    try:
        d = build_design(req.project)
        return run_test(req.project, d, req.samples,
                        req.project.checks if req.use_project_checks else None,
                        samples2=req.samples2 or None)
    except (ValueError, KeyError) as e:
        raise _bad(e)


# ---------------------------------------------------------------- step 6: data quality
class DqSuggestRequest(BaseModel):
    project: Project
    sample_values: dict[str, list[str]] = Field(default_factory=dict)


@app.post("/api/dq/suggest", response_model=list[Check])
def dq_suggest(req: DqSuggestRequest) -> list[Check]:
    """Default checks for the current design."""
    try:
        return dq.suggest_checks(build_design(req.project), req.sample_values)
    except (ValueError, KeyError) as e:
        raise _bad(e)


# ---------------------------------------------------------------- step 7: output
class OutputRequest(BaseModel):
    project: Project
    report: Optional[TestReport] = None


@app.post("/api/output/files")
def output_files(req: OutputRequest) -> dict:
    """Every generated file, for preview."""
    try:
        return {"files": bundle_files(req.project, req.report)}
    except (ValueError, KeyError) as e:
        raise _bad(e)


@app.post("/api/output/zip")
def output_zip(req: OutputRequest) -> Response:
    """The deliverable as a zip download."""
    try:
        data, _ = build_bundle(req.project, req.report)
    except (ValueError, KeyError) as e:
        raise _bad(e)
    # HTTP headers are Latin-1: keep the download name to plain ASCII.
    name = re.sub(r"[^A-Za-z0-9 ._-]", "_", req.project.output.project_name or "") or "dw_wizard"
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}.zip"'})


class CompareRequest(BaseModel):
    project: Project
    connection: ConnectionRequest


@app.post("/api/compare")
def compare_warehouse(req: CompareRequest) -> dict:
    """The design against a warehouse that exists: what differs, and a script to catch up."""
    try:
        d = build_design(req.project)
        if req.project.output.output == "dbt":
            raise ValueError("dbt builds and changes its own tables. Compare is for the SQL and "
                             "pipeline outputs")
        got = compare.compare(d, req.connection)
    except ImportError as e:
        raise HTTPException(status_code=501, detail=f"Driver not installed: {e}")
    except Exception as e:  # driver errors vary by engine
        raise _bad(e)
    text = compare.script(got, _hdr(d.target, "Brings an existing warehouse up to this design."),
                          d.target)
    return {**got.model_dump(), "sql": text, "changes": bool(got.sql)}


# ---------------------------------------------------------------- demo + UI
PKG = Path(__file__).resolve().parent          # demo files and the built UI ship inside


@app.get("/api/samples/logistics/data", response_model=dict[str, SampleTable])
def sample_data() -> dict[str, SampleTable]:
    """Sample rows for the demo schema (with a few deliberate data problems)."""
    out = {}
    for f in sorted((PKG / "samples" / "logistics_data").glob("*.csv")):
        t = parse_sample_csv(f.read_text(encoding="utf-8-sig"), max_rows=sample_rows(10 ** 9))
        t.origin = "demo"
        out[f"tms.dbo.{f.stem.lower()}"] = t
    return out


@app.get("/api/samples/logistics", response_model=Schema)
def sample_schema() -> Schema:
    """Demo schema so the wizard can be tried without a database."""
    return parse_csv_file(str(PKG / "samples" / "logistics_schema.csv"), "tms")


_DIST = PKG / "web"                             # built by: cd frontend && npm run build
WEB_BUILT = (_DIST / "index.html").is_file()
if WEB_BUILT:   # serve the built React app from the same process
    app.mount("/", StaticFiles(directory=_DIST, html=True), name="ui")
