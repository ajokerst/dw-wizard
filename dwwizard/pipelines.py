"""Pipeline definitions: Azure Data Factory JSON, Fabric Data Factory items, or a DuckDB runner.

One list of activities is built for both services. They differ in how an activity names its
data: ADF points at dataset files, Fabric carries the dataset inside the activity. Fabric
output uses the Git integration layout (<name>.DataPipeline/pipeline-content.json plus
.platform), so the folder can go into the repository a workspace is connected to.

File sources with "file folders" on follow one routine per table:
  <folder>/Input -> bronze -> <folder>/Archived, or <folder>/UnProcessed and stop on failure.
Only files that were there when the run started are touched, and an empty Input folder never
empties bronze.
"""
from __future__ import annotations

import json
import re
import uuid

from .design import Design, STable
from .project import Project

PIPELINE = "pl_load_warehouse"
FILE_KINDS = ("csv", "file", "demo")
STARTED = {"value": "@pipeline().TriggerTime", "type": "Expression"}
POLICY = {"timeout": "0.02:00:00", "retry": 1, "retryIntervalInSeconds": 60}
DB_TYPES = {        # engine -> (linked service, dataset, copy source)
    "azuresql": ("AzureSqlDatabase", "AzureSqlTable", "AzureSqlSource"),
    "sqlserver": ("SqlServer", "SqlServerTable", "SqlServerSource"),
    "fabric": ("Warehouse", "WarehouseTable", "WarehouseSource"),
    "postgres": ("PostgreSqlV2", "PostgreSqlV2Table", "PostgreSqlV2Source"),
    "duckdb": ("Odbc", "OdbcTable", "OdbcSource"),
}


def expr(text: str) -> dict:
    return {"value": text, "type": "Expression"}


def source_kind(p: Project, s: STable) -> str:
    info = p.sources.get(s.source)
    return info.kind if info else "csv"


def engine_of(p: Project, source: str) -> str:
    info = p.sources.get(source)
    conn = (info.connection or {}) if info else {}
    kind = str(conn.get("kind") or "sqlserver")
    if kind == "sqlserver" and str(conn.get("server") or "").lower().endswith(
            ".database.windows.net"):
        return "azuresql"
    return kind if kind in DB_TYPES else "sqlserver"


def empties_bronze(p: Project, s: STable) -> bool:
    """Full copies replace bronze. So does a source nobody made a choice for: a whole reload
    is always right, only slower."""
    return s.extract == "full" or s.source not in p.extracts


def file_of(p: Project, s: STable) -> dict:
    info = p.sources.get(s.source)
    files = {k.lower(): v for k, v in ((info.files or {}) if info else {}).items()}
    return files.get(s.table.lower(), {})


def is_excel(p: Project, s: STable) -> bool:
    return file_of(p, s).get("name", "").lower().endswith((".xlsx", ".xlsm"))


def after(*names: str, on: tuple[str, ...] = ("Succeeded",)) -> list[dict]:
    return [{"activity": n, "dependencyConditions": list(on)} for n in names]


class Service:
    """How ADF or Fabric wants a dataset, a sink and a connection written down."""

    def __init__(self, d: Design, p: Project):
        self.d, self.p = d, p
        self.fabric = d.target in ("fabric", "spark")
        self.files: dict[str, str] = {}
        self.note = "Set the connection after import"

    # ---- datasets
    def dataset(self, name: str, typ: str, props: dict, service: str,
                params: dict | None = None) -> dict:
        """ADF: write the dataset file and return a reference. Fabric: the dataset itself."""
        if not self.fabric:
            body = json.loads(json.dumps(props).replace("@param.", "@dataset()."))
            self.files.setdefault(f"pipeline/adf/dataset/{name}.json", json.dumps({
                "name": name, "properties": {
                    "linkedServiceName": {"referenceName": service,
                                          "type": "LinkedServiceReference"},
                    **({"parameters": {k: {"type": "string"} for k in params}} if params else {}),
                    "type": typ, "typeProperties": body}}, indent=2))
            return {"referenceName": name, "type": "DatasetReference",
                    **({"parameters": {k: expr(v) if str(v).startswith("@") else v
                                       for k, v in params.items()}} if params else {})}
        text = json.dumps(props)
        for k, v in (params or {}).items():
            new = v[1:] if str(v).startswith("@") else "'" + str(v).replace("'", "''") + "'"
            text = text.replace(f"@param.{k}", "@" + json.dumps(new)[1:-1])
        return {"annotations": [], "type": typ, "schema": [],
                "typeProperties": json.loads(text), **self.connection(service)}

    def connection(self, service: str) -> dict:
        place = service.removeprefix("ls_").upper()
        if service == "ls_warehouse":
            spark = self.d.target == "spark"
            kind = "Lakehouse" if spark else "DataWarehouse"
            return {"linkedService": {"name": "WAREHOUSE_OR_LAKEHOUSE_NAME", "properties": {
                "annotations": [], "type": kind, "typeProperties": {
                    "workspaceId": "WORKSPACE_ID", "artifactId": f"{kind.upper()}_ID",
                    **({"rootFolder": "Tables"} if spark else
                       {"endpoint": "REPLACE_WAREHOUSE_SQL_ENDPOINT"})}}}}
        if service == "ls_files":
            return {"linkedService": {"name": "FILES_LAKEHOUSE_NAME", "properties": {
                "annotations": [], "type": "Lakehouse", "typeProperties": {
                    "workspaceId": "WORKSPACE_ID", "artifactId": "FILES_LAKEHOUSE_ID",
                    "rootFolder": "Files"}}}}
        return {"externalReferences": {"connection": f"CONNECTION_ID_OF_{place}"}}

    def place(self, folder: str, name: str | dict | None = None) -> dict:
        loc = {"type": "LakehouseLocation" if self.fabric else "AzureBlobFSLocation",
               "folderPath": folder if isinstance(folder, dict) else folder}
        if not self.fabric:
            loc["fileSystem"] = "REPLACE_CONTAINER"
        if name:
            loc["fileName"] = name
        return loc

    def store(self, what: str = "Read", **more) -> dict:
        return {"type": f"{'Lakehouse' if self.fabric else 'AzureBlobFS'}{what}Settings", **more}

    def bronze(self, table: str) -> dict:
        if self.d.target == "spark":
            typ = "LakehouseTable"
        else:
            typ = "DataWarehouseTable" if self.fabric else "AzureSqlTable"
        if table.startswith("@"):
            return self.dataset("ds_bronze_table", typ, {"schema": "bronze",
                                                         "table": expr("@param.table")},
                                "ls_warehouse", {"table": table})
        return self.dataset(f"ds_bronze_{table}", typ, {"schema": "bronze", "table": table},
                            "ls_warehouse")

    def sink(self, table: str, full: bool | None) -> dict:
        """full: empty bronze first. None: decided per item inside the file loop."""
        t = self.d.target
        if t == "spark":
            mode = "Overwrite" if full else "Append"
            return {"type": "LakehouseTableSink", "partitionOption": "None",
                    "tableActionOption": expr("@if(item().full, 'Overwrite', 'Append')")
                    if full is None else mode}
        out: dict = {"type": "DataWarehouseSink", "allowCopyCommand": True} if t == "fabric" \
            else {"type": "AzureSqlSink", "writeBehavior": "insert"}
        if full is None:
            out["preCopyScript"] = expr("@if(item().full, concat('TRUNCATE TABLE [bronze].[', "
                                        "item().table, ']'), '')")
        elif full:
            out["preCopyScript"] = f"TRUNCATE TABLE [bronze].[{table}]"
        return out

    def copy(self, name: str, source: dict, src_ds: dict, sink: dict, sink_ds: dict,
             depends: list | None = None, note: str = "", extra: dict | None = None) -> dict:
        a: dict = {"name": name[:55], "type": "Copy", "dependsOn": depends or [],
                   "policy": dict(POLICY)}
        if note:
            a["description"] = note
        if self.fabric:
            a["typeProperties"] = {"source": {**source, "datasetSettings": src_ds},
                                   "sink": {**sink, "datasetSettings": sink_ds}, **(extra or {})}
        else:
            a["typeProperties"] = {"source": source, "sink": sink, **(extra or {})}
            a["inputs"], a["outputs"] = [src_ds], [sink_ds]
        return a

    def stamp(self, file: bool, origin: str = "") -> list[dict]:
        if not self.d.load_columns:
            return []
        return [{"name": "dw_run_id", "value": expr("@pipeline().RunId")},
                {"name": "dw_source_file", "value": "$$FILEPATH" if file else origin},
                {"name": "dw_loaded_at", "value": expr("@utcNow()")}]


# ---------------------------------------------------------------- landing
def _file_dataset(sv: Service, excel: bool, folder: str, delimiter: str, sheet: str,
                  name: str = "ds_files") -> dict:
    if excel:
        return sv.dataset(f"{name}_excel", "Excel", {
            "location": sv.place(expr("@param.folder")), "sheetName": expr("@param.sheet"),
            "firstRowAsHeader": True}, "ls_files", {"folder": folder, "sheet": sheet})
    return sv.dataset(f"{name}_csv", "DelimitedText", {
        "location": sv.place(expr("@param.folder")), "columnDelimiter": expr("@param.delimiter"),
        "quoteChar": '"', "escapeChar": '"', "firstRowAsHeader": True},
        "ls_files", {"folder": folder, "delimiter": delimiter})


def land_files(sv: Service, tables: list[STable], excel: bool) -> dict:
    """A loop over file tables: Input -> bronze -> Archived, or UnProcessed on failure."""
    p, ext = sv.p, "xlsx" if excel else "csv"
    items = [{"table": s.bronze_name, "folder": s.table, "full": empties_bronze(p, s),
              "delimiter": file_of(p, s).get("delimiter") or ",",
              "sheet": file_of(p, s).get("sheet") or "Sheet1"} for s in tables]
    label = "Excel" if excel else "text"
    pattern = "*" if excel else "*.*"
    inbox = "@concat(item().folder, '/Input')"
    window = {"modifiedDatetimeEnd": STARTED}
    binary = (lambda folder: sv.dataset("ds_files_binary", "Binary", {
        "location": sv.place(expr("@param.folder"))}, "ls_files", {"folder": folder}))
    read = sv.store("Read", recursive=False, wildcardFileName=pattern, **window)
    if not sv.fabric:
        read["wildcardFolderPath"] = expr(inbox)
    source = {"type": "ExcelSource" if excel else "DelimitedTextSource", "storeSettings": read,
              **({} if excel else {"formatSettings": {"type": "DelimitedTextReadSettings"}})}
    if sv.stamp(True):
        source["additionalColumns"] = sv.stamp(True)
    land = sv.copy("Copy file to bronze", source,
                   _file_dataset(sv, excel, inbox, "@item().delimiter", "@item().sheet"),
                   sv.sink("", None), sv.bronze("@item().table"))

    def move(name: str, to: str, depends: list) -> list[dict]:
        dated = f"@concat(item().folder, '/{to}/', formatDateTime(pipeline().TriggerTime, " \
                "'yyyyMMdd_HHmmss'))"
        copy = sv.copy(name, {"type": "BinarySource", "storeSettings": read},
                       binary(inbox), {"type": "BinarySink", "storeSettings":
                                       sv.store("Write")}, binary(dated), depends)
        remove: dict = {"name": f"Clear Input after {to}"[:55], "type": "Delete",
                        "dependsOn": after(copy["name"]), "policy": dict(POLICY),
                        "typeProperties": {"enableLogging": False, "storeSettings": read}}
        if sv.fabric:
            remove["typeProperties"]["datasetSettings"] = binary(inbox)
        else:
            remove["typeProperties"]["dataset"] = binary(inbox)
        return [copy, remove]
    good = move("Archive file", "Archived", after(land["name"]))
    bad = move("Set aside file", "UnProcessed", after(land["name"], on=("Failed",)))
    stop = {"name": "Stop on bad file", "type": "Fail", "dependsOn": after(bad[1]["name"]),
            "typeProperties": {"message": expr("@concat('Could not load the files in ', "
                                               "item().folder, '/Input. They are in UnProcessed.')"),
                               "errorCode": "BAD_FILE"}}
    look: dict = {"name": "List files", "type": "GetMetadata", "dependsOn": [],
                  "policy": dict(POLICY), "typeProperties": {
                      "fieldList": ["childItems"],
                      "storeSettings": sv.store("Read", recursive=False, **window)}}
    if sv.fabric:
        look["typeProperties"]["datasetSettings"] = binary(inbox)
    else:
        look["typeProperties"]["dataset"] = binary(inbox)
    gate = {"name": "Any files", "type": "IfCondition", "dependsOn": after("List files"),
            "description": "No file: bronze keeps what it has. An empty folder must not look "
                           "like an empty source.",
            "typeProperties": {
                "expression": expr("@greater(length(activity('List files').output.childItems), 0)"),
                "ifTrueActivities": [land, *good, *bad, stop]}}
    return {"name": f"Land {label} files", "type": "ForEach", "dependsOn": [],
            "typeProperties": {"items": expr("@json('" + json.dumps(items).replace("'", "''")
                                             + "')"), "isSequential": False, "batchCount": 5,
                               "activities": [look, gate]},
            "description": f"{len(items)} {ext} table(s)"}


def land_table(sv: Service, s: STable) -> dict:
    """One Copy activity for one source table (database, API, or a plain file drop)."""
    p = sv.p
    kind, full = source_kind(p, s), s.extract == "full"
    service, name = f"ls_src_{s.source}", f"ds_src_{s.bronze_name}"
    if kind == "db":
        engine = engine_of(p, s.source)
        _, ds_type, src_type = DB_TYPES[engine]
        source: dict = {"type": src_type}
        ds = sv.dataset(name, ds_type, {"schema": s.schema_name, "table": s.table}, service)
        note = f"{engine} table {s.schema_name}.{s.table}"
    elif kind == "json":
        source = {"type": "RestSource", "requestMethod": "GET"}
        ds = sv.dataset(name, "RestResource", {"relativeUrl": "REPLACE", "requestMethod": "GET"},
                        service)
        note = f"API entity {p.sources[s.source].entity}; set the URL and pagination"
    elif is_excel(p, s):
        f = file_of(p, s)
        source = {"type": "ExcelSource", "storeSettings": sv.store("Read", recursive=False)}
        ds = sv.dataset(name, "Excel", {
            "location": sv.place("REPLACE", f["name"]), "sheetName": f.get("sheet") or "Sheet1",
            "firstRowAsHeader": True}, service)
        note = f"Excel file {f['name']}"
    else:
        f = file_of(p, s)
        source = {"type": "DelimitedTextSource",
                  "storeSettings": sv.store("Read", recursive=False),
                  "formatSettings": {"type": "DelimitedTextReadSettings"}}
        ds = sv.dataset(name, "DelimitedText", {
            "location": sv.place("REPLACE", f.get("name") or f"{s.table}.csv"),
            "columnDelimiter": f.get("delimiter") or ",", "quoteChar": '"', "escapeChar": '"',
            "firstRowAsHeader": True}, service)
        note = f"CSV extract of {s.schema_name}.{s.table}"
    stamp = sv.stamp(kind in FILE_KINDS, f"{s.source}.{s.schema_name}.{s.table}")
    if stamp:
        source["additionalColumns"] = stamp
    if not full and s.source in p.extracts:
        note += (". This source sends changes only: filter the source query to new and changed "
                 "rows" + (f" ({s.order_by} after the last run)." if s.order_by else "."))
    return sv.copy(f"Copy {s.bronze_name}", source, ds,
                   sv.sink(s.bronze_name, empties_bronze(p, s)),
                   sv.bronze(s.bronze_name), note=note)


# ---------------------------------------------------------------- the pipeline
def alert(sv: Service, last: str) -> list[dict]:
    """Post to a webhook when anything failed, then fail the run (a handled error would
    otherwise turn it green)."""
    card = {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4", "body": [
                {"type": "TextBlock", "size": "Medium", "weight": "Bolder",
                 "text": "Warehouse load failed"},
                {"type": "TextBlock", "wrap": True, "text":
                 "Pipeline @{pipeline().Pipeline}, run @{pipeline().RunId}, started "
                 "@{pipeline().TriggerTime} (UTC)."}]}}]}
    props: dict = {"method": "POST", "headers": {"Content-Type": "application/json"},
                   "body": expr(json.dumps(card))}
    out: dict = {"name": "Tell the team", "dependsOn": after(last, on=("Failed", "Skipped")),
                 "policy": {**POLICY, "timeout": "0.00:10:00", "secureInput": True}}
    if sv.fabric:
        out |= {"type": "WebActivity", "typeProperties": {**props, "relativeUrl": ""},
                "externalReferences": {"connection": "CONNECTION_ID_OF_ALERT_WEBHOOK"}}
    else:
        out |= {"type": "WebActivity", "typeProperties": {
            **props, "url": expr("@pipeline().parameters.alert_url")}}
    return [out, {"name": "Mark run failed", "type": "Fail",
                  "dependsOn": after("Tell the team", on=("Completed",)),
                  "typeProperties": {"message": "A step failed. See the activity runs.",
                                     "errorCode": "LOAD_FAILED"}}]


def activities(sv: Service, checks_sql: str | None, checks_notebook: bool) -> list[dict]:
    d, p = sv.d, sv.p
    acts: list[dict] = []
    loose = d.silver
    if p.output.file_folders:
        drops = [s for s in d.silver if source_kind(p, s) in FILE_KINDS]
        loose = [s for s in d.silver if s not in drops]
        for excel in (False, True):
            some = [s for s in drops if is_excel(p, s) is excel]
            if some:
                acts.append(land_files(sv, some, excel))
    acts += [land_table(sv, s) for s in loose]
    landed = after(*[a["name"] for a in acts])
    ls_wh = {"linkedServiceName": {"referenceName": "ls_warehouse",
                                   "type": "LinkedServiceReference"}} if not sv.fabric else \
        sv.connection("ls_warehouse")
    if d.target == "spark":
        acts.append({"name": "Load gold", "type": "TridentNotebook", "dependsOn": landed,
                     "policy": dict(POLICY),
                     "typeProperties": {"notebookId": "NOTEBOOK_ID_OF_nb_load_gold",
                                        "workspaceId": "WORKSPACE_ID"}})
    else:
        acts.append({"name": "Load gold", "type": "SqlServerStoredProcedure",
                     "dependsOn": landed, "policy": {**POLICY, "retry": 0},
                     "typeProperties": {"storedProcedureName": "[gold].[load_all]"}, **ls_wh})
    if checks_notebook:
        acts.append({"name": "Data quality", "type": "TridentNotebook",
                     "dependsOn": after("Load gold"), "policy": dict(POLICY),
                     "typeProperties": {"notebookId": "NOTEBOOK_ID_OF_nb_run_checks",
                                        "workspaceId": "WORKSPACE_ID"}})
    elif checks_sql:
        acts.append({"name": "Data quality", "type": "Script", "dependsOn": after("Load gold"),
                     "policy": dict(POLICY),
                     "typeProperties": {"scripts": [{"type": "Query", "text": checks_sql}]},
                     **ls_wh})
    if p.output.failure_alert:
        acts += alert(sv, acts[-1]["name"])
    return acts


def _linked(name: str, typ: str, props: dict, note: str = "") -> str:
    return json.dumps({"name": name, "properties": {
        "type": typ, "typeProperties": props, **({"annotations": [note]} if note else {})}},
        indent=2)


def service_files(d: Design, p: Project, checks_sql: str | None,
                  checks_notebook: bool) -> dict[str, str]:
    """Everything the chosen service needs: the pipeline, datasets and connections."""
    sv = Service(d, p)
    acts = activities(sv, checks_sql, checks_notebook)
    about = ("Generated by DW Wizard: copy sources to bronze, load silver and gold, run data "
             "quality checks.")
    body: dict = {"description": about, "activities": acts, "annotations": ["dw-wizard"]}
    files = sv.files
    if sv.fabric:
        root = f"pipeline/fabric/{PIPELINE}.DataPipeline"
        files[f"{root}/pipeline-content.json"] = json.dumps({"properties": body}, indent=2)
        # Fabric matches items to files by logicalId, so the same project keeps the same id.
        seed = uuid.uuid5(uuid.NAMESPACE_URL, f"dw-wizard/{p.output.project_name}/{PIPELINE}")
        files[f"{root}/.platform"] = json.dumps({
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/"
                       "platformProperties/2.0.0/schema.json",
            "metadata": {"type": "DataPipeline", "displayName": PIPELINE, "description": about},
            "config": {"version": "2.0", "logicalId": str(seed)}}, indent=2)
        return files
    if p.output.failure_alert:
        body["parameters"] = {"alert_url": {"type": "SecureString"}}
    files[f"pipeline/adf/pipeline/{PIPELINE}.json"] = json.dumps(
        {"name": PIPELINE, "properties": body}, indent=2)
    files["pipeline/adf/linkedService/ls_warehouse.json"] = _linked(
        "ls_warehouse", "AzureSqlDatabase", {"connectionString": "REPLACE: warehouse connection"})
    blob = {"url": "REPLACE: https://<account>.dfs.core.windows.net"}
    used = json.dumps(sorted(files.values()))
    if "ls_files" in used:
        files["pipeline/adf/linkedService/ls_files.json"] = _linked(
            "ls_files", "AzureBlobFS", blob, "The storage account that holds the Input folders")
    for src in sorted({s.source for s in d.silver}):
        if f"ls_src_{src}" not in used:
            continue
        info = p.sources.get(src)
        kind = info.kind if info else "csv"
        if kind == "db":
            typ, props = DB_TYPES[engine_of(p, src)][0], \
                {"connectionString": "REPLACE: source connection string"}
        elif kind == "json":
            typ, props = "RestService", {"url": "REPLACE: API base URL",
                                         "authenticationType": "Anonymous"}
        else:
            typ, props = "AzureBlobFS", blob
        files[f"pipeline/adf/linkedService/ls_src_{src}.json"] = _linked(
            f"ls_src_{src}", typ, props)
    return files


def placeholders(files: dict[str, str]) -> list[str]:
    """Every value to replace after import, for the README."""
    found = set()
    for path, text in files.items():
        if path.startswith("pipeline/") and path.endswith(".json"):
            found |= set(re.findall(r'"((?:REPLACE|[A-Z]+(?:_[A-Z]+)*_ID|[A-Z_]+_NAME|'
                                    r'NOTEBOOK_ID_OF|CONNECTION_ID_OF)[^"]*)"', text))
    return sorted(found)
