"""Running the warehouse after it is built: the run log, restart, date reloads, the deploy plan
for warehouse.py, the daily schedule, failure alerts and the optional automation file."""
from __future__ import annotations

import json
import pathlib

from . import conform, contracts, rowcounts, security, table_loader
from .design import TIME_ZONES, CType, Design, render_type
from .pipelines import run_log
from .project import Project
from .sqlgen import (RELOAD_FROM, RELOAD_TO, create_table, fact_reload, finalize, gold_loads, lit,
                     qtable)

TOOL = pathlib.Path(__file__).with_name("bundle") / "warehouse.py"
LOG_SCRIPT = "sql/01a_run_log.sql"
LAST_STEP = 8980            # the highest number a load step can have; the row counts are 8990
FIRST_FAILURE = 9000        # step numbers from here on are not load steps (checks, pipelines)
CHAR, TIME, BIG = CType("varchar", length=200), CType("datetime"), CType("bigint")
RUN_LOG = [("run_id", CHAR, False), ("step_no", CType("int"), False), ("step", CHAR, False),
           ("status", CType("varchar", length=20), False), ("started_at", TIME, False),
           ("ended_at", TIME, True), ("rows_before", BIG, True), ("rows_after", BIG, True),
           ("message", CType("varchar", length=4000), True)]
DEPLOY_LOG = [("script", CType("varchar", length=400), False),
              ("checksum", CType("varchar", length=64), False), ("deployed_at", TIME, False),
              ("deployed_by", CHAR, True), ("environment", CHAR, True)]


on = run_log       # targets warehouse.py and the ops tables are for


def _swap_days(sql: str, target: str, start: str, end: str) -> str:
    for marker, new in ((RELOAD_FROM, start), (RELOAD_TO, end)):
        old = finalize(f"SELECT {marker} AS x", target, pretty=False)[7:].split(" AS ")
        text = " AS ".join(old[:-1])
        assert text in sql, (text, target)
        sql = sql.replace(text, new)
    return sql


# ---------------------------------------------------------------- SQL Server and Fabric
def log_script(d: Design, with_contract: bool = False) -> str:
    """The ops tables, and the procedure a pipeline calls when a step outside SQL fails."""
    t = d.target
    out = [create_table("ops", "run_log", RUN_LOG, t), create_table("ops", "deploy_log",
                                                                   DEPLOY_LOG, t),
           create_table("ops", "source_rows", rowcounts.SOURCE_ROWS, t),
           create_table("ops", "row_counts", rowcounts.ROW_COUNTS, t)]
    if with_contract:
        out.append(create_table("ops", "contract", contracts.PROMISED, t))
    if t in ("tsql", "fabric"):
        out.append(f"""CREATE OR ALTER PROCEDURE {qtable('ops', 'log_failure', t)}
    @run_id VARCHAR(200),
    @step VARCHAR(200) = 'pipeline',
    @message VARCHAR(4000) = NULL
AS
BEGIN
    SET NOCOUNT ON;
    -- A load step that failed already wrote its own error: keep that one.
    IF NOT EXISTS (SELECT 1 FROM ops.run_log WHERE run_id = @run_id AND step_no = 0)
        INSERT INTO ops.run_log (run_id, step_no, step, status, started_at, ended_at, message)
        VALUES (@run_id, 0, 'run', 'failed', SYSUTCDATETIME(), SYSUTCDATETIME(), @message);
    ELSE
        UPDATE ops.run_log SET status = 'failed', ended_at = SYSUTCDATETIME(),
               message = COALESCE(message, @message)
        WHERE run_id = @run_id AND step_no = 0;
    INSERT INTO ops.run_log (run_id, step_no, step, status, started_at, ended_at, message)
    VALUES (@run_id, {FIRST_FAILURE + 1}, @step, 'failed', SYSUTCDATETIME(), SYSUTCDATETIME(),
            @message);
END;""")
    sep = "\nGO\n\n" if t in ("tsql", "fabric") else "\n\n"
    return sep.join(x.rstrip().rstrip(";") + ";" for x in out)


def _count(schema: str, table: str, t: str) -> str:
    if t == "tsql":         # from the catalog: instant on any size
        return (f"(SELECT SUM(rows) FROM sys.partitions WHERE object_id = "
                f"OBJECT_ID(N'{schema}.{table}') AND index_id IN (0, 1))")
    return f"(SELECT COUNT_BIG(*) FROM {qtable(schema, table, t)})"


def reload_procedures(d: Design) -> list[tuple[str, str]]:
    """[(fact, procedure)]: bring a range of loaded rows back in line with the source."""
    t, out = d.target, []
    for g in d.gold:
        found = fact_reload(d, g)
        if not found:
            continue
        body = "\n\n".join(f"    -- {s.label}\n" + "\n".join(
            "    " + x for x in (_swap_days(finalize(s.sql, t), t, "@from", "@to") + ";")
            .splitlines()) for s in found)
        out.append((g.name, f"CREATE OR ALTER PROCEDURE {qtable('gold', 'reload_' + g.name, t)}\n"
                            f"    @from DATE,\n    @to DATE\nAS\nBEGIN\n    SET NOCOUNT ON;\n\n"
                            f"{body}\nEND;"))
    return out


def load_all(d: Design, names: list[str], promises: list[dict] = (), counts: str = "") -> str:
    """gold.load_all with a log row per step. A failure is logged, then raised again.
    promises: the source contracts to check first (contracts.load_steps).
    counts: the statement that compares the rows of every layer (rowcounts.insert)."""
    t = d.target
    parts, no = [], 0
    plan: list[tuple[int, str]] = []        # today's steps, for a restart
    bronze = []
    for s in d.silver:
        no += 1
        bronze.append(f"    SELECT @run_id, {no}, {lit('bronze.' + s.bronze_name)}, 'ok', @now, "
                      f"@now, NULL, {_count('bronze', s.bronze_name, t)}, NULL")
    dims = {g.name for g, _ in gold_loads(d) if g.is_dim or g.kind == "audit"}

    def step(label: str, table: str, call: str, guard: str = "") -> None:
        nonlocal no
        no += 1
        if not guard:
            plan.append((no, label))
        parts.append(f"""        SET @step = {lit(label)};
        IF @first <= {no}{guard}
        BEGIN
            SET @before = {_count('gold', table, t)};
            INSERT INTO ops.run_log (run_id, step_no, step, status, started_at, rows_before)
            VALUES (@run_id, {no}, @step, 'running', SYSUTCDATETIME(), @before);
            {call}
            SET @after = {_count('gold', table, t)};
            UPDATE ops.run_log SET status = 'ok', ended_at = SYSUTCDATETIME(), rows_after = @after
            WHERE run_id = @run_id AND step_no = {no};
        END;""")
    for c in promises:      # before gold is touched: is bronze what the source promised?
        no += 1
        plan.append((no, c["label"]))
        source = lit(c["source"])
        ask = f" Ask {c['who']}." if c["who"] else ""
        stop = ("\n            IF @broken <> '' BEGIN THROW 50004, @broken, 1; END;"
                if c["on_break"] == "stop" else "")
        parts.append(f"""        SET @step = {lit(c['label'])};
        IF @first <= {no}
        BEGIN
            INSERT INTO ops.run_log (run_id, step_no, step, status, started_at)
            VALUES (@run_id, {no}, @step, 'running', SYSUTCDATETIME());
            {c['call'].replace(';', ', @quiet = 1;')}
            -- The first 12, cut short: STRING_AGG stops with an error past 8,000 characters.
            SET @broken = (SELECT LEFT(STRING_AGG(x.line, '; '), 1600) FROM (
                SELECT TOP 12 CAST(LEFT(CONCAT(table_name, ': ', promise, ' (', broken,
                       ' broken)'), 500) AS VARCHAR(500)) AS line
                FROM ops.contract_log WHERE run_id = @run_id AND contract = {source}
                ORDER BY broken DESC, table_name, promise) AS x);
            IF @broken <> '' SET @broken = CONCAT('Broken promises: ', @broken, '.', {lit(ask)});{stop}
            UPDATE ops.run_log SET ended_at = SYSUTCDATETIME(), message = @broken,
                   status = CASE WHEN @broken <> '' THEN 'warning' ELSE 'ok' END
            WHERE run_id = @run_id AND step_no = {no};
        END;""")
    for n in names:
        table = n.removeprefix("load_")
        step(f"gold.{table}", table, f"EXEC {qtable('gold', n, t)};")
    for fact, _ in reload_procedures(d):
        step(f"gold.{fact} date reload", fact,
             f"EXEC {qtable('gold', 'reload_' + fact, t)} @from = @from, @to = @to;",
             " AND @from IS NOT NULL")
    if counts:
        # Last, and never a reason to fail: gold is loaded, and someone hears what is missing.
        parts.append(f"""        SET @step = 'row counts';
        INSERT INTO ops.run_log (run_id, step_no, step, status, started_at)
        VALUES (@run_id, {rowcounts.STEP}, @step, 'running', SYSUTCDATETIME());
        BEGIN TRY
        DELETE FROM ops.row_counts WHERE run_id = @run_id;
{chr(10).join("        " + x for x in counts.splitlines())};
        SET @missing = (SELECT LEFT(STRING_AGG(x.line, '; '), 1600) FROM (
            SELECT TOP 12 CAST(LEFT(CONCAT(source_table, ': ',
                   CASE WHEN not_arrived > 0 THEN CONCAT(not_arrived, ' row(s) did not reach bronze. ') ELSE '' END,
                   CASE WHEN not_in_gold > 0 THEN CONCAT(not_in_gold, ' row(s) are not in ', gold_table, '.') ELSE '' END), 500) AS VARCHAR(500)) AS line
            FROM ops.row_counts WHERE run_id = @run_id AND not_arrived + not_in_gold > 0
            ORDER BY not_arrived + not_in_gold DESC, source_table) AS x);
        UPDATE ops.run_log SET ended_at = SYSUTCDATETIME(),
               message = CASE WHEN @missing <> '' THEN CONCAT('Rows are missing. ', @missing) END,
               status = CASE WHEN @missing <> '' THEN 'warning' ELSE 'ok' END
        WHERE run_id = @run_id AND step_no = {rowcounts.STEP};
        END TRY
        BEGIN CATCH
            SET @missing = LEFT(CONCAT('The rows could not be counted: ', ERROR_MESSAGE()), 2000);
            IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
            UPDATE ops.run_log SET ended_at = SYSUTCDATETIME(), status = 'warning', message = @missing
            WHERE run_id = @run_id AND step_no = {rowcounts.STEP};
        END CATCH;""")
    body = "\n\n".join(parts)
    rows = "\n    UNION ALL\n".join(bronze)
    today = " UNION ALL\n".join(f"                SELECT {n} AS step_no, {lit(x)} AS step"
                                for n, x in plan)
    broken = "\n    DECLARE @broken VARCHAR(8000);" if promises else ""
    broken += "\n    DECLARE @missing VARCHAR(8000);" if counts else ""
    order = "dimensions first, then facts and bridges" if dims else "facts and bridges"
    return f"""CREATE OR ALTER PROCEDURE {qtable('gold', 'load_all', t)}
    @run_id VARCHAR(200) = NULL,        -- your own ID for the run; made up when empty
    @restart INT = 0,                   -- 1: carry on at the step that failed last time
    @reload_from VARCHAR(30) = NULL,    -- also compare every fact row dated in this range
    @reload_to VARCHAR(30) = NULL       -- empty: until today
AS
BEGIN
    SET NOCOUNT ON;
    -- Runs {order}. Every step is logged in ops.run_log.
    DECLARE @step VARCHAR(200), @before BIGINT, @after BIGINT, @first INT, @last VARCHAR(200);
    DECLARE @message VARCHAR(4000), @from DATE, @to DATE, @now DATETIME2(6);
    DECLARE @failed VARCHAR(200), @good DATETIME2(6);{broken}
    SET @step = 'start';
    SET @now = SYSUTCDATETIME();
    IF COALESCE(@run_id, '') = '' SET @run_id = CAST(NEWID() AS VARCHAR(36));
    SET @from = CAST(NULLIF(@reload_from, '') AS DATE);
    SET @to = COALESCE(CAST(NULLIF(@reload_to, '') AS DATE), CAST(@now AS DATE));
    SET @first = 1;
    IF @restart = 1
    BEGIN
        -- The step that failed, by name: a deploy in between can add, drop or move tables.
        SET @last = (SELECT TOP 1 run_id FROM ops.run_log WHERE step_no = 0
                     ORDER BY started_at DESC);
        IF EXISTS (SELECT 1 FROM ops.run_log WHERE run_id = @last AND step_no = 0
                   AND status <> 'ok')
            SET @failed = (SELECT TOP 1 step FROM ops.run_log WHERE run_id = @last
                           AND step_no BETWEEN 1 AND {LAST_STEP}
                           AND status NOT IN ('ok', 'warning') ORDER BY step_no);
        IF @failed LIKE '% date reload' AND @from IS NULL
        BEGIN
            SET @message = 'The last run was a date reload, and it failed. Fix the cause and run the reload again with its dates: a restart has no dates.';
            THROW 50002, @message, 1;
        END;
        -- A table that is new since then, or never got its turn, is not skipped either.
        SET @good = COALESCE((SELECT MAX(started_at) FROM ops.run_log WHERE step_no = 0
                              AND status = 'ok'), '1900-01-01');
        IF @failed IS NOT NULL
            SET @first = COALESCE((SELECT MIN(p.step_no) FROM (
{today}
                ) AS p WHERE p.step = @failed OR NOT EXISTS (
                    SELECT 1 FROM ops.run_log AS s JOIN ops.run_log AS r ON r.run_id = s.run_id
                    AND r.step_no = 0 WHERE s.step = p.step AND s.status IN ('ok', 'warning')
                    AND r.status <> 'ok' AND r.started_at > @good)), 1);
    END;
    DELETE FROM ops.run_log WHERE run_id = @run_id;     -- the same run started again
    INSERT INTO ops.run_log (run_id, step_no, step, status, started_at)
    VALUES (@run_id, 0, 'run', 'running', @now);
    INSERT INTO ops.run_log (run_id, step_no, step, status, started_at, ended_at, rows_before,
                             rows_after, message)
{rows};

    BEGIN TRY
{body}

        UPDATE ops.run_log SET status = 'ok', ended_at = SYSUTCDATETIME()
        WHERE run_id = @run_id AND step_no = 0;
    END TRY
    BEGIN CATCH
        SET @message = LEFT(CONCAT('Step ', @step, ': ', ERROR_MESSAGE()), 2000);
        IF @@TRANCOUNT > 0 ROLLBACK TRANSACTION;
        UPDATE ops.run_log SET status = 'failed', ended_at = SYSUTCDATETIME(), message = @message
        WHERE run_id = @run_id AND status = 'running';
        THROW 50002, @message, 1;
    END CATCH;
END;"""


# ---------------------------------------------------------------- the deploy plan
def _columns(d: Design) -> dict[str, list[dict]]:
    from .compare import expected
    out = {}
    for name, cols in expected(d).items():
        out[name] = [{"name": n, "type": render_type(ct, d.target), "base": ct.base,
                      "length": ct.length, "precision": ct.precision, "scale": ct.scale,
                      "unicode": bool(ct.unicode)} for n, ct, _ in cols]
    return out


def duckdb_steps(d: Design) -> list[dict]:
    steps = [{"name": f"gold.{g.name}", "table": f"gold.{g.name}", "reload": False,
              "sql": [finalize(s.sql, "duckdb") for s in stmts]} for g, stmts in gold_loads(d)]
    for g in d.gold:
        found = fact_reload(d, g)
        if found:
            steps.append({"name": f"gold.{g.name} date reload", "table": f"gold.{g.name}",
                          "reload": True, "sql": [_swap_days(
                              finalize(s.sql, "duckdb"), "duckdb", "DATE '{from}'",
                              "DATE '{to}'") for s in found]})
    return steps


def tool_files(d: Design, p: Project, files: dict[str, str]) -> dict[str, str]:
    """warehouse.py, its plan and a settings example."""
    t, out = d.target, {}
    if not on(t):
        return pipeline_tool(d, p, files)
    by_hand = {"sql/05_load_gold.sql", "sql/06_run_load.sql", "sql/08_external_tables.sql"}
    if t == "duckdb":
        by_hand.add("sql/09_bronze_clean_up.sql")       # runs on every load, not on deploy
    scripts = sorted(k for k in files if k.startswith("sql/") and k not in by_hand)
    dbt = next((k.rsplit("/", 1)[0] for k in files if k.endswith("dbt_project.yml")), None)
    plan = {"project": p.name or p.output.project_name, "target": t, "output": p.output.output,
            "scripts": scripts, "log_script": LOG_SCRIPT,
            "tables": {k: v for k, v in _columns(d).items()
                       if p.output.output != "dbt" or k.startswith("bronze.")},
            # What tells a dimension's rows apart, and how rows from before a shared table get it.
            "keys": {f"gold.{g.name}": g.natural_key for g in d.gold if g.is_dim}
            if p.output.output != "dbt" else {},
            "joins": conform.upgrades(d) if p.output.output != "dbt" else [],
            "steps": contracts.duckdb_steps(d, p) + duckdb_steps(d) if t == "duckdb" and p.output.output != "dbt" else [],
            "reloads": [f"gold.{g.name}" for g in d.gold if fact_reload(d, g)]
            if p.output.output != "dbt" else [],
            # API loaders that `load` runs first (a pipeline loads its sources itself)
            "loaders": [] if p.output.output == "pipeline" and t != "duckdb" else
            sorted(k for k in files if k.startswith("sources/load_")),
            "clean_up": "sql/09_bronze_clean_up.sql"
            if "sql/09_bronze_clean_up.sql" in files and p.output.output != "dbt" else None,
            "stop_on_failed_checks": p.output.stop_on_failed_checks, "dbt_project": dbt,
            # DuckDB and dbt: warehouse.py runs it. SQL Server: gold.load_all does.
            "row_counts": rowcounts.insert(d, p, "?")
            if t == "duckdb" or p.output.output == "dbt" else None,
            "contract": contracts.plan(d, p), "sources": table_loader.sources(d, p)}
    out["deploy/plan.json"] = json.dumps(plan, indent=1, ensure_ascii=False)
    out["warehouse.py"] = TOOL.read_text(encoding="utf-8")
    out["settings/example.toml"] = settings_example(p, t) + security.settings_example(p, t) \
        + table_loader.settings_example(d, p) + pipeline_example(files)
    out["custom/README.md"] = (
        "# Your own scripts\n\nPut `.sql` files here to run them once per environment, in name "
        "order, on the next deploy. For example `001_fill_region.sql`.\n\nA script that already "
        "ran is not run again. To change something later, add a new file.\n")
    out |= automation_file(p)
    return out


def pipeline_tool(d: Design, p: Project, files: dict[str, str]) -> dict[str, str]:
    """A Lakehouse pipeline has no warehouse to deploy, but still needs warehouse.py for the
    values of each environment."""
    if "deploy/pipeline.json" not in files:
        return {}
    plan = {"project": p.name or p.output.project_name, "target": d.target,
            "output": p.output.output, "scripts": []}
    return {"deploy/plan.json": json.dumps(plan, indent=1, ensure_ascii=False),
            "warehouse.py": TOOL.read_text(encoding="utf-8"),
            "settings/example.toml": "# One file like this per environment: settings/dev.toml, "
            "settings/prod.toml, ...\n# Names only: never a password." + pipeline_example(files)}


def pipeline_example(files: dict[str, str]) -> str:
    """The [pipeline] section of settings/example.toml."""
    if "deploy/pipeline.json" not in files:
        return ""
    lines = ["", "[pipeline]              # what the pipeline needs here: "
                 "python warehouse.py pipeline --env dev"]
    for v in json.loads(files["deploy/pipeline.json"])["values"]:
        if v["section"] != "pipeline":
            continue
        lines.append(f"# {v['hint']}" + (f" (in the project: {v['suggest']})"
                                         if v.get("suggest") else ""))
        if "default" in v:
            lines.append(f"# {v['key']} = {json.dumps(v['default'])}")
        else:
            lines.append(f'{v["key"]} = ""')
    return "\n".join(lines) + "\n"


def recipients(p: Project) -> list[str]:
    return [x.strip() for x in p.output.alert_to.replace(",", ";").split(";") if x.strip()]


def settings_example(p: Project, t: str) -> str:
    where = ('path = "REPLACE.duckdb"' if t == "duckdb" else
             'server = "REPLACE"            # localhost, or name.database.windows.net\n'
             'database = "REPLACE"\n'
             f'login = "{"windows" if t == "tsql" else "entra"}"            '
             "# windows, entra, sql, service_principal or managed_identity\n"
             '# user = ""                   # sql: user name, service_principal: application ID\n'
             '# password_from = "env:DW_PASSWORD"\n'
             "# trust_server_certificate = true     # a local server with its own certificate")
    to = json.dumps(recipients(p))
    return f"""# One file like this per environment: settings/dev.toml, settings/prod.toml, ...
# The easy way to make one: python warehouse.py setup --env dev
#
# Names only. A password is never written here. Say where it is instead:
#   "env:NAME"       an environment variable
#   "keyvault:https://<vault>.vault.azure.net/secrets/<name>"
#   "ask"            type it when asked

protected = false       # true: type the environment's name before anything changes

[warehouse]
{where}

[alerts]                # who hears about it when a deploy, load or script fails
email_to = {to}
# email_from = "warehouse@example.com"
# smtp_server = "smtp.office365.com"
# smtp_port = 587
# smtp_security = "starttls"          # starttls, ssl or none
# smtp_user = "warehouse@example.com"
# smtp_password_from = "env:DW_MAIL_PASSWORD"
# webhook_from = "env:DW_ALERT_URL"   # a Teams or Power Automate address, see alerts/README.md
"""


# ---------------------------------------------------------------- schedule
def schedule_files(p: Project, target: str, pipeline: str) -> dict[str, str]:
    at = p.output.daily_at
    if not at or p.output.output != "pipeline" or target == "duckdb":
        return {}
    zone = TIME_ZONES.get(p.keys.time_zone, "UTC")
    if target == "tsql":
        hour, minute = (int(x) for x in at.split(":"))
        return {"pipeline/adf/trigger/tr_daily_load.json": json.dumps({
            "name": "tr_daily_load", "properties": {
                "description": f"Every day at {at}. Start it when the pipeline has been tested.",
                "runtimeState": "Stopped", "type": "ScheduleTrigger",
                "pipelines": [{"pipelineReference": {"referenceName": pipeline,
                                                     "type": "PipelineReference"}}],
                "typeProperties": {"recurrence": {
                    "frequency": "Day", "interval": 1, "startTime": "2026-01-01T00:00:00",
                    "timeZone": zone, "schedule": {"minutes": [minute], "hours": [hour]}}}}},
            indent=2)}
    return {f"pipeline/fabric/{pipeline}.DataPipeline/.schedules": json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/"
                   "schedules/1.0.0/schema.json",
        "schedules": [{"enabled": False, "jobType": "Execute", "configuration": {
            "type": "Daily", "startDateTime": "2026-01-01T00:00:00",
            "endDateTime": "2036-12-31T23:59:00", "localTimeZoneId": zone, "times": [at]}}]},
        indent=2)}


# ---------------------------------------------------------------- optional automation
def automation_file(p: Project) -> dict[str, str]:
    kind = p.output.automation
    if kind == "github":
        return {".github/workflows/deploy.yml": """# Runs the same command you would type: python warehouse.py deploy --env <env>
# Start it from the Actions tab. Commit settings/<env>.toml first (it holds no passwords) and
# add DW_PASSWORD and DW_ALERT_URL as secrets of the GitHub environment with the same name.
name: Deploy warehouse
on:
  workflow_dispatch:
    inputs:
      env:
        description: Environment (settings/<env>.toml)
        required: true
        default: test
jobs:
  deploy:
    runs-on: ubuntu-latest
    environment: ${{ inputs.env }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install pyodbc duckdb
      - name: Deploy
        env:
          TARGET: ${{ inputs.env }}
          DW_PASSWORD: ${{ secrets.DW_PASSWORD }}
          DW_ALERT_URL: ${{ secrets.DW_ALERT_URL }}
        run: python warehouse.py deploy --env "$TARGET" --yes
"""}
    if kind == "azure_devops":
        return {"azure-pipelines.yml": """# Runs the same command you would type: python warehouse.py deploy --env <env>
# Commit settings/<env>.toml first (it holds no passwords) and make a variable group called
# warehouse-<env> with the secrets DW_PASSWORD and DW_ALERT_URL.
trigger: none
parameters:
  - name: env
    displayName: Environment (settings/<env>.toml)
    type: string
    default: test
    values: [dev, test, prod]
variables:
  - group: warehouse-${{ parameters.env }}
pool:
  vmImage: ubuntu-latest
steps:
  - task: UsePythonVersion@0
    inputs:
      versionSpec: "3.12"
  - script: pip install pyodbc duckdb
    displayName: Install
  - script: python warehouse.py deploy --env ${{ parameters.env }} --yes
    displayName: Deploy
    env:
      DW_PASSWORD: $(DW_PASSWORD)
      DW_ALERT_URL: $(DW_ALERT_URL)
"""}
    return {}


# ---------------------------------------------------------------- alerts
def _flow_steps(to: str) -> str:
    return f"""1. Go to https://make.powerautomate.com and sign in.
2. Click **Create**, then **Instant cloud flow**, then **Skip**.
3. Search for **Teams webhook** and pick **When a Teams webhook request is received**.
4. Set **Who can trigger the flow** to **Anyone**. The address is then a secret: treat it like a
   password.
5. For email: click **+**, **Add an action**, and pick **Send an email (V2)** (Office 365 Outlook).
   - **To**: `{to}`
   - **Subject**: click the **fx** button and paste `triggerBody()?['subject']`
   - **Body**: click the **fx** button and paste `triggerBody()?['text']`
6. For Teams: click **+**, **Add an action**, and pick **Post card in a chat or channel**.
   - **Adaptive Card**: click **fx** and paste
     `string(triggerBody()?['attachments']?[0]?['content'])`
7. Click **Save**, open the first step and copy its web address."""


def alert_help(p: Project) -> str:
    to = "; ".join(recipients(p)) or "you@example.com"
    return f"""# Failure alerts

Every pipeline and script sends the same message to one web address. That address can post to
Teams, send an email, or both. It works the same in every environment.

## Email or Teams, with Power Automate

{_flow_steps(to)}

## Where the address goes

- **warehouse.py**: put the address in an environment variable, for example `DW_ALERT_URL`, and
  write `webhook_from = "env:DW_ALERT_URL"` under `[alerts]` in the settings file.
  Then test it: `python warehouse.py alert --env dev`
- **Data Factory**: a Key Vault secret named `alert-url` (another name: `alert_secret` under
  `[pipeline]`). The pipeline reads it when a run fails.
- **Fabric**: a web connection for the address. Put its ID in `alert_connection_id` under
  `[pipeline]`.

warehouse.py can also send email itself, without a flow: fill in `smtp_server` and the lines under
it in the settings file.
""" if p.target != "spark" else f"""# Failure alerts

The pipeline and the load notebook post a message to a web address. That address can post to
Teams, send an email, or both.

## Email or Teams, with Power Automate

{_flow_steps(to)}

## Where the address goes

- **Pipeline**: a Fabric web connection for the address. Use its ID in the pipeline.
- **Notebook run by hand**: put the address in an Azure Key Vault secret named `dw-alert-url`,
  then set `alert_vault` in the notebook's first code cell to the vault URL. On Databricks,
  `alert_vault` is the secret scope. The Spark property `spark.dw.alert_url` or the environment
  variable `DW_ALERT_URL` work too.

Never type the address into the notebook.
"""

