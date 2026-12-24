"""Pipeline definitions: Azure Data Factory JSON, Fabric Data Factory items, or a DuckDB runner.

One list of activities is built for both services. They differ in how an activity names its
data: ADF points at dataset files, Fabric carries the dataset inside the activity. Fabric
output uses the Git integration layout (<name>.DataPipeline/pipeline-content.json plus
.platform), so the folder can go into the repository a workspace is connected to.

A database source set to "changes" copies only rows changed since the newest one in bronze: a
Lookup reads that value, then the Copy filters the source on it. Without a key or a
last-changed column the whole table is copied over an emptied bronze table instead.

Nothing here holds a value of one environment (a server, an ID, an address). Each is asked for
with Service.value(), which gives a {{name}} token in ADF files and a variable library reference
in Fabric files, and is listed in deploy/pipeline.json. `warehouse.py pipeline` fills them from
settings/<env>.toml.

File sources with "file folders" on follow one routine per table:
  <folder>/Input -> bronze -> <folder>/Archived, or <folder>/UnProcessed and stop on failure.
Only files that were there when the run started are touched, and an empty Input folder never
empties bronze.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid

from .design import Design, STable
from .project import Project
from .sqlgen import lit
from . import rest_pipeline

PIPELINE = "pl_load_warehouse"
LIBRARY = "vl_warehouse"            # the Fabric variable library warehouse.py writes
VALUES_FILE = "deploy/pipeline.json"
FILE_KINDS = ("csv", "file", "demo")
STARTED = {"value": "@pipeline().TriggerTime", "type": "Expression"}
POLICY = {"timeout": "0.02:00:00", "retry": 1, "retryIntervalInSeconds": 60}
DB_TYPES = {        # engine -> (linked service, dataset, copy source)
    "azuresql": ("AzureSqlDatabase", "AzureSqlTable", "AzureSqlSource"),
    "sqlserver": ("SqlServer", "SqlServerTable", "SqlServerSource"),
    "fabric": ("Warehouse", "WarehouseTable", "WarehouseSource"),
    "postgres": ("PostgreSqlV2", "PostgreSqlV2Table", "PostgreSqlV2Source"),
    "duckdb": ("Odbc", "OdbcTable", "OdbcSource"),
    "oracle": ("Oracle", "OracleTable", "OracleSource"),          # connector version 2.0
    "mysql": ("MySql", "MySqlTable", "MySqlSource"),
    "mariadb": ("MariaDB", "MariaDBTable", "MariaDBSource"),
    "snowflake": ("SnowflakeV2", "SnowflakeV2Table", "SnowflakeV2Source"),
}
# The copy source property that holds a query.
QUERY_KEY = {"azuresql": "sqlReaderQuery", "sqlserver": "sqlReaderQuery",
             "fabric": "sqlReaderQuery", "postgres": "query", "duckdb": "query",
             "oracle": "oracleReaderQuery", "mysql": "query", "mariadb": "query",
             "snowflake": "query"}


def run_log(target: str) -> bool:
    """Spark has no procedures to log from: Fabric's own monitor covers those runs."""
    return target != "spark"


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


def _slug(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name).lower()


def after(*names: str, on: tuple[str, ...] = ("Succeeded",)) -> list[dict]:
    return [{"activity": n, "dependencyConditions": list(on)} for n in names]


class Service:
    """How ADF or Fabric wants a dataset, a sink and a connection written down."""

    def __init__(self, d: Design, p: Project):
        self.d, self.p = d, p
        self.fabric = d.target in ("fabric", "spark")
        self.files: dict[str, str] = {}
        self.names: set[str] = set()
        self.values: dict[str, dict] = {}       # every value that differs per environment

    def unique(self, name: str) -> str:
        """An activity name of at most 55 characters that no other table ended up with."""
        cut = name[:55]
        if cut in self.names:
            cut = f"{name[:48]}_{hashlib.sha1(name.encode()).hexdigest()[:6]}"
        self.names.add(cut)
        return cut

    # ---- values of one environment
    def value(self, name: str, hint: str, *, kind: str = "text", default=None,
              suggest: str = "", section: str = "pipeline", key: str = "",
              connection: bool = False):
        """Stand-in for a value that warehouse.py reads from settings/<env>.toml.
        default: used when the settings leave it out (without one it is required).
        suggest: what the project knows now, offered as a comment and by setup, never used."""
        self.values.setdefault(name, {
            "name": name, "section": section, "key": key or name, "kind": kind, "hint": hint,
            **({"default": default} if default is not None else {}),
            **({"suggest": str(suggest)} if suggest else {})})
        if not self.fabric:
            return "{{" + name + "}}"
        ref = f"@pipeline().libraryVariables.{name}"
        return ref if connection else expr(ref)

    def secret(self, name: str, hint: str, default: str) -> dict:
        """ADF: a Key Vault reference. The settings hold the secret's name, never the secret."""
        self.vault()
        default = re.sub(r"[^A-Za-z0-9-]+", "-", default)
        return {"type": "AzureKeyVaultSecret",
                "store": {"referenceName": "ls_keyvault", "type": "LinkedServiceReference"},
                "secretName": self.value(name, hint, kind="secret_name", default=default)}

    def vault(self) -> str:
        return self.value("key_vault", "address of this environment's Key Vault, "
                          "https://<name>.vault.azure.net/", kind="url")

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
        place = re.sub(r"[^A-Za-z0-9_]", "_", service.removeprefix("ls_"))
        if service == "ls_warehouse":
            spark = self.d.target == "spark"
            kind = "Lakehouse" if spark else "DataWarehouse"
            item = "lakehouse" if spark else "warehouse"
            return {"linkedService": {"name": "warehouse", "properties": {
                "annotations": [], "type": kind, "typeProperties": {
                    "workspaceId": self.workspace(),
                    "artifactId": self.value(f"{item}_id", f"ID of the {item} item (GUID, in "
                                             "its address in the browser)", kind="guid"),
                    **({"rootFolder": "Tables"} if spark else
                       {"endpoint": self.value(
                           "server", "the warehouse's SQL connection string",
                           section="warehouse", key="server")})}}}}
        if service == "ls_files":
            return {"linkedService": {"name": "files", "properties": {
                "annotations": [], "type": "Lakehouse", "typeProperties": {
                    "workspaceId": self.workspace(),
                    "artifactId": self.value("files_lakehouse_id", "ID of the lakehouse that "
                                             "holds the source files (GUID)", kind="guid"),
                    "rootFolder": "Files"}}}}
        return {"externalReferences": {"connection": self.value(
            f"{place.lower()}_connection_id", f"ID of the Fabric connection for "
            f"{service.removeprefix('ls_src_')} (Manage connections and gateways)",
            kind="guid", connection=True)}}

    def workspace(self) -> dict | str:
        return self.value("workspace_id", "ID of the Fabric workspace (GUID, after /groups/ in "
                          "its address)", kind="guid")

    def notebook(self, name: str) -> dict:
        return {"notebookId": self.value(f"notebook_id_{name}", f"ID of the notebook {name} in "
                                         "this workspace (GUID)", kind="guid"),
                "workspaceId": self.workspace()}

    def place(self, folder: str, name: str | dict | None = None) -> dict:
        loc = {"type": "LakehouseLocation" if self.fabric else "AzureBlobFSLocation",
               "folderPath": folder if isinstance(folder, dict) else folder}
        if not self.fabric:
            loc["fileSystem"] = self.container()
        if name:
            loc["fileName"] = name
        return loc

    def container(self) -> str:
        return self.value("container", "storage container (file system) of the source files")

    def files_folder(self):
        return self.value("files_folder", "folder of the source files", default="input")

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
    # Activity names must be unique in the whole pipeline, also inside loops.
    mapped = p.contracts.on or any(s.key in sv.d.removed for s in tables)
    if mapped:      # one loop copies every table, so each item says which columns to write
        for item, s in zip(items, tables):
            item["columns"] = json.dumps(translator(sv, s))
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
    land = sv.copy(f"Copy {label} file to bronze", source,
                   _file_dataset(sv, excel, inbox, "@item().delimiter", "@item().sheet"),
                   sv.sink("", None), sv.bronze("@item().table"),
                   extra={"translator": expr("@json(item().columns)")} if mapped else None)

    def move(name: str, to: str, depends: list) -> list[dict]:
        dated = f"@concat(item().folder, '/{to}/', formatDateTime(pipeline().TriggerTime, " \
                "'yyyyMMdd_HHmmss'))"
        copy = sv.copy(name, {"type": "BinarySource", "storeSettings": read},
                       binary(inbox), {"type": "BinarySink", "storeSettings":
                                       sv.store("Write")}, binary(dated), depends)
        remove: dict = {"name": f"Clear {label} Input after {to}"[:55], "type": "Delete",
                        "dependsOn": after(copy["name"]), "policy": dict(POLICY),
                        "typeProperties": {"enableLogging": False, "storeSettings": read}}
        if sv.fabric:
            remove["typeProperties"]["datasetSettings"] = binary(inbox)
        else:
            remove["typeProperties"]["dataset"] = binary(inbox)
        return [copy, remove]
    good = move(f"Archive {label} file", "Archived", after(land["name"]))
    bad = move(f"Set aside {label} file", "UnProcessed", after(land["name"], on=("Failed",)))
    stop = {"name": f"Stop on bad {label} file", "type": "Fail", "dependsOn": after(bad[1]["name"]),
            "typeProperties": {"message": expr("@concat('Could not load the files in ', "
                                               "item().folder, '/Input. They are in UnProcessed.')"),
                               "errorCode": "BAD_FILE"}}
    look: dict = {"name": f"List {label} files", "type": "GetMetadata", "dependsOn": [],
                  "policy": dict(POLICY), "typeProperties": {
                      "fieldList": ["childItems"],
                      "storeSettings": sv.store("Read", recursive=False, **window)}}
    if sv.fabric:
        look["typeProperties"]["datasetSettings"] = binary(inbox)
    else:
        look["typeProperties"]["dataset"] = binary(inbox)
    gate = {"name": f"Any {label} files", "type": "IfCondition", "dependsOn": after(look["name"]),
            "description": "No file: bronze keeps what it has. An empty folder must not look "
                           "like an empty source.",
            "typeProperties": {
                "expression": expr(f"@greater(length(activity('{look['name']}').output.childItems), 0)"),
                "ifTrueActivities": [land, *good, *bad, stop]}}
    return {"name": f"Land {label} files", "type": "ForEach", "dependsOn": [],
            "typeProperties": {"items": expr("@json('" + json.dumps(items).replace("'", "''")
                                             + "')"), "isSequential": False, "batchCount": 5,
                               "activities": [look, gate]},
            "description": f"{len(items)} {ext} table(s)"}


# A source column with a time zone may sit in bronze as UTC or as local time, and the filter
# value carries no zone. Two days cover any offset; silver drops the repeats.
ZONE_MARGIN_MINUTES = 2880
NO_DELETES = "Rows deleted in the source are not seen."


def newest_column(p: Project, s: STable) -> tuple[str, int, str]:
    """(source column a database copy can filter on, extra overlap minutes, why not)."""
    if not (s.dedupe and s.natural_key):
        return "", 0, "silver keeps every copy (no key, or de-duplication is off)"
    col = s.col(s.order_by) if s.order_by else None
    if col is None or not col.bronze:
        return "", 0, "no last-changed column"
    if s.key not in p.latest_columns and "inserted_at" in col.meanings:
        return "", 0, f"{col.bronze} only says when a row was added (pick a column in step 4b)"
    raw = next((c.source_type or c.data_type for t in p.schema_.tables
                if f"{t.source}.{t.schema_name}.{t.name}".lower() == s.key
                for c in t.columns if c.name == col.bronze), "").lower()
    base = next(t.base for n, t, _ in s.bronze_columns if n == col.bronze)
    # In SQL Server "timestamp" is a row version, not a time.
    version = raw.startswith("timestamp") and \
        engine_of(p, s.source) in ("sqlserver", "azuresql", "fabric")
    if base not in ("date", "datetime") or version:
        return "", 0, f"{col.bronze} is not a date or time in the source"
    zoned = any(x in raw for x in ("offset", "time zone", "timestamptz", "_tz", "_ltz")) \
        and "without time zone" not in raw
    return col.bronze, ZONE_MARGIN_MINUTES if zoned else 0, ""


def database_copies(d: Design, p: Project) -> list[tuple[STable, str, str]]:
    """(table, filter column or "", why it is copied in full) per changes-only database table."""
    out = []
    for s in d.silver:
        if source_kind(p, s) != "db" or p.extracts.get(s.source) != "changes":
            continue
        column, _, why = newest_column(p, s)
        if d.target == "spark":
            column, why = "", "a Lakehouse Lookup cannot read the newest value"
        out.append((s, column, why))
    return out


def _name(engine: str, name: str) -> str:
    """Quoted, with the exact case the source reported (Oracle and Snowflake: upper case)."""
    if engine in ("postgres", "duckdb", "oracle", "snowflake"):
        return '"' + name.replace('"', '""') + '"'
    if engine in ("mysql", "mariadb"):
        return "`" + name.replace("`", "``") + "`"
    return "[" + name.replace("]", "]]") + "]"


def newest_lookup(sv: Service, s: STable, column: str, minutes: int) -> dict:
    """Lookup: the newest last-changed value in bronze, less the overlap, as ISO text.
    The warehouse does the arithmetic, so the source filter compares with a plain value."""
    col = _name("sqlserver", column)
    if minutes and any(n == column and t.base == "date" for n, t, _ in s.bronze_columns):
        minutes = -(-minutes // 1440) * 1440        # a date has no time of day: whole days
    # An empty bronze table (or one with no value yet) gives a date before any row.
    sql = (f"SELECT COALESCE(CONVERT(VARCHAR(33), DATEADD(MINUTE, -{minutes}, "
           f"CAST(MAX({col}) AS DATETIME2(6))), 126), '0001-01-01T00:00:00') AS [since_value] "
           f"FROM [bronze].{_name('sqlserver', s.bronze_name)}")
    source = {"type": "DataWarehouseSource" if sv.fabric else "AzureSqlSource",
              "sqlReaderQuery": sql}
    a: dict = {"name": sv.unique(f"Newest in {s.bronze_name}"), "type": "Lookup",
               "dependsOn": [], "policy": dict(POLICY),
               "typeProperties": {"source": source, "firstRowOnly": True}}
    ds = sv.bronze(s.bronze_name)
    if sv.fabric:
        source["datasetSettings"] = ds
    else:
        a["typeProperties"]["dataset"] = ds
    return a


def column_list(engine: str, s: STable) -> str:
    return ", ".join(_name(engine, n) for n, _, _ in s.bronze_columns)


def translator(sv: Service, s: STable, path: bool = False) -> dict:
    """Copy only the columns bronze has: a file or an API may still send removed ones."""
    names = [n for n, _, _ in s.bronze_columns]
    pairs = [{"source": {"path": f"$['{n}']"} if path else {"name": n}, "sink": {"name": n}}
             for n in names]
    pairs += [{"source": {"name": x["name"]}, "sink": {"name": x["name"]}} for x in sv.stamp(True)]
    return {"type": "TabularTranslator", "mappings": pairs}


def newer_rows_query(engine: str, s: STable, column: str, lookup: str,
                     columns: str = "*") -> dict:
    """The source query. Ordered, so a copy that stops half way has loaded only the oldest
    rows and the next run starts before the ones it missed. The reload_from pipeline
    parameter, when filled in, replaces the newest value in bronze."""
    col = _name(engine, column)
    since = (f"'@{{if(empty(pipeline().parameters.reload_from), activity('{lookup}')"
             ".output.firstRow.since_value, pipeline().parameters.reload_from)}'")
    # since is ISO text, 2026-03-01T10:00:00.000000, or a plain date typed into reload_from.
    value = {"postgres": f"CAST({since} AS TIMESTAMP)",
             "duckdb": f"CAST({since} AS TIMESTAMP)",
             "oracle": f"TO_TIMESTAMP(REPLACE(SUBSTR({since}, 1, 19), 'T', ' '), "
                       "'YYYY-MM-DD HH24:MI:SS')",
             "mysql": f"CAST(REPLACE({since}, 'T', ' ') AS DATETIME(6))",
             "mariadb": f"CAST(REPLACE({since}, 'T', ' ') AS DATETIME(6))",
             "snowflake": f"CAST({since} AS TIMESTAMP_NTZ)",
             }.get(engine, f"CONVERT(DATETIME2(6), {since}, 126)")
    return expr(f"SELECT {columns} FROM {_name(engine, s.schema_name)}.{_name(engine, s.table)} "
                f"WHERE {col} >= {value} OR {col} IS NULL ORDER BY {col}")


def land_table(sv: Service, s: STable) -> list[dict]:
    """The activities for one source table (database, API, or a plain file drop): one Copy,
    with a Lookup before it when only newer database rows are copied."""
    p = sv.p
    kind, full = source_kind(p, s), s.extract == "full"
    service, name = f"ls_src_{s.source}", f"ds_src_{s.bronze_name}"
    if kind == "rest":
        return rest_pipeline.land(sv, s)
    extra: dict = {}
    if kind == "db":
        engine = engine_of(p, s.source)
        _, ds_type, src_type = DB_TYPES[engine]
        source: dict = {"type": src_type}
        mysql = engine in ("mysql", "mariadb")
        ds = sv.dataset(name, ds_type, {} if mysql else
                        {"schema": s.schema_name, "table": s.table}, service)
        note = f"{engine} table {s.schema_name}.{s.table}"
        if mysql:       # the dataset names no table: the query does
            source[QUERY_KEY[engine]] = (f"SELECT * FROM {_name(engine, s.schema_name)}."
                                         f"{_name(engine, s.table)}")
        if engine == "snowflake":   # Snowflake unloads to blob storage first
            source["exportSettings"] = {"type": "SnowflakeExportCopyCommand"}
            extra["enableStaging"] = True       # Fabric: the workspace's own staging
            if not sv.fabric:
                extra["stagingSettings"] = {"linkedServiceName": {
                    "referenceName": "ls_staging", "type": "LinkedServiceReference"},
                    "path": sv.container() + "/staging"}
            note += ". Staged copy"
    elif kind == "json":
        source = {"type": "RestSource", "requestMethod": "GET"}
        path = sv.value(f"path_{_slug(s.bronze_name)}", f"address of {s.table} after the API's "
                        "base URL", suggest=s.table)
        ds = sv.dataset(name, "RestResource", {"relativeUrl": path, "requestMethod": "GET"},
                        service)
        note = f"API entity {p.sources[s.source].entity}; set the pagination"
    elif is_excel(p, s):
        f = file_of(p, s)
        source = {"type": "ExcelSource", "storeSettings": sv.store("Read", recursive=False)}
        ds = sv.dataset(name, "Excel", {
            "location": sv.place(sv.files_folder(), f["name"]), "sheetName": f.get("sheet") or "Sheet1",
            "firstRowAsHeader": True}, service)
        note = f"Excel file {f['name']}"
    else:
        f = file_of(p, s)
        source = {"type": "DelimitedTextSource",
                  "storeSettings": sv.store("Read", recursive=False),
                  "formatSettings": {"type": "DelimitedTextReadSettings"}}
        ds = sv.dataset(name, "DelimitedText", {
            "location": sv.place(sv.files_folder(), f.get("name") or f"{s.table}.csv"),
            "columnDelimiter": f.get("delimiter") or ",", "quoteChar": '"', "escapeChar": '"',
            "firstRowAsHeader": True}, service)
        note = f"CSV extract of {s.schema_name}.{s.table}"
    stamp = sv.stamp(kind in FILE_KINDS, f"{s.source}.{s.schema_name}.{s.table}")
    if stamp:
        source["additionalColumns"] = stamp
    before: list[dict] = []
    empty = empties_bronze(p, s)
    if kind == "db" and p.extracts.get(s.source) == "changes":
        column, margin, why = newest_column(p, s)
        if sv.d.target == "spark":
            column, why = "", "a Lakehouse Lookup cannot read the newest value"
        if column:
            minutes = p.output.copy_overlap_minutes + margin
            before = [newest_lookup(sv, s, column, minutes)]
            source[QUERY_KEY[engine]] = newer_rows_query(
                engine, s, column, before[0]["name"],
                column_list(engine, s) if s.key in sv.d.removed or p.contracts.on else "*")
            note += (f". Copies rows changed since the newest {column} in bronze, less {minutes} "
                     f"minutes. {NO_DELETES}")
        else:
            empty = True
            note += f". Full copy over an emptied bronze table: {why}."
    elif not full and s.source in p.extracts:
        note += (". This source sends changes only: filter the source query to new and changed "
                 "rows" + (f" ({s.order_by} after the last run)." if s.order_by else "."))
    if p.contracts.on and s.key not in sv.d.removed:
        # Named columns: a promised column that is gone stops the copy instead of arriving empty.
        if kind == "db":
            if not before:
                source[QUERY_KEY[engine]] = (
                    f"SELECT {column_list(engine, s)} FROM "
                    f"{_name(engine, s.schema_name)}.{_name(engine, s.table)}")
        elif not extra:
            extra["translator"] = translator(sv, s, path=kind == "json")
        note += " Reads the columns in the contract: a missing one fails here."
    if s.key in sv.d.removed:
        if kind == "db":
            if not before:
                source[QUERY_KEY[engine]] = (
                    f"SELECT {column_list(engine, s)} FROM "
                    f"{_name(engine, s.schema_name)}.{_name(engine, s.table)}")
            note += " The query lists the columns: removed ones are never read."
        else:
            extra["translator"] = translator(sv, s, path=kind == "json")
            note += " Only the listed columns are written; the source still holds the rest."
    sink = sv.sink(s.bronze_name, empty)
    if before:
        # Rows with no last-changed value are copied again every run. Replacing them keeps
        # bronze from growing, and silver from choosing between old and new copies of them.
        sink["preCopyScript"] = (f"DELETE FROM [bronze].{_name('sqlserver', s.bronze_name)} "
                                 f"WHERE {_name('sqlserver', column)} IS NULL")
    return before + [sv.copy(sv.unique(f"Copy {s.bronze_name}"), source, ds, sink,
                             sv.bronze(s.bronze_name), after(*[a["name"] for a in before]),
                             note=note, extra=extra)]


def count_source(sv: Service, source: str, copies: list[tuple[STable, dict]], warehouse: dict
                 ) -> list[dict]:
    """Ask a database how many rows its tables have, just before they are copied, and keep the
    answer. gold.load_all compares it with bronze. One question for all tables of a source."""
    engine = engine_of(sv.p, source)
    ask = ", ".join(f"(SELECT COUNT(*) FROM {_name(engine, s.schema_name)}."
                    f"{_name(engine, s.table)}) AS {_name(engine, f'n{i}')}"
                    for i, (s, _) in enumerate(copies, 1))
    first = copies[0][1]
    given = {QUERY_KEY[engine]: f"SELECT {ask}" + (" FROM DUAL" if engine == "oracle" else "")}
    old = first["typeProperties"]["source"]
    look: dict = {"name": sv.unique(f"Count rows in {source}"), "type": "Lookup", "dependsOn": [],
                  "policy": dict(POLICY), "typeProperties": {
                      "source": {"type": old["type"], **given}, "firstRowOnly": True}}
    if sv.fabric:
        look["typeProperties"]["source"]["datasetSettings"] = old["datasetSettings"]
    else:
        look["typeProperties"]["dataset"] = dict(first["inputs"][0])
    names = ", ".join(lit(s.bronze_name) for s, _ in copies)
    values = ",\n".join(f"({lit(s.bronze_name)}, @{{activity('{look['name']}').output.firstRow."
                        f"n{i}}}, SYSUTCDATETIME())" for i, (s, _) in enumerate(copies, 1))
    save = {"name": sv.unique(f"Save row counts of {source}"), "type": "Script",
            "dependsOn": after(look["name"]), "policy": dict(POLICY),
            "typeProperties": {"scripts": [{"type": "NonQuery", "text": expr(
                f"DELETE FROM ops.source_rows WHERE bronze_table IN ({names});\n"
                f"INSERT INTO ops.source_rows (bronze_table, source_rows, counted_at) VALUES\n"
                f"{values};")}]}, **warehouse}
    for _, a in copies:         # counted first: a row added meanwhile is one too many, not missing
        a["dependsOn"] = a["dependsOn"] + after(look["name"])
    return [look, save]


# ---------------------------------------------------------------- the pipeline
RUN_ID = {"value": expr("@pipeline().RunId"), "type": "String"}


def on_failure(sv: Service, last: str, warehouse: dict, notebooks: tuple[str, ...] = ()
               ) -> list[dict]:
    """When anything failed: write it to the run log, tell the team, then fail the run (a
    handled error would otherwise turn it green)."""
    out: list[dict] = []
    logged = run_log(sv.d.target)
    if logged:
        out.append({"name": "Record the failure", "type": "SqlServerStoredProcedure",
                    "dependsOn": after(last, on=("Failed", "Skipped")), "policy": dict(POLICY),
                    "typeProperties": {"storedProcedureName": "[ops].[log_failure]",
                                       "storedProcedureParameters": {
                                           "run_id": RUN_ID, "step": {
                                               "value": "pipeline", "type": "String"},
                                           "message": {"value": "A pipeline step failed. See the "
                                                       "activity runs.", "type": "String"}}},
                    **warehouse})
    if sv.p.output.failure_alert:
        # Goes out even when the warehouse itself is down and the log could not be written.
        when = after("Record the failure", on=("Completed",)) if logged else \
            after(last, on=("Failed", "Skipped"))
        if not sv.fabric:       # the address is a secret: read it from Key Vault
            out.append(alert_address(sv, when))
            when = after(out[-1]["name"], on=("Completed",))
        out.append(alert(sv, when, notebooks))
    if out:
        out.append({"name": "Mark run failed", "type": "Fail",
                    "dependsOn": after(out[-1]["name"], on=("Completed",)),
                    "typeProperties": {"message": "A step failed. See the activity runs.",
                                       "errorCode": "LOAD_FAILED"}})
    return out


def tell_warnings(sv: Service, warehouse_row: dict) -> list[dict]:
    """A broken contract that only warns, or rows that did not arrive, let the load go on.
    Someone still has to hear it."""
    # Quotes and backslashes would break the JSON the message is put into.
    sql = ("SELECT COUNT(*) AS [broken], COALESCE(MAX(REPLACE(REPLACE(CONCAT(step, '. ', "
           "message), CHAR(92), '/'), CHAR(34), '')), '') AS [message] FROM ops.run_log WHERE "
           "run_id = '@{pipeline().RunId}' AND status = 'warning'")
    source: dict = {"type": "DataWarehouseSource" if sv.fabric else "AzureSqlSource",
                    "sqlReaderQuery": expr(sql)}
    look: dict = {"name": "Read warnings", "type": "Lookup",
                  "dependsOn": after("Load gold"), "policy": dict(POLICY),
                  "typeProperties": {"source": source, "firstRowOnly": True}}
    if sv.fabric:
        source["datasetSettings"] = warehouse_row
    else:
        look["typeProperties"]["dataset"] = warehouse_row
    first = f"activity('{look['name']}').output.firstRow"
    tell: list[dict] = []
    if not sv.fabric:
        tell = [alert_address(sv, [], "Get address for the warning")]
    tell.append(alert(sv, after(tell[0]["name"]) if tell else [], (),
                 "Tell the team about the warning",
                 "Look at this, the load went on: @{pipeline().Pipeline}",
                 f"@{{{first}.message}} Run @{{pipeline().RunId}}.",
                 *([tell[0]["name"]] if tell else [])))
    return [look, {"name": "Any warning", "type": "IfCondition",
                   "dependsOn": after(look["name"]),
                   "typeProperties": {"expression": expr(f"@greater({first}.broken, 0)"),
                                      "ifTrueActivities": tell}}]


def notebook_error(notebooks: tuple[str, ...]) -> str:
    """What the first failed notebook said, without the characters that would break the JSON
    body. Empty when a notebook did not run."""
    out = ", ".join(f"activity('{n}')?.output?.result?.error?.evalue" for n in notebooks)
    out = f"coalesce({out}, '')"
    for code, new in (("%5C", "/"), ("%22", " "), ("%0A", " "), ("%0D", " "), ("%09", " ")):
        out = f"replace({out}, decodeUriComponent('{code}'), '{new}')"
    return "@{" + out + "}"


def alert_address(sv: Service, when: list[dict], label: str = "Get alert address") -> dict:
    """The factory's managed identity reads the webhook address (Microsoft Learn, "Use Azure
    Key Vault secrets in pipeline activities")."""
    name = sv.value("alert_secret", "Key Vault secret that holds the alert's web address",
                    kind="secret_name", default="alert-url")
    return {"name": label, "type": "WebActivity", "dependsOn": when,
            "policy": {**POLICY, "timeout": "0.00:10:00", "secureOutput": True},
            "typeProperties": {"method": "GET",
                               "url": sv.vault() + f"secrets/{name}?api-version=7.5",
                               "authentication": {"type": "MSI",
                                                  "resource": "https://vault.azure.net"}}}


def alert(sv: Service, when: list[dict], notebooks: tuple[str, ...] = (),
          name: str = "Tell the team",
          subject: str = "Warehouse load failed: @{pipeline().Pipeline}", text: str = "",
          address: str = "Get alert address") -> dict:
    """Post to a webhook. The card is for Teams; to, subject and text are for an email step."""
    text = text or ("Pipeline @{pipeline().Pipeline}, run @{pipeline().RunId}, started "
            "@{pipeline().TriggerTime} (UTC). Open the run in the monitor to see which step "
            "failed" + (", or look in ops.run_log." if run_log(sv.d.target) or notebooks
                        else "."))
    if notebooks:
        text += " " + notebook_error(notebooks)
    to = sv.value("alert_to", "who the pipeline's alert goes to", section="alerts",
                  key="email_to", default=sv.p.output.alert_to)
    if sv.fabric:       # inside a JSON text, so the variable is interpolated
        to = "@{pipeline().libraryVariables.alert_to}"
    card = {"type": "message", "to": to, "subject": subject, "text": text,
            "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive", "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4", "body": [
                {"type": "TextBlock", "size": "Medium", "weight": "Bolder",
                 "wrap": True, "text": subject},
                {"type": "TextBlock", "wrap": True, "text": text}]}}]}
    props: dict = {"method": "POST", "headers": {"Content-Type": "application/json"},
                   "body": expr(json.dumps(card))}
    out: dict = {"name": name, "dependsOn": when,
                 "policy": {**POLICY, "timeout": "0.00:10:00", "secureInput": True}}
    if sv.fabric:
        out |= {"type": "WebActivity", "typeProperties": {**props, "relativeUrl": ""},
                "externalReferences": {"connection": sv.value(
                    "alert_connection_id", "ID of the web connection that holds the alert's "
                    "address", kind="guid", connection=True)}}
    else:
        out |= {"type": "WebActivity", "typeProperties": {
            **props, "url": expr(f"@activity('{address}').output.value")}}
    return out


def activities(sv: Service, checks_sql: str | None, checks_notebook: bool,
               clean_up: bool = False) -> list[dict]:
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
    landing = [(s, land_table(sv, s)) for s in loose]
    ls_wh = {"linkedServiceName": {"referenceName": "ls_warehouse",
                                   "type": "LinkedServiceReference"}} if not sv.fabric else \
        sv.connection("ls_warehouse")
    if run_log(d.target):
        from .rowcounts import countable            # rowcounts imports this module
        for src in sorted({s.source for s, _ in landing if source_kind(p, s) == "db"}):
            copies = [(s, got[-1]) for s, got in landing if s.source == src and countable(p, s)]
            if copies:
                acts += count_source(sv, src, copies, ls_wh)
    acts += [a for _, got in landing for a in got]
    landed = after(*[a["name"] for a in acts if a["type"] != "Lookup"])
    if d.target == "spark":
        given = {"run_id": "@pipeline().RunId",
                 "reload_from": "@pipeline().parameters.reload_from",
                 "reload_to": "@pipeline().parameters.reload_to"}
        acts.append({"name": "Load gold", "type": "TridentNotebook", "dependsOn": landed,
                     "policy": {**POLICY, "retry": 0},
                     "typeProperties": {**sv.notebook("nb_load_gold"), "parameters": {
                         **{k: {"value": expr(v), "type": "string"} for k, v in given.items()},
                         "in_pipeline": {"value": True, "type": "bool"}}}})
    else:
        acts.append({"name": "Load gold", "type": "SqlServerStoredProcedure",
                     "dependsOn": landed, "policy": {**POLICY, "retry": 0},
                     "typeProperties": {"storedProcedureName": "[gold].[load_all]", **(
                         {"storedProcedureParameters": {
                             "run_id": RUN_ID,
                             "reload_from": {"value": expr("@pipeline().parameters.reload_from"),
                                             "type": "String"},
                             "reload_to": {"value": expr("@pipeline().parameters.reload_to"),
                                           "type": "String"}}}
                         if run_log(d.target) else {})}, **ls_wh})
    if checks_notebook:
        acts.append({"name": "Data quality", "type": "TridentNotebook",
                     "dependsOn": after("Load gold"), "policy": dict(POLICY),
                     "typeProperties": sv.notebook("nb_run_checks")})
    elif checks_sql:
        acts.append({"name": "Data quality", "type": "Script", "dependsOn": after("Load gold"),
                     "policy": dict(POLICY),
                     "typeProperties": {"scripts": [{"type": "Query", "text": checks_sql}]},
                     **ls_wh})
    if clean_up:        # last: only after a good load and good data
        a = {"name": "Clean up bronze", "dependsOn": after(acts[-1]["name"])}
        if d.target == "spark":
            a |= {"type": "TridentNotebook", "policy": dict(POLICY),
                  "typeProperties": sv.notebook("nb_bronze_clean_up")}
        else:
            a |= {"type": "SqlServerStoredProcedure", "policy": {**POLICY, "retry": 0},
                  "typeProperties": {"storedProcedureName": "[bronze].[clean_up]"}, **ls_wh}
        acts.append(a)
    last = acts[-1]["name"]
    notebooks = tuple(a["name"] for a in acts if d.target == "spark"
                      and a["name"] in ("Load gold", "Data quality"))
    if p.output.failure_alert and run_log(d.target):
        acts += tell_warnings(sv, sv.bronze(d.silver[0].bronze_name))
    return acts + on_failure(sv, last, ls_wh, notebooks)


def _linked(name: str, typ: str, props: dict, note: str = "", version: str = "",
            runtime: str = "") -> str:
    return json.dumps({"name": name, "properties": {
        "type": typ, **({"version": version} if version else {}), "typeProperties": props,
        **({"connectVia": runtime} if runtime else {}),
        **({"annotations": [note]} if note else {})}}, indent=2)


def _runtime(sv: Service, name: str) -> str:
    """connectVia, only when the settings name a self-hosted integration runtime."""
    sv.value(name, "self-hosted integration runtime, if this server needs one", default="")
    return "{{?" + name + "}}"


def _source_link(sv: Service, src: str, engine: str, conn: dict) -> tuple[dict, str]:
    """(typeProperties, connector version) of a database source. No secret is ever written:
    passwords and keys are Key Vault references."""
    pre = f"src_{_slug(src)}"

    def value(what: str, hint: str, **more) -> str:
        return sv.value(f"{pre}_{what}", f"{src}: {hint}", **more)

    def secret(what: str, hint: str) -> dict:
        return sv.secret(f"{pre}_{what}_secret", f"{src}: Key Vault secret that holds the "
                         f"{hint}", f"{src}-{what}".replace("_", "-"))
    server, database = conn.get("server") or "", conn.get("database") or ""
    user = conn.get("username") or ""
    if engine == "oracle":
        known = f"{server}:{conn.get('port') or 1521}/{database}" if server and database \
            else server
        return {"server": value("server", "server, as host:port/service", suggest=known),
                "authenticationType": "Basic",
                "username": value("user", "user name", suggest=user),
                "password": secret("password", "password")}, "2.0"
    if engine == "snowflake":
        out = {"accountIdentifier": value("account", "Snowflake account identifier",
                                          suggest=server),
               "database": value("database", "database", suggest=database),
               "warehouse": value("warehouse", "compute warehouse",
                                  suggest=conn.get("warehouse") or ""),
               "user": value("user", "user name", suggest=user),
               **({"role": value("role", "role", suggest=conn["role"])}
                  if conn.get("role") else {})}
        if conn.get("auth") == "sql":
            return out | {"authenticationType": "Basic",
                          "password": secret("password", "password")}, ""
        # A pipeline has no browser: key pair is what Snowflake wants for a service anyway.
        return out | {"authenticationType": "KeyPair",
                      "privateKey": secret("private-key", "private key"),
                      "privateKeyPassphrase": secret("passphrase", "key's passphrase")}, ""
    if engine == "duckdb":
        path = value("path", "DuckDB database file", suggest=conn.get("path") or "")
        return {"connectionString": "Driver={DuckDB Driver};Database=" + path,
                "authenticationType": "Anonymous"}, ""
    out = {"server": value("server", "server name", suggest=server),
           "database": value("database", "database name", suggest=database)}
    if engine in ("mysql", "mariadb"):
        return out | {"port": value("port", "port", kind="int",
                                    default=int(conn.get("port") or 3306)),
                      "username": value("user", "user name", suggest=user),
                      "password": secret("password", "password"), "driverVersion": "v2"}, ""
    if engine == "postgres":
        return out | {"port": value("port", "port", kind="int",
                                    default=int(conn.get("port") or 5432)),
                      "username": value("user", "user name", suggest=user),
                      "password": secret("password", "password"),
                      "authenticationType": "Basic"}, ""
    if conn.get("port") and server:
        out["server"] = value("server", "server name", suggest=f"{server},{conn['port']}")
    return out | {"encrypt": "mandatory",
                  "trustServerCertificate": value(
                      "trust_certificate", "true only for a server with its own certificate",
                      kind="bool", default=bool(conn.get("trust_server_certificate"))),
                  "authenticationType": "Windows" if conn.get("auth") == "windows" else "SQL",
                  "userName": value("user", "user name", suggest=user),
                  "password": secret("password", "password")}, ""


def service_files(d: Design, p: Project, checks_sql: str | None,
                  checks_notebook: bool, clean_up: bool = False) -> dict[str, str]:
    """Everything the chosen service needs: the pipeline, datasets and connections."""
    sv = Service(d, p)
    acts = activities(sv, checks_sql, checks_notebook, clean_up)
    about = ("Generated by DW Wizard: copy sources to bronze, load silver and gold, run data "
             "quality checks.")
    body: dict = {"description": about, "activities": acts, "annotations": ["dw-wizard"]}
    files = sv.files
    # Leave both empty for a normal run. A date copies and compares again from that day on.
    days = {"reload_from": {"type": "string", "defaultValue": ""}}
    if run_log(d.target) or d.target == "spark":
        days["reload_to"] = {"type": "string", "defaultValue": ""}
    if "parameters.reload_from" in json.dumps(acts):
        body["parameters"] = days
    if sv.fabric:
        root = f"pipeline/fabric/{PIPELINE}.DataPipeline"
        used = sorted(set(re.findall(r"libraryVariables\.(\w+)", json.dumps(body))))
        if used:
            body["libraryVariables"] = {n: {"type": "String", "variableName": n,
                                            "libraryName": LIBRARY} for n in used}
        files[f"{root}/pipeline-content.json"] = json.dumps({"properties": body}, indent=2)
        # Fabric matches items to files by logicalId, so the same project keeps the same id.
        seed = uuid.uuid5(uuid.NAMESPACE_URL, f"dw-wizard/{p.output.project_name}/{PIPELINE}")
        files[f"{root}/.platform"] = json.dumps({
            "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/"
                       "platformProperties/2.0.0/schema.json",
            "metadata": {"type": "DataPipeline", "displayName": PIPELINE, "description": about},
            "config": {"version": "2.0", "logicalId": str(seed)}}, indent=2)
        files[VALUES_FILE] = _values_file(sv, p)
        return files
    files[f"pipeline/adf/pipeline/{PIPELINE}.json"] = json.dumps(
        {"name": PIPELINE, "properties": body}, indent=2)
    sv.value("factory_name", "name of this environment's data factory")
    sv.value("resource_group", "resource group of that data factory")
    files["pipeline/adf/linkedService/ls_warehouse.json"] = _linked(
        "ls_warehouse", "AzureSqlDatabase", {
            "server": sv.value("server", "warehouse server", section="warehouse"),
            "database": sv.value("database", "warehouse database", section="warehouse"),
            "encrypt": "mandatory", "trustServerCertificate": False,
            "authenticationType": "SystemAssignedManagedIdentity"},
        "The factory's managed identity signs in: make it a member of dw_loader",
        runtime=_runtime(sv, "integration_runtime"))

    def blob() -> dict:     # the factory's managed identity signs in
        return {"url": sv.value("storage_url", "storage account of the source files, "
                                "https://<account>.dfs.core.windows.net", kind="url")}
    used = json.dumps(sorted(files.values()))
    if "ls_files" in used:
        files["pipeline/adf/linkedService/ls_files.json"] = _linked(
            "ls_files", "AzureBlobFS", blob(), "The storage account that holds the Input folders")
    for src in sorted({s.source for s in d.silver}):
        if f"ls_src_{src}" not in used:
            continue
        info = p.sources.get(src)
        kind = info.kind if info else "csv"
        if kind == "rest":
            files[f"pipeline/adf/linkedService/ls_src_{src}.json"] = _linked(
                f"ls_src_{src}", "RestService",
                rest_pipeline.linked(info.rest, sv, src, _slug(src)))
            continue
        version, runtime = "", ""
        if kind == "db":
            engine = engine_of(p, src)
            typ = DB_TYPES[engine][0]
            props, version = _source_link(sv, src, engine, info.connection or {})
            runtime = _runtime(sv, f"src_{_slug(src)}_integration_runtime")
        elif kind == "json":
            typ, props = "RestService", {
                "url": sv.value(f"src_{_slug(src)}_url", f"{src}: API base URL", kind="url"),
                "authenticationType": "Anonymous"}
        else:
            typ, props = "AzureBlobFS", blob()
        files[f"pipeline/adf/linkedService/ls_src_{src}.json"] = _linked(
            f"ls_src_{src}", typ, props, version=version, runtime=runtime)
    if "ls_staging" in json.dumps(sorted(files.values())):
        files["pipeline/adf/linkedService/ls_staging.json"] = _linked(
            "ls_staging", "AzureBlobStorage",
            {"sasUri": sv.secret("staging_secret", "Key Vault secret that holds the staging "
                                 "storage's SAS address", "staging-sas")},
            "Blob storage Snowflake unloads into. It must use a SAS address.")
    if "key_vault" in sv.values:
        files["pipeline/adf/linkedService/ls_keyvault.json"] = _linked(
            "ls_keyvault", "AzureKeyVault", {"baseUrl": sv.vault()},
            "Secrets by name. The factory's managed identity needs Key Vault Secrets User")
    files[VALUES_FILE] = _values_file(sv, p)
    return files


def _values_file(sv: Service, p: Project) -> str:
    """What warehouse.py has to fill in per environment."""
    values = list(sv.values.values())
    if sv.fabric:       # only what the pipeline really reads
        text = "".join(v for k, v in sv.files.items() if k.startswith("pipeline/"))
        values = [v for v in values if re.search(rf"libraryVariables\.{v['name']}\b", text)]
    seed = uuid.uuid5(uuid.NAMESPACE_URL, f"dw-wizard/{p.output.project_name}/{LIBRARY}")
    return json.dumps({"service": "fabric" if sv.fabric else "adf", "pipeline": PIPELINE,
                       **({"library": LIBRARY, "libraryId": str(seed)} if sv.fabric else {}),
                       "values": values}, indent=1, ensure_ascii=False)
