# Development

## Layout

| Path | What it holds |
|---|---|
| `dwwizard/api.py`, `local_only.py`, `cli.py` | HTTP endpoints, local-only guard, the `dw-wizard` command |
| `dwwizard/models.py`, `project.py` | Schema and suggestion models; the saved project |
| `dwwizard/ingest/`, `coltypes.py` | CSV, data file, database and JSON input; column types |
| `dwwizard/suggest.py`, `naming.py` | Fact and dimension rules; naming standards |
| `dwwizard/design.py`, `sqlgen.py` | Project to resolved design; DDL, views and loads |
| `dwwizard/sample.py`, `dq.py` | DuckDB sample test; data quality checks |
| `dwwizard/output.py`, `pipelines.py`, `extras.py`, `compare.py` | Bundles |
| `dwwizard/bundle/` | Scripts copied into the zip as they are: `warehouse.py`, `load_tables.py`, `load_rest.py`. They never import `dwwizard` |
| `dwwizard/ops.py`, `spark_run.py`, `table_loader.py`, `rest_pipeline.py`, `rowcounts.py` | Run log, restart, alerts, copies, row counts |
| `dwwizard/security.py`, `metrics.py`, `contracts.py`, `conform.py`, `powerbi.py`, `powerbi_dax.py` | Privacy and access, metrics, contracts, shared dimensions, Power BI |
| `dwwizard/llm_detect.py`, `llm_refine.py` | Optional model review |
| `frontend/` | React and TypeScript UI, built into `dwwizard/web` |

Load statements are written once in DuckDB syntax with placeholders (`__SK`, `__DATEKEY`,
`__CAST`, `__LOWDATE` and others, see `sqlgen.py`) and translated with sqlglot, so the sample
test runs the same logic every target gets.

In T-SQL, never put a subquery, `EXISTS` or another aggregate inside an aggregate.

## Set up

```bash
python -m venv .venv
. .venv/bin/activate                      # Windows: .venv\Scripts\activate
pip install -e ".[all,dev]"
cd frontend && npm ci && npm run build && cd ..
```

For UI work run `uvicorn dwwizard.api:app --reload` and, in `frontend/`, `npm run dev`
(http://localhost:5173 proxies `/api` to port 8000).

`dwwizard/web` holds the built UI and is committed, so installing does not need Node.js.
Rebuild it after any change under `frontend/`.

To build a wheel: `pip install build`, then `python -m build --wheel`.

## Tests

```bash
python -m pytest -q                        # unit, API, DuckDB and evaluation baseline
python -m dwwizard.evaluate                # score the suggestion rules
python evaluation/score.py                 # score the generated design
python tests/e2e_walkthrough.py shots      # browser walk-through; needs the API running and Chrome
```

Some tests are skipped unless the database they need is available.

| Optional check | Needs |
|---|---|
| `DWW_PG_DSN="host=localhost user=postgres dbname=postgres" python -m pytest -q` | A test Postgres; the test drops and recreates schema `tms` |
| `python tests/live_sqlserver_check.py` | A development SQL Server with Windows authentication; creates and drops scratch databases |
| `python tests/live_dbt_check.py` | dbt-duckdb |
| `python tests/live_spark_check.py` | pyspark 4.x, delta-spark, Java 17+, and `winutils.exe` on Windows |

To try the model review without a model: `python tests/fake_ollama.py`, then start the wizard
with `OLLAMA_HOST=http://localhost:11500`.

## Evaluation data

`evaluation/` compares the rules with expected models for Microsoft's WideWorldImporters and
AdventureWorks samples. The expected models were written for this project and are not expert
certified. See `THIRD-PARTY-NOTICES.md`.

## Ideas not built yet

Profiling signals (row counts, distinct ratios) fed back into step 2, per-industry vocabulary
packs, and splitting smart codes.
