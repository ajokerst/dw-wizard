# DW Wizard

A local web app that walks you from source table schemas to a medallion (bronze, silver, gold)
data warehouse design, tests it on sample rows, and writes SQL scripts, a dbt project or
pipeline definitions plus a design document. It is for data engineers, analysts and database
administrators who want a reviewed starting point for a Kimball-style warehouse on SQL Server,
Azure SQL, Microsoft Fabric, Spark or DuckDB.

![Step 2, facts and dimensions](docs/screenshots/model.png)

## Requirements

- Python 3.11 or newer.
- A current web browser.
- Optional: Microsoft ODBC Driver 18 for SQL Server (to read SQL Server, Azure SQL or Fabric).
- Optional: Ollama, LM Studio, an OpenAI-compatible server or an Anthropic API key (model review).
- Optional: Node.js 20.19 or newer, only if you change the UI.

No warehouse is needed to design and test: the sample test runs in DuckDB on your computer.

## Install

1. Install Python from https://www.python.org/downloads/. On Windows, tick
   **Add python.exe to PATH** in the installer.
2. Get the code: on the repository page choose **Code**, **Download ZIP**, and extract it
   (or `git clone` it).

**Windows**

3. Open the folder and double-click **`Start DW Wizard.bat`**. The first run creates a `.venv`
   folder, installs the app with all database drivers, and opens your browser. Later runs start
   in a few seconds. Options pass through, for example `"Start DW Wizard.bat" --port 9000`.

**macOS or Linux**

3. Open a terminal in the folder and run:

   ```bash
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -e ".[all]"       # or "pip install -e ." without the database drivers
   dw-wizard                     # opens http://localhost:8000
   ```

4. To start it again later: `. .venv/bin/activate` then `dw-wizard`. Press Ctrl+C to stop.

The built UI is included in `dwwizard/web`. After changing `frontend/src`, run
`cd frontend && npm ci && npm run build`.

## Use it: a first run with the demo

1. Start the app. On the start screen click **Try the demo**. Step 2 opens with a small
   logistics schema (made-up data).
2. **Step 2, Facts & dims:** check the type shown on each table card. Change it with the
   dropdown, or open **Edit model** to change grain, measures, keys and links.
3. Click **Next** for **step 3, Naming**. Pick a **Naming standard**; edit any table or column name.
4. Click **Next** for **step 4, SCD**. Choose a history type for each dimension.
5. Click **Next** for **step 4b, Keys & rules**. Pick the **Target platform**, key settings,
   how each source loads, and add business rules with **Add rule**.
6. Click **Next** for **step 5, Sample test**. Click **Load demo sample data**, then
   **Run test**. The demo data has planted problems, so **Needs attention** is expected.
7. Click **Next** for **step 6, Data quality**. Turn checks on or off, add your own with
   **+ Add a check**, then **Run on sample data**.
8. Click **Next** for **step 7, Output**. Pick SQL scripts, dbt project or pipeline
   definitions, then click **Download zip**. Read `docs/design.md` and `README.md` inside it
   for the run order, and review every script before running it.

## Use it: your own sources

1. On the start screen click **Start a new project**.
2. In **Source name**, type a short name for the system.
3. Pick a tab and load it:
   - **CSV schema file:** choose a CSV in the format described below.
   - **Data file:** choose a CSV, TSV, text or Excel file with column names in the first row.
   - **Database:** choose the **Engine**, fill in server and database (or the DuckDB file
     path), choose **Auth**, and click **Read metadata**.
   - **API / JSON sample:** name the entity and paste a sample response.
4. Repeat for more sources, then click **Next** and follow the steps above. In step 5, load
   sample rows the way the panel for each source offers.
5. Click **Save** to keep a `.dwwizard.json` project file, **Open** to load it again.

![Sample test result](docs/screenshots/sample-test.png)
![Output step](docs/screenshots/output.png)

## Command line options

| Command or option | Default | What it does |
|---|---|---|
| `dw-wizard` | | Start the app |
| `dw-wizard config` | | Create your settings file and print its path |
| `--port N` | 8000 | Port; the next free one is used if busy |
| `--host ADDRESS` | 127.0.0.1 | Listen address. Anything but this computer exposes an app with no login |
| `--no-browser` | off | Do not open a browser |
| `--version` | | Print the version |

API documentation is at `/docs` while the app runs.

## Where sample rows come from (step 5)

| Source loaded in step 1 | Sample rows |
|---|---|
| Live database | First N rows per table (N from config), SELECT only, read-only session where the engine supports it |
| CSV schema file | You upload one sample CSV per table |
| API / JSON | The payload pasted in step 1 |
| Demo schema | Built-in demo rows with planted problems |

The test builds bronze, silver and gold in an in-memory DuckDB with the same SQL the
DuckDB target gets, runs the load twice (the second run must change nothing) and reports
type problems, duplicates, orphan keys, unknown-member rows and check results.

Rows with an empty natural key or grain are left in silver so the not-null check reports
them, and skipped by the gold loads instead of failing the whole load. With unknown members
turned off, fact rows with no matching dimension are dropped and counted in the report.
`gold.dim_date` widens its year range to cover the dates seen in the sample test, and facts
get a relationship check from every date key to `gold.dim_date`.

The optional second batch (upload changed full extracts per table in step 5) replaces those
bronze tables and runs the load again, so closed SCD versions, previous values and changed
gold row counts appear in the report. The second batch is kept in the browser only.

SQL Server bundles also get `sql/07_indexes.sql` (nonclustered indexes on dimension natural
keys, fact link keys and fact date keys); every design doc has a Physical design section.

## Live sources

| Engine | Driver | Auth |
|---|---|---|
| SQL Server / Azure SQL | pyodbc + ODBC Driver 18 | SQL login, Entra interactive / service principal / default |
| Fabric Warehouse / Lakehouse SQL endpoint | pyodbc + ODBC Driver 18 | Entra only |
| Postgres | psycopg 3 | user + password |
| DuckDB | duckdb | file path |

## Optional LLM review (step 2)

Step 2 looks for local models by itself and recommends one:

| Runtime | Where it looks | Override |
|---|---|---|
| Ollama | http://localhost:11434 | `OLLAMA_HOST` |
| LM Studio | http://localhost:1234 | `LMSTUDIO_HOST` |
| Any OpenAI-compatible server | the address you type in step 2 | |

The recommendation weighs the model family (table in `dwwizard/llm_detect.py`, editable
in your settings file under `[llm.families]`), its size, and whether it fits in GPU memory
(read with `nvidia-smi`) or RAM. Embedding models are skipped. Only table and column
names, types and keys are sent, never rows; audit columns and history copies are left
out of the prompt. The review is sent your current picks (your type changes and grain
choices), can propose type changes, "exclude" and grain choices, and suggestions that
match what you already have are dropped. With nothing found, the rules-based result stands. When `ANTHROPIC_API_KEY` is set where the server runs, the Anthropic API can be picked too
(the model name comes from `DW_WIZARD_MODEL`). With the Anthropic API or a server on another
machine, the names listed above leave your computer.

## Schema CSV format

Headers are case-insensitive. An `INFORMATION_SCHEMA.COLUMNS` export works as-is.

Required: `table_name, column_name, data_type`
Optional: `source, schema_name, is_nullable, is_primary_key, references_table, references_column, ordinal`

See `dwwizard/samples/logistics_schema.csv` (demo rows in `dwwizard/samples/logistics_data/`).

## How suggestions work

1. Missing foreign keys are inferred from names (exact PK match, or role-playing
   suffix like `origin_location_id` -> `location_id`). Inferred links are flagged.
2. Each table gets a fact score (FKs, measures, dates, name) and a dimension score
   (times referenced, text ratio, name). Close scores are marked `unknown` for the user.
3. Bridges (2+ FKs, nothing else) and lookups (small code/description tables) are
   detected first.
4. A table pointed at by its own line table (InvoiceLines -> Invoices) counts as a header,
   not a dimension. Links from one fact to another become degenerate dimensions (the
   number stays on the fact, no join).
5. Every decision lists its reasons. Suggested fact measures are also tagged additive,
   semi-additive (balances, inventory on hand: not summed across dates) or non-additive
   (unit prices, rates, percentages, ratios) in the suggestion JSON.
6. Each card in step 2 has an **Edit model** panel: change grain, measures, degenerate
   dimensions, natural key, or links (add, remove, or give a role) before continuing. Edits
   go straight into the design. Rerunning the LLM review replaces them. Its suggestions come
   with a checkbox each; **Apply selected** applies only the ticked ones.
7. Small lookup tables are folded into the dimension that uses them (Colors into stock
   item, Countries into city), so dimensions are not snowflaked. A lookup that a fact also
   uses stays a dimension as well. Turn it off in step 4b. Audit columns such as
   LastEditedWhen are kept on facts as plain columns, not as date keys.
8. Any table can be set to **exclude**: it is not loaded to bronze, silver or gold, and
   step 5 does not pull samples for it.
9. Step 2 lists what needs your review (no type, low confidence, no grain), with filter,
   search and sort for large sources. The bus matrix follows your current choices.

## Grain: header and line tables

A header/line pair is a line table that points at its header's key and either is named
after it with a word like line or detail (InvoiceLines, order_detail, invoices_line), or has
the header key inside its own composite key (OrderID + LineNo). Step 2 asks what one fact
row means for each pair:

| Choice | Facts built | What happens |
|---|---|---|
| One row per line (default) | line fact only | The header's dimension keys, business dates and numbers are copied onto each line. Header-only amounts are left off (they would repeat per line), with a note. This is how WideWorldImportersDW builds Fact.Sale. |
| One row per line, header amounts shared out | line fact only | Like the line choice, plus each header amount (freight, discount) shared out across its lines in proportion to the line amount (extended price, line total...), else by quantity, else equally. Rows refresh when a line arrives later. Step 5 checks the shares add back up and counts headers with no lines (their amounts have nowhere to go). |
| One row per header | header fact only | Line amounts are summed per header (unit prices and rates are not), plus a line count. Totals refresh when a line arrives later. |
| Both facts | both | The line fact as above, plus the header fact with its own amounts. |
| Separate facts | both | No copying: the line fact keeps only its own columns and the header number. |

SCD Type 2 lookups for a line fact use the line's own business date, else the header's
(invoice date), and skip audit columns such as LastEditedWhen. Step 5 reports whether each
fact's grain is unique on the sample and how many lines have no header.

## Column naming standards

Step 3 renames every column to one standard, based on `docs/column-naming.md`. Pick one:

| Standard | Example |
|---|---|
| House (default for new projects) | `customer_sk, customer_id, status_cd, order_dt, updated_ts, freight_amt, is_active` |
| dbt style | `customer_key, customer_id, status_code, order_date, updated_at, is_active` |
| Full words | `customer_key, customer_id, status_code, order_date` |

- The column's type helps pick the ending: a datetime called OrderDate becomes `order_ts`.
- Add your own abbreviations (`wh = warehouse`). Names you typed yourself survive a change of
  standard.
- Step 3 flags any name that breaks the standard. Edited names are used exactly as typed.
- The standard changes names only. Tests load the same data under each one and compare the facts.
- Outputs include `docs/naming.md` (the standard) and `docs/data_dictionary.csv` (source column,
  standard name, where it lands in gold).
- `dim_date`, `dim_audit` and the SCD columns (`effective_from`, `effective_to`, `is_current`)
  keep fixed names. `_bk` and PascalCase are not offered: source identifiers use `_id`.
- Gold tables and views keep lowercase full-word names under every standard.

## Types, data files, lineage and compare

| Where | What |
|---|---|
| Header | **Lineage**: click any table or column to follow it from the source to gold. Also in every bundle as `docs/lineage.html`, one file that needs no internet. |
| Step 1 | **Data file**: start from a CSV or Excel file. Every column lands in bronze as text; types come from the values. |
| Step 1 | **Column types**: text columns that hold dates or numbers get a proper type. Check 1,000 rows, or every row (read-only, only counts come back). Bronze keeps the source's type, silver converts, and a value that does not fit fails a `converts` data quality check. |
| Step 1 | **Views** can be source tables (tick the box in the database form). |
| Step 3 | **UPPER_CASE** standard, import of an abbreviation list (CSV: Word, Abbreviation), and names shortened with that list. |
| Step 7 | **Fabric Git layout**: `pl_load_warehouse.DataPipeline/pipeline-content.json` plus `.platform`. |
| Step 7 | **Extras**: load columns in bronze, file folders (Input, Archived, UnProcessed), a failure alert, external tables for Azure SQL sources, and `checks/find_missing_rows.py`. |
| Step 7 | **Compare with an existing warehouse**: a script with only the differences. It adds and widens; it never drops or shrinks. |

How types are chosen: codes with leading zeros, zips, phones and account numbers stay text; only
unambiguous dates (`2026-03-04`) are converted; columns that join to each other get the same kind
of type; a text length is only shortened when
every row was seen, never below 50, and with room to grow.

## How facts follow the source

Every load compares loaded fact rows with silver and updates the ones that changed, so
corrections, ship dates that arrive later and customers that arrive after their orders all
show up. Choices, all with safe defaults:

| Choice | Where | Default |
|---|---|---|
| How a source loads: full copy, or new and changed rows only | Step 4b, per source | New and changed rows: a missing row is never treated as deleted |
| Last-changed column, used when bronze holds several copies of a row | Step 4b, per table | Found by name (modified_date, updated_at...); otherwise none, and the wizard says so |
| Append only: loaded rows never change (event logs) | Step 2, per fact | Off. Keys that pointed at Unknown still get filled in |
| When a row is gone from a full copy | Step 2, per fact | Stock levels go to 0, other facts keep the row. Bridge weights and shared-out header amounts always go to 0. An empty extract changes nothing |
| Whose weights add up to 1 in a bridge | Step 2, per bridge | The side facts link to |
| Time zone for daily snapshots | Step 4b | Your browser's zone |

"New and changed rows" means bronze keeps the older rows. Emptying bronze and loading only
the changes is not supported: lines would lose their headers.

Keys taken "as of load" (mini-dimension profiles, Type 2 versions on facts with no date)
hold their value while the row points at the same member.

## Kimball techniques

These follow the technique names used by Ralph Kimball and Margy Ross
(https://www.kimballgroup.com/data-warehouse-business-intelligence-resources/kimball-techniques/dimensional-modeling-techniques/). Each one works for every target (T-SQL, Fabric,
Spark, DuckDB, dbt, pipelines) and is covered by tests that run the loads twice.

| Technique | What the wizard does | Where to change it |
|---|---|---|
| Fact types | Rules tag each fact: transaction, accumulating snapshot (milestone dates that fill in later), periodic snapshot (period in the key and a balance), current state (stock on hand) or factless (no amounts). Accumulating facts also get whole-day lags between milestones (`days_ordered_date_to_picked_date`). A current-state fact can instead keep one row per load date. | Step 2, "Fact type" on each fact card |
| Allocated header amounts | See the grain table above. | Step 2, grain panel |
| Bridge weighting factor | Every bridge gets `weighting_factor` = 1 / members of its group (an order's tags). Multiply a fact amount by it to avoid double counting. A data quality check and step 5 both confirm each group adds up to 1. | Automatic |
| Junk dimension | 2 or more yes/no flags or one-letter codes on a fact (counting its header's, when the header is copied onto the lines) become `dim_<fact>_flags`, one row per combination seen, labelled Yes / No / Unknown. The fact carries one key instead of the flags. | Step 4b switch |
| Readable dimensions | Empty text in a dimension shows as Unknown, and yes/no flags as Yes / No / Unknown. Numbers and dates stay empty. Rules still compare against the source values. | Step 4b switch |
| Mini-dimension | Pick fast-changing columns of a dimension (bands, scores). They move to `dim_<x>_profile`, one row per combination; facts get its key as of load. | Step 4, any SCD type |
| SCD Type 5 | Mini-dimension plus `current_<x>_profile_key` on the dimension, overwritten in place. | Step 4 |
| SCD Type 7 | Type 2 rows plus a durable key that is the same on every version. Facts carry both keys; `<dim>_current` (a view) gives today's values by durable key. | Step 4 |
| Audit dimension | `gold.dim_audit`, one row per load; every fact row records the `audit_key` of the load that wrote it. Off by default. | Step 4b switch |

Type 4 is now labelled "History table" (current dimension plus a separate history table),
because in Kimball's own list Type 4 is the mini-dimension, which is offered separately.

Not built yet: splitting smart codes (a part number whose letters mean category and size)
needs profiling of real values, so it is left for when step 5 profiles columns.

## Data quality framework

Follows the chosen output: dbt output defaults to dbt tests, SQL and pipeline outputs
default to SQL checks. Great Expectations (GX Core 1.x) is offered for all three.

## Settings

Defaults ship in `dwwizard/default_config.toml`; do not edit that copy. Run
`dw-wizard config` once: it copies the defaults to your own settings file and prints the
path (`%APPDATA%\dw-wizard\config.toml` on Windows, `~/.config/dw-wizard/config.toml`
elsewhere). Edit only the keys you want; the rest come from the defaults.

Which file wins, first match: `DWW_CONFIG` (a path), `config.toml` in the folder you start
from, then your per-user file. Environment variables beat all files. The start screen and
`GET /api/config` show the version and the file in effect.

| Setting | Default | Env override |
|---|---|---|
| `sample.rows` (rows pulled per table from live sources) | 100 | `DWW_SAMPLE_ROWS` |
| `sample.rows_max` (ceiling for any pull) | 10000 | `DWW_SAMPLE_ROWS_MAX` |
| `types.varchar_length`, `decimal_precision`, `decimal_scale` | 255, 18, 4 | |
| `date_dimension.start_year`, `end_year` | 2015, 2035 | |

## Permissions needed

- Local use needs no administrator rights (installing Python or the ODBC driver may).
- Source database: a login that can read the table metadata and `SELECT` the tables you sample.
  Nothing is written to a source. Use a read-only login.
- Compare with an existing warehouse: read access to its metadata. It produces a script; it does
  not run it.
- Running the generated scripts: whatever your warehouse needs to create schemas, tables, views
  and procedures.

## Safety: what it reads, writes and sends

- **Network:** listens on 127.0.0.1 only unless you pass `--host`. Requests for other host names
  and cross-site requests are refused. There is no login, so do not expose it to a network.
- **Passwords:** used for the connection and not saved in project files or generated bundles.
  The page keeps a connection in memory while you stay on step 1.
- **Browser storage:** the app autosaves your work, including loaded sample rows and pasted
  JSON, in this browser's local storage. Sample rows can be sensitive: click **New** to clear
  the project, or clear the site data for `localhost`.
- **Files:** project files hold schemas, server and database names, user names and your design
  choices, not passwords or rows. Downloaded zips include the project file and a design document
  built from your names and rules. A sample test report's findings are included when you ran one.
  Check both before sharing.
- **Model review:** off until you click it. Sends names, types and keys, never data rows.
- **Settings:** `dw-wizard config` writes one file in your user profile.
- **Generated code:** review it first and try it on a development database.

## Known limitations

- The suggestions are rules of thumb. Check grain, keys and history choices yourself.
- Fabric Warehouse, Fabric's managed Spark runtime, and import of the ADF or Fabric pipeline
  files have not been executed. External tables on Azure SQL have not been tried.
- Spark loads for the newer techniques (fact types, junk and mini-dimensions, SCD 5 and 7) have
  not been run on a real Spark engine. dbt adapters other than DuckDB have not been run.
- The Windows launcher and Windows-specific behaviour are not covered by the automated tests.
- Each load compares whole tables per fact; there is no watermark.
- Very large data files are read into memory; types are judged from the first 200,000 rows.
- Pipeline and linked service files contain placeholders you must fill in.

## Troubleshooting

| Problem | What to do |
|---|---|
| `Python ... was not found` | Install Python 3.11+ with "Add to PATH", then run again |
| `Driver not installed` | Install the extra (`pip install -e ".[all]"`) and, for SQL Server, ODBC Driver 18 |
| Certificate error on a local SQL Server | Tick **Trust the server certificate** (local or self-signed only) |
| `Host not allowed` or `Cross-site request refused` | Open the app as `http://localhost:PORT/`. Behind a proxy or custom name, set `DWW_ALLOWED_HOSTS` |
| Only the API shows, no UI | Build it: `cd frontend && npm ci && npm run build` |
| Autosave notice about large sample rows | Click **Save** to keep a project file |
| No local model found | Start Ollama or LM Studio with a model downloaded, then **Look again** |

## Development

See `docs/DEVELOPMENT.md` for layout, tests and checks.

## License

MIT, see `LICENSE`. Third-party material is listed in `THIRD-PARTY-NOTICES.md`.
