"""The Spark load notebook (Fabric Lakehouse or Databricks) with what the other targets get from
gold.load_all and warehouse.py: a run log in ops.run_log, restart, date reloads, alerts and new
columns added to existing tables. Nothing is ever dropped."""
from __future__ import annotations

from . import ops
from .compare import expected
from .design import Design, render_type
from .project import Project
from .sqlgen import (bronze_ddl, create_table, create_view, current_view_sql, dim_date_load,
                     fact_reload, finalize, gold_ddl, gold_loads, schema_ddl, silver_select)

# Defaults. Fabric and Databricks jobs replace them (see the first code cell below).
PARAMETERS = '''# Parameters. A pipeline or job can replace these. By hand, change them here.
run_id = ""          # your own ID for the run; made up when empty
restart = False      # True: carry on at the step that failed last time
reload_from = ""     # "2026-03-01": also compare every fact row dated from this day
reload_to = ""       # empty: until today
in_pipeline = False  # the pipeline sets True: it sends the alert itself
alert_vault = ""     # where the alert address is kept: Key Vault URL, or Databricks secret scope
alert_secret = "dw-alert-url"    # the secret's name. Never write the address itself here
'''

HELPERS = '''# Helpers: run log, restart and alerts. No need to change this cell.
import json
import os
import urllib.request
import uuid
from datetime import date, datetime, timezone

LOG = "`ops`.`run_log`"

for _name in ("run_id", "restart", "reload_from", "reload_to", "alert_vault", "alert_secret"):
    try:        # Databricks passes job parameters as widgets
        globals()[_name] = dbutils.widgets.get(_name)
    except Exception:
        pass


def sql(query, **args):
    return spark.sql(query, args=args) if args else spark.sql(query)


def on(value):
    return str(value).strip().lower() in ("true", "1", "yes")


def log_row(no, name, status, before=None, message=None):
    ended = "NULL" if status == "running" else "CURRENT_TIMESTAMP()"
    sql(f"INSERT INTO {LOG} (run_id, step_no, step, status, started_at, ended_at, rows_before, "
        f"rows_after, message) VALUES (:run_id, :no, :name, :status, CURRENT_TIMESTAMP(), "
        f"{ended}, :before, NULL, :message)", run_id=RUN_ID, no=no, name=name, status=status,
        before=before, message=message)


def log_end(no, status, after=None, message=None):
    sql(f"UPDATE {LOG} SET status = :status, ended_at = CURRENT_TIMESTAMP(), "
        f"rows_after = :after, message = :message WHERE run_id = :run_id AND step_no = :no",
        status=status, after=after, message=message, run_id=RUN_ID, no=no)


def count(table):
    schema, name = table.split(".", 1)
    return spark.sql(f"SELECT COUNT(*) AS c FROM `{schema}`.`{name}`").collect()[0]["c"]


def alert_address():
    """An environment variable, a Spark property, or a secret. Never a value in this file."""
    url = os.environ.get("DW_ALERT_URL") or spark.conf.get("spark.dw.alert_url", "")
    if url or not alert_vault:
        return url
    for library in ("notebookutils", "mssparkutils"):        # Fabric
        if library in globals():
            return globals()[library].credentials.getSecret(alert_vault, alert_secret)
    return dbutils.secrets.get(scope=alert_vault, key=alert_secret)      # Databricks


def alert(message, what="Warehouse load failed", always=False):
    """always: also in a pipeline, which only tells people about failures itself."""
    if not ALERTS or (on(in_pipeline) and not always):
        return
    try:
        url = alert_address()
        if not url:
            print("No alert address is set, so nobody was told. See alerts/README.md.")
            return
        subject = f"{what}: {PROJECT}"
        text = f"Run {RUN_ID}. {message} Look in ops.run_log."
        card = {"type": "message", "to": ALERT_TO, "subject": subject, "text": text,
                "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                                 "content": {"type": "AdaptiveCard", "version": "1.4", "body": [
                                     {"type": "TextBlock", "weight": "Bolder", "wrap": True,
                                      "text": subject},
                                     {"type": "TextBlock", "wrap": True, "text": text}]}}]}
        request = urllib.request.Request(url, data=json.dumps(card).encode(),
                                         headers={"Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=30)
    except Exception as error:      # never hide the failure itself, never print the address
        print("The alert could not be sent:", type(error).__name__)


def fail(no, name, error, logged=False):
    """Write the failure down, tell someone, and raise it again."""
    message = f"Step {name}: {error}"[:2000]
    try:
        if logged:
            log_end(no, "failed", message=message)
        else:
            log_row(no, name, "failed", message=message)
        log_end(0, "failed", message=message)
    except Exception as problem:
        print("Could not write ops.run_log:", type(problem).__name__)
    alert(message)
    raise RuntimeError(message) from error


def guard(name, work):
    """Run something that is not a load step, every time, restart or not."""
    try:
        work()
    except Exception as error:
        fail(9001, name, error)


def step(name, table, statements, when=True):
    """One logged load step: all the statements for one gold table."""
    no = len(BRONZE) + STEPS.index(name) + 1
    if not when or STEPS.index(name) < FIRST:
        return
    started = False
    try:
        before = count(table)
        log_row(no, name, "running", before=before)
        started = True
        for statement in statements:
            spark.sql(statement)
        log_end(no, "ok", after=count(table))
    except Exception as error:
        fail(no, name, error, logged=started)
    print("ok", name)
'''

START = '''# Start of the run.
RUN_ID = str(run_id or "").strip() or str(uuid.uuid4())
FIRST = 0       # position in STEPS to start at


def start():
    global FIRST, RELOAD_FROM, RELOAD_TO
    spark.sql("CREATE SCHEMA IF NOT EXISTS `ops`")
    spark.sql(LOG_TABLE)
    last = sql(f"SELECT run_id, status FROM {LOG} WHERE step_no = 0 AND run_id IN (SELECT run_id "
               f"FROM {LOG} WHERE step_no BETWEEN 1 AND 8999 AND step NOT LIKE 'bronze.%') "
               "ORDER BY started_at DESC LIMIT 1").collect() if on(restart) else []
    if last and last[0]["status"] != "ok":
        failed = sql(f"SELECT step FROM {LOG} WHERE run_id = :run_id AND step_no BETWEEN 1 AND "
                     "8999 AND step NOT LIKE 'bronze.%' AND status NOT IN ('ok', 'warning') "
                     "ORDER BY step_no LIMIT 1", run_id=last[0]["run_id"]).collect()
        name = failed[0]["step"] if failed else ""
        if name.endswith(" date reload") and not str(reload_from or "").strip():
            raise ValueError("The last run was a date reload, and it failed. Run it again with "
                             "reload_from filled in: a restart has no dates.")
        # By name, and a table that is new since then is not skipped either.
        done = {r["step"] for r in sql(
            f"SELECT s.step FROM {LOG} AS s JOIN {LOG} AS r ON r.run_id = s.run_id AND r.step_no "
            "= 0 WHERE s.step_no BETWEEN 1 AND 8999 AND s.status IN ('ok', 'warning') AND r.status "
            "<> 'ok' AND "
            f"r.started_at > COALESCE((SELECT MAX(g.started_at) FROM {LOG} AS g WHERE g.step_no "
            "= 0 AND g.status = 'ok'), CAST('1900-01-01' AS TIMESTAMP))").collect()}
        left = [i for i, x in enumerate(STEPS) if name and (
            x == name or (x not in done and not x.endswith(" date reload")))]
        if left:
            FIRST = left[0]
            print("Restart: carrying on at", STEPS[FIRST])
    sql(f"DELETE FROM {LOG} WHERE run_id = :run_id", run_id=RUN_ID)      # the same run again
    log_row(0, "run", "running")
    # Dates are checked here, before they go into any SQL.
    RELOAD_FROM = RELOAD_TO = ""
    if str(reload_from or "").strip():
        RELOAD_FROM = date.fromisoformat(str(reload_from).strip()).isoformat()
        end = str(reload_to or "").strip() or datetime.now(timezone.utc).date().isoformat()
        RELOAD_TO = date.fromisoformat(end).isoformat()


def dated(query):
    return query.replace("{from}", RELOAD_FROM).replace("{to}", RELOAD_TO)


guard("start", start)
'''

UPGRADE = '''

def upgrade():
    """Create what is missing and add new columns to live tables. Never drops anything."""
    for statement in CREATE:
        spark.sql(statement)
    for table, columns in TABLES.items():
        schema, name = table.split(".", 1)
        have = {c.lower() for c in spark.table(f"`{schema}`.`{name}`").columns}
        new = [f"`{c}` {kind}" for c, kind in columns.items() if c.lower() not in have]
        if new:
            spark.sql(f"ALTER TABLE `{schema}`.`{name}` ADD COLUMNS ({', '.join(new)})")
            print("Added to", table, ":", ", ".join(new))
    for statement in VIEWS:
        spark.sql(statement)
    for no, table in enumerate(BRONZE, 1):      # what arrived, for the log
        log_row(no, table, "ok")
        log_end(no, "ok", after=count(table))


guard("upgrade tables", upgrade)
'''

FINISH = '''# End of the run.
log_end(0, "ok")
print("Load finished. Run", RUN_ID)
'''


def py_sql(sql: str) -> str:
    """The SQL as a Python literal. Raw, because Spark SQL has its own backslashes."""
    sql = sql.strip().rstrip(";")
    if '"""' in sql or sql.endswith("\\"):
        return repr(sql)
    return f'r"""\n{sql}\n"""'


def _list(name: str, items: list[str]) -> str:
    return f"{name} = [\n" + "".join(f"{x},\n" for x in items) + "]\n"


def _step(name: str, statements: list[tuple[str, str]], extra: str = "") -> str:
    body = "".join(f"    # {label}\n    {text},\n" for label, text in statements)
    return f'step("{name}", "{name.split(" ")[0]}", [\n{body}]{extra})\n'


def steps(d: Design, years: tuple[int, int]) -> list[tuple[str, str]]:
    """[(step name, cell text)] in load order: dim_date, dimensions, facts, date reloads."""
    out = []
    if d.date_dim:
        sql = dim_date_load("spark", *years)
        out.append(("gold.dim_date", _step("gold.dim_date", [(f"{years[0]} to {years[1]}",
                                                              py_sql(sql))])))
    for g, stmts in gold_loads(d):
        name = f"gold.{g.name}"
        out.append((name, _step(name, [(s.label, py_sql(finalize(s.sql, "spark")))
                                       for s in stmts])))
    for g in d.gold:
        found = fact_reload(d, g)
        if found:
            name = f"gold.{g.name} date reload"
            out.append((name, _step(name, [(s.label, "dated(" + py_sql(ops._swap_days(
                finalize(s.sql, "spark"), "spark", "DATE '{from}'", "DATE '{to}'")) + ")")
                for s in found], ", when=bool(RELOAD_FROM)")))
    return out


def upgrade_cell(d: Design, p: Project) -> str:
    create = schema_ddl("spark") + [sql for _, sql in bronze_ddl(d)] + \
        [sql for _, sql in gold_ddl(d) if not sql.startswith("CREATE OR REPLACE VIEW")]
    views = [create_view("silver", s.name, silver_select(s, p.rules)[0], "spark")
             for s in d.silver]
    views += [create_view("gold", f"{g.name}_current", current_view_sql(g), "spark")
              for g in d.gold if g.durable_key]
    tables = "".join(
        f"    {table!r}: {{" + ", ".join(f"{n!r}: {render_type(ct, 'spark')!r}"
                                         for n, ct, _ in cols) + "},\n"
        for table, cols in expected(d).items())
    return ("# Tables: create what is missing, add new columns, refresh the views.\n"
            + _list("CREATE", [py_sql(x) for x in create])
            + _list("VIEWS", [py_sql(x) for x in views])
            + f"TABLES = {{\n{tables}}}\n" + UPGRADE)


def cells(d: Design, p: Project, years: tuple[int, int], before_gold: list[dict],
          cell) -> list[dict]:
    """cell(text, kind="code") makes one notebook cell."""
    loads = steps(d, years)
    parameters = cell(PARAMETERS)
    parameters["metadata"] = {"tags": ["parameters"]}
    settings = (f"PROJECT = {(p.name or p.output.project_name)!r}\n"
                f"ALERTS = {bool(p.output.failure_alert)}\n"
                f"ALERT_TO = {p.output.alert_to!r}\n"
                f"BRONZE = {[f'bronze.{s.bronze_name}' for s in d.silver]!r}\n"
                f"LOG_TABLE = {py_sql(create_table('ops', 'run_log', ops.RUN_LOG, 'spark'))}\n"
                + _list("STEPS", [repr(name) for name, _ in loads]))
    return [cell("# Load gold (generated by DW Wizard)\n", "markdown"),
            cell("Attach the lakehouse that holds the bronze, silver and gold schemas, then "
                 "**Run all**. Every step is logged in `ops.run_log`. After a failure, set "
                 "`restart = True` below and run all again.", "markdown"),
            parameters, cell(HELPERS), cell(settings), cell(START), cell(upgrade_cell(d, p)),
            *before_gold, *[cell(text) for _, text in loads], cell(FINISH)]

