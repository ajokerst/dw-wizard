#!/usr/bin/env python3
"""One tool for the warehouse in this folder: deploy it, load it, and see how it is doing.

    python warehouse.py setup   --env dev      answer a few questions, writes settings/dev.toml
    python warehouse.py check   --env dev      test the connection, show what deploy would change
    python warehouse.py deploy  --env dev      create or upgrade the warehouse
    python warehouse.py load    --env dev      run the load, then the data checks
    python warehouse.py load    --env dev --restart                    carry on after a failure
    python warehouse.py reload  --env dev --from 2026-03-01 --to 2026-03-15
    python warehouse.py status  --env dev      the last runs, row counts and errors
    python warehouse.py show    --env dev      the tables and how many rows they hold
    python warehouse.py show    --env dev gold.fact_order        its first rows
    python warehouse.py counts  --env dev      did every row arrive? source to gold, per table
    python warehouse.py contract --env dev     are the data contracts kept right now?
    python warehouse.py alert   --env dev      send a test alert
    python warehouse.py run     --env dev checks/find_missing_rows.py   any script, with alerts
    python warehouse.py schedule --env dev --at 06:00     run the load every day
    python warehouse.py pipeline --env dev      write the pipeline files with this env's values

The same command works for every environment. What differs lives in settings/<env>.toml, which
holds names only. Passwords stay in environment variables or Azure Key Vault.

If deploy, load, reload or run fails, the alert in the settings file goes out.

Needs Python 3.11 or later and: pip install pyodbc   (duckdb for a DuckDB warehouse)
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
import pathlib
import re
import shutil
import smtplib
import ssl
import subprocess
import sys
import tomllib
import traceback
import urllib.request
import uuid
from email.message import EmailMessage

ROOT = pathlib.Path(__file__).resolve().parent
PLAN = json.loads((ROOT / "deploy" / "plan.json").read_text(encoding="utf-8"))
SQL_SERVER = PLAN["target"] in ("tsql", "fabric")
LAKEHOUSE = PLAN["target"] == "spark"       # only setup and pipeline: Fabric runs the load
PIPELINE_VALUES = ROOT / "deploy" / "pipeline.json"
INTS = ["smallint", "int", "bigint"]
SAME_TYPE = {"nvarchar": "varchar", "nchar": "varchar", "char": "varchar", "text": "varchar",
             "integer": "int", "bit": "boolean", "numeric": "decimal", "real": "float",
             "double": "float", "datetime2": "datetime", "timestamp": "datetime",
             "varbinary": "binary", "blob": "binary"}
KNOWN = ["smallint", "int", "bigint", "decimal", "float", "boolean", "date", "datetime", "time",
         "binary"]


class Problem(Exception):
    """Something the person can fix. Shown without a stack trace."""


def say(text: str = "") -> None:
    print(text, flush=True)


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- settings
def settings_path(env: str) -> pathlib.Path:
    return ROOT / "settings" / f"{env}.toml"


def read_settings(env: str) -> dict:
    path = settings_path(env)
    if not path.exists():
        have = sorted(p.stem for p in path.parent.glob("*.toml") if p.stem != "example")
        raise Problem(f"There is no settings/{env}.toml yet. Create it with:\n"
                      f"    python warehouse.py setup --env {env}"
                      + (f"\nEnvironments you have: {', '.join(have)}" if have else ""))
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as error:
        raise Problem(f"settings/{env}.toml cannot be read: {error}") from None
    left = re.findall(r'^\s*(\w+)\s*=\s*"REPLACE', path.read_text(encoding="utf-8-sig"), re.M)
    if left:
        raise Problem(f"settings/{env}.toml still has values to fill in: {', '.join(left)}")
    return cfg


# ---------------------------------------------------------------- pipeline files per environment
TOKEN = re.compile(r"\{\{(\??)([A-Za-z0-9_]+)\}\}")
LIBRARY_REF = re.compile(r"@pipeline\(\)\.libraryVariables\.(\w+)")
LOOKS_SECRET = re.compile(r"(password|pwd|accountkey|sharedaccesskey|client_?secret|secret|sig|"
                          r"token)\s*=|://[^/\s]*:[^/\s]*@|-----BEGIN", re.I)
GUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
FABRIC_SCHEMA = "https://developer.microsoft.com/json-schemas/fabric/"


def pipeline_plan() -> dict | None:
    return json.loads(PIPELINE_VALUES.read_text(encoding="utf-8")) \
        if PIPELINE_VALUES.exists() else None


def environments() -> list[str]:
    return sorted(p.stem for p in (ROOT / "settings").glob("*.toml") if p.stem != "example")


def check_value(v: dict, value):
    """(the value as it goes into the files, what is wrong with it)."""
    kind = v["kind"]
    if kind == "bool":
        return value, "" if isinstance(value, bool) else "write true or false, without quotes"
    if kind == "int":
        ok = str(value).isdigit()
        return int(value) if ok else value, "" if ok else "write a number"
    if isinstance(value, list):
        value = "; ".join(str(x) for x in value if x)
    value = str(value).strip()
    if LOOKS_SECRET.search(value):
        return value, "this looks like a secret. Put it in Key Vault and write names only here"
    if kind == "secret_name" and not re.fullmatch(r"[0-9A-Za-z-]{1,127}", value):
        return value, "write the NAME of the Key Vault secret (letters, digits, -), not the secret"
    if kind == "guid" and not GUID.fullmatch(value):
        return value, "write the ID, like 00000000-0000-0000-0000-000000000000"
    if kind == "url" and value and not re.fullmatch(r"https?://[^\s?#]+", value):
        return value, "write an address that starts with https://, with nothing after a ?"
    if v["name"] == "alert_to" and re.search(r'["\\]', value):
        return value, "write addresses only, without quotes"
    if v["name"] == "key_vault":
        value = value.rstrip("/") + "/"
    return value, ""


def pipeline_values(plan: dict, env: str) -> tuple[dict, list[tuple[dict, str]]]:
    """(name -> value from settings/<env>.toml, [(value, what is wrong)])."""
    path = settings_path(env)
    if not path.exists():
        raise Problem(f"There is no settings/{env}.toml yet. Create it with:\n"
                      f"    python warehouse.py setup --env {env}")
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as error:
        raise Problem(f"settings/{env}.toml cannot be read: {error}") from None
    values, wrong = {}, []
    for v in plan["values"]:
        value = (cfg.get(v["section"]) or {}).get(v["key"])
        if value in (None, "", []) or str(value).startswith("REPLACE"):
            if "default" not in v:
                wrong.append((v, "missing"))
                continue
            value = v["default"]
        values[v["name"]], why = check_value(v, value)
        if why:
            wrong.append((v, why))
    return values, wrong


def wrong_values(env: str, wrong: list[tuple[dict, str]]) -> str:
    out = [f"settings/{env}.toml: {len(wrong)} value(s) to fill in. Nothing was written."]
    for section in ("warehouse", "pipeline", "alerts"):
        here = [(v, why) for v, why in wrong if v["section"] == section]
        if here:
            out.append(f"\n[{section}]")
            out += [f'{v["key"]} = ""    # {v["hint"]}' + ("" if why == "missing" else
                                                          f". PROBLEM: {why}") for v, why in here]
    return "\n".join(out) + (f"\n\nAdd these lines to settings/{env}.toml, then run:\n"
                             f"    python warehouse.py pipeline --env {env}")


def filled(node, values: dict, arm: bool):
    """A pipeline template with its {{name}} tokens filled in. arm: as template parameters,
    so the template is the same for every environment."""
    if isinstance(node, list):
        return [filled(x, values, arm) for x in node]
    if isinstance(node, dict):
        out = {}
        for key, x in node.items():
            token = TOKEN.fullmatch(x) if key == "connectVia" else None
            if not token:
                out[key] = filled(x, values, arm)
            elif arm:
                name = token[2]
                out[key] = (f"[if(empty(parameters('{name}')), json('null'), createObject("
                            f"'referenceName', parameters('{name}'), 'type', "
                            "'IntegrationRuntimeReference'))]")
            elif values[token[2]]:
                out[key] = {"referenceName": values[token[2]],
                            "type": "IntegrationRuntimeReference"}
        return out
    if not isinstance(node, str):
        return node
    whole = TOKEN.fullmatch(node)
    if not arm:
        if whole:
            return values[whole[2]]
        return TOKEN.sub(lambda m: str(values[m[2]]), node)
    if whole:
        return f"[parameters('{whole[2]}')]"
    if TOKEN.search(node):
        parts = TOKEN.split(node)           # text, "?", name, text, ...
        args = []
        for i in range(0, len(parts), 3):
            if parts[i]:
                args.append("'" + parts[i].replace("'", "''") + "'")
            if i + 2 < len(parts):
                args.append(f"parameters('{parts[i + 2]}')")
        return f"[concat({', '.join(args)})]"
    # A template reads "[...]" as an expression: [gold].[load_all] has to be escaped.
    return "[" + node if node.startswith("[") and node.endswith("]") else node


def references(node) -> set[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    if isinstance(node, dict):
        kind = {"LinkedServiceReference": "linkedServices", "DatasetReference": "datasets",
                "PipelineReference": "pipelines"}.get(str(node.get("type")))
        if kind and isinstance(node.get("referenceName"), str):
            out.add((kind, node["referenceName"]))
        node = list(node.values())
    if isinstance(node, list):
        for x in node:
            out |= references(x)
    return out


def write_json(path: pathlib.Path, body) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def build_adf(plan: dict, env: str, values: dict) -> None:
    """build/<env>/adf: an ARM template (same for every environment) with its parameters file,
    and factory/ with the values written in, for a factory that is connected to Git."""
    source, out = ROOT / "pipeline" / "adf", ROOT / "build" / env / "adf"
    if out.exists():
        shutil.rmtree(out)
    kinds = {"linkedService": "linkedServices", "dataset": "datasets", "pipeline": "pipelines",
             "trigger": "triggers"}
    resources, used = [], set()
    for folder, kind in kinds.items():
        for path in sorted((source / folder).glob("*.json")):
            item = json.loads(path.read_text(encoding="utf-8"))
            write_json(out / "factory" / folder / path.name, filled(item, values, False))
            used |= {m[1] for m in TOKEN.findall(json.dumps(item))}
            resources.append({
                "type": f"Microsoft.DataFactory/factories/{kind}", "apiVersion": "2018-06-01",
                "name": f"[concat(parameters('factoryName'), '/{item['name']}')]",
                "properties": filled(item["properties"], values, True),
                "dependsOn": [f"[resourceId('Microsoft.DataFactory/factories/{k}', "
                              f"parameters('factoryName'), '{n}')]"
                              for k, n in sorted(references(item["properties"]))]})
    schema = "https://schema.management.azure.com/schemas/2019-04-01/"
    arm_type = {"int": "int", "bool": "bool"}
    names = ["factory_name"] + sorted(used)
    arm = {n: "factoryName" if n == "factory_name" else n for n in names}
    kind_of = {v["name"]: v["kind"] for v in plan["values"]}
    write_json(out / "template.json", {
        "$schema": schema + "deploymentTemplate.json#", "contentVersion": "1.0.0.0",
        "parameters": {arm[n]: {"type": arm_type.get(kind_of[n], "string")} for n in names},
        "resources": resources})
    write_json(out / "parameters.json", {
        "$schema": schema + "deploymentParameters.json#", "contentVersion": "1.0.0.0",
        "parameters": {arm[n]: {"value": values[n]} for n in names}})


def literal(node, values: dict):
    """A Fabric pipeline with the values written in instead of library variables."""
    if isinstance(node, list):
        return [literal(x, values) for x in node]
    if isinstance(node, dict):
        if node.get("type") == "Expression" and LIBRARY_REF.fullmatch(str(node.get("value"))):
            return values[LIBRARY_REF.fullmatch(node["value"])[1]]
        return {k: literal(x, values) for k, x in node.items() if k != "libraryVariables"}
    if not isinstance(node, str):
        return node
    whole = LIBRARY_REF.fullmatch(node)
    if whole:
        return values[whole[1]]
    return re.sub(r"@\{pipeline\(\)\.libraryVariables\.(\w+)\}", lambda m: str(values[m[1]]), node)


def library(plan: dict, out: pathlib.Path, sets: dict[str, dict], home: str) -> None:
    """The Fabric variable library: defaults from one environment, a value set for each."""
    folder = out / f"{plan['library']}.VariableLibrary"
    item = FABRIC_SCHEMA + "item/variableLibrary/definition/"

    def text(value) -> str:
        return ("true" if value else "false") if isinstance(value, bool) else str(value)
    write_json(folder / "variables.json", {
        "$schema": item + "variables/1.0.0/schema.json",
        "variables": [{"name": v["name"], "note": v["hint"][:2000], "type": "String",
                       "value": text(sets[home][v["name"]])} for v in plan["values"]]})
    for env, values in sets.items():
        write_json(folder / "valueSets" / f"{env}.json", {
            "$schema": item + "valueSet/1.0.0/schema.json", "name": env,
            "variableOverrides": [{"name": v["name"], "value": text(values[v["name"]])}
                                  for v in plan["values"]]})
    write_json(folder / "settings.json", {"$schema": item + "settings/1.0.0/schema.json",
                                          "valueSetsOrder": list(sets)})
    write_json(folder / ".platform", {
        "$schema": FABRIC_SCHEMA + "gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "VariableLibrary", "displayName": plan["library"]},
        "config": {"version": "2.0", "logicalId": plan["libraryId"]}})


def pipeline(env: str, with_library: bool = False) -> None:
    plan = pipeline_plan()
    if not plan:
        raise Problem("This folder has no pipeline. Choose Pipeline as the output in DW Wizard.")
    values, wrong = pipeline_values(plan, env)
    if wrong:
        raise Problem(wrong_values(env, wrong))
    if plan["service"] == "adf":
        build_adf(plan, env, values)
        where = f"build/{env}/adf"
        say(f"Wrote {where}/ with the values of {env}. Next:\n"
            f"    az deployment group create --resource-group {values['resource_group']} "
            f"--template-file {where}/template.json --parameters @{where}/parameters.json\n"
            f"Factory connected to Git (usually only dev)? Copy the folders in {where}/factory/ "
            "into its repository instead.")
        return
    source = ROOT / "pipeline" / "fabric"
    if not with_library:
        out = ROOT / "build" / env / "fabric"
        if out.exists():
            shutil.rmtree(out)
        for path in sorted(x for x in source.rglob("*") if x.is_file()):
            write_json(out / path.relative_to(source),
                       literal(json.loads(path.read_text(encoding="utf-8")), values))
        say(f"Wrote build/{env}/fabric/ with the values of {env}. Next:\n"
            f"    copy its folders into the Git repository of your {env} workspace, commit, and "
            "choose Update in the workspace.")
        return
    home = "dev" if "dev" in environments() else environments()[0]
    sets, left = {}, []
    for name in environments():
        got, bad = pipeline_values(plan, name)
        if not bad:
            sets[name] = got
        elif name == home:
            raise Problem(f"{home} gives the library its default values, so fill it in first.\n"
                          + wrong_values(home, bad))
        else:
            left.append(f"{name} ({', '.join(v['key'] for v, _ in bad)})")
    out = ROOT / "build" / "fabric"
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(source, out)
    library(plan, out, sets, home)
    say(f"Wrote build/fabric/, the same files for every environment. In them: {', '.join(sets)}.")
    if left:
        say(f"Not in them yet: {'; '.join(left)}")
    if env == home:
        say("Next:\n    copy the folders in build/fabric/ into the Git repository of your "
            f"{home} workspace, commit, and choose Update in the workspace.")
    else:
        say(f"Next:\n    bring the items to the {env} workspace (deployment pipeline or Git), "
            f"open {plan['library']} there and make '{env}' the active value set.\n"
            f"Until you do, that workspace uses the {home} values.")


def secret(where: str | None, what: str) -> str:
    """The value a setting points at. Settings name the place, never the secret."""
    if not where:
        return ""
    kind, _, name = where.partition(":")
    if kind == "env" and name:
        value = os.environ.get(name)
        if not value:
            raise Problem(f"Set the environment variable {name} first ({what}).")
        return value
    if kind == "keyvault" and name:
        match = re.fullmatch(r"(https://[^/]+)/secrets/([^/]+)/?", name)
        if not match:
            raise Problem(f"{what}: write keyvault:https://<vault>.vault.azure.net/secrets/<name>")
        try:
            from azure.identity import DefaultAzureCredential
            from azure.keyvault.secrets import SecretClient
        except ImportError:
            raise Problem("Reading Key Vault needs: pip install azure-identity "
                          "azure-keyvault-secrets") from None
        return SecretClient(match[1], DefaultAzureCredential()).get_secret(match[2]).value or ""
    if where == "ask":
        return getpass.getpass(f"{what}: ")
    raise Problem(f"{what}: write env:NAME, keyvault:<secret address> or ask. Never put the "
                  "secret itself in a settings file.")


# ---------------------------------------------------------------- the warehouse
def odbc_text(w: dict) -> str:
    def brace(value: str) -> str:
        return "{" + str(value).replace("}", "}}") + "}"
    login = w.get("login", "windows")
    parts = [f"Driver={brace(w.get('driver', 'ODBC Driver 18 for SQL Server'))}",
             f"Server={w['server']}", f"Database={brace(w['database'])}", "Encrypt=yes"]
    if w.get("trust_server_certificate"):
        parts.append("TrustServerCertificate=yes")
    if login == "windows":
        parts.append("Trusted_Connection=yes")
    elif login == "entra":
        parts.append("Authentication=ActiveDirectoryInteractive")
    elif login == "managed_identity":
        parts.append("Authentication=ActiveDirectoryMsi")
    elif login in ("service_principal", "sql"):
        parts += [f"UID={brace(w.get('user', ''))}",
                  f"PWD={brace(secret(w.get('password_from'), 'warehouse password'))}"]
        if login == "service_principal":
            parts.append("Authentication=ActiveDirectoryServicePrincipal")
    else:
        raise Problem("login must be windows, entra, sql, service_principal or managed_identity")
    return ";".join(parts) + ";"


class Warehouse:
    def __init__(self, cfg: dict):
        w = cfg.get("warehouse") or {}
        if SQL_SERVER:
            try:
                import pyodbc
            except ImportError:
                raise Problem("This needs: pip install pyodbc") from None
            for key in ("server", "database"):
                if not w.get(key):
                    raise Problem(f"[warehouse] {key} is missing in the settings file")
            self.con = pyodbc.connect(odbc_text(w), autocommit=True, timeout=60)
            self.name = f"{w['database']} on {w['server']}"
        else:
            try:
                import duckdb
            except ImportError:
                raise Problem("This needs: pip install duckdb") from None
            path = pathlib.Path(w.get("path") or "warehouse.duckdb")
            path = path if path.is_absolute() else ROOT / path
            self.con = duckdb.connect(str(path))
            self.con.execute("SET TimeZone = 'UTC'")     # history and the run log agree
            self.name = str(path)

    def rows(self, sql: str, *values) -> list[tuple]:
        """Run one batch. Reads every result set, so an error after the first is not missed."""
        if not SQL_SERVER:
            cur = self.con.execute(sql, list(values))
            return cur.fetchall() if cur and cur.description else []      # None: only comments
        cur = self.con.cursor()
        cur.execute(sql, *values)
        out = [tuple(r) for r in cur.fetchall()] if cur.description else []
        while cur.nextset():
            if cur.description:
                out += [tuple(r) for r in cur.fetchall()]
        return out

    def script(self, path: str) -> None:
        text = (ROOT / path).read_text(encoding="utf-8")
        for batch in batches(text):
            try:
                self.rows(batch)
            except Exception as error:
                raise RuntimeError(f"{path}: {error}\n\nThe statement that failed:\n"
                                   f"{batch.strip()[:1500]}") from error


def batches(text: str) -> list[str]:
    if not SQL_SERVER:
        return [text]
    parts = re.split(r"^[ \t]*GO[ \t]*(?:--.*)?$", text, flags=re.M | re.I)
    return [p for p in parts if re.sub(r"--.*", "", p).strip()]     # not only comments


# ---------------------------------------------------------------- alerts
def alert(cfg: dict, env: str, subject: str, text: str) -> list[str]:
    """Email and/or webhook. Returns what was sent. A failed alert never hides the first error."""
    a, sent = cfg.get("alerts") or {}, []
    to = [x for x in a.get("email_to", []) if x]
    if to and a.get("smtp_server"):
        try:
            msg = EmailMessage()
            msg["Subject"], msg["To"] = subject, ", ".join(to)
            msg["From"] = a.get("email_from") or a.get("smtp_user") or to[0]
            msg.set_content(text)
            how, port = a.get("smtp_security", "starttls"), int(a.get("smtp_port", 587))
            password = secret(a.get("smtp_password_from"), "email password")
            if how == "ssl":
                server = smtplib.SMTP_SSL(a["smtp_server"], port, timeout=30,
                                          context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(a["smtp_server"], port, timeout=30)
            with server:
                if how == "starttls":
                    server.starttls(context=ssl.create_default_context())
                if password:
                    server.login(a.get("smtp_user") or a["email_from"], password)
                server.send_message(msg)
            sent.append(f"email to {', '.join(to)}")
        except Exception as error:
            say(f"The alert email could not be sent: {error}")
    if a.get("webhook_from"):
        try:
            card = {"type": "message", "to": "; ".join(to), "subject": subject, "text": text,
                    "attachments": [{
                        "contentType": "application/vnd.microsoft.card.adaptive", "content": {
                            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                            "type": "AdaptiveCard", "version": "1.4", "body": [
                                {"type": "TextBlock", "size": "Medium", "weight": "Bolder",
                                 "wrap": True, "text": subject},
                                {"type": "TextBlock", "wrap": True, "text": text}]}}]}
            call = urllib.request.Request(
                secret(a["webhook_from"], "alert webhook address"),
                data=json.dumps(card).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(call, timeout=30):
                pass
            sent.append("webhook")
        except Exception as error:
            say(f"The alert webhook did not answer: {type(error).__name__}")
    return sent


# ---------------------------------------------------------------- deploy
def checksum(path: str) -> str:
    """Same content, same checksum: the generated date and line endings do not count."""
    text = (ROOT / path).read_text(encoding="utf-8").replace("\r\n", "\n")
    text = re.sub(r"^-- Generated by DW Wizard.*$", "", text, flags=re.M)
    return hashlib.sha256(text.encode()).hexdigest()


def have_columns(db: Warehouse) -> dict[str, dict[str, tuple]]:
    out: dict[str, dict[str, tuple]] = {}
    for schema, table, column, typ, size, digits, scale, nullable in db.rows(
            "SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, "
            "c.CHARACTER_MAXIMUM_LENGTH, c.NUMERIC_PRECISION, c.NUMERIC_SCALE, c.IS_NULLABLE "
            "FROM INFORMATION_SCHEMA.COLUMNS AS c JOIN INFORMATION_SCHEMA.TABLES AS t "
            "ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME "
            "WHERE t.TABLE_TYPE = 'BASE TABLE' AND c.TABLE_SCHEMA IN ('bronze', 'gold')"):
        base = re.sub(r"\(.*", "", str(typ).lower()).strip()
        wide = base.startswith("n") and base in SAME_TYPE and SAME_TYPE[base] == "varchar"
        out.setdefault(f"{schema}.{table}".lower(), {})[column.lower()] = (
            SAME_TYPE.get(base, base), None if size in (None, -1) else int(size),
            digits, scale, str(nullable).upper() == "YES", wide, column)
    return out


def quoted(name: str) -> str:
    return ".".join("[" + p.replace("]", "]]") + "]" if SQL_SERVER
                    else '"' + p.replace('"', '""') + '"' for p in name.split(".", 1))


def column_changes(db: Warehouse) -> tuple[list[tuple[str, str]], list[str]]:
    """(statements that are safe to run, notes on what a person has to decide)."""
    have, safe, ask = have_columns(db), [], []
    for table, columns in PLAN["tables"].items():
        now_there = have.get(table.lower())
        if now_there is None:
            continue                    # a new table: the CREATE script makes it
        left = dict(now_there)
        for c in columns:
            old = left.pop(c["name"].lower(), None)
            col = quoted(c["name"]) if "." not in c["name"] else c["name"]
            if old is None:
                add = "ADD COLUMN" if not SQL_SERVER else "ADD"
                safe.append((f"{table}: add column {c['name']} ({c['type']})",
                             f"ALTER TABLE {quoted(table)} {add} {col} {c['type']}"
                             + (" NULL" if SQL_SERVER else "")))
                continue
            base, size, digits, scale, nullable, wide, _ = old
            want = c["base"]
            grow = f"ALTER TABLE {quoted(table)} ALTER COLUMN {col} {c['type']}" + \
                (" NULL" if nullable else " NOT NULL")
            if base == want == "varchar":
                bigger = size is not None and (c["length"] is None or c["length"] > size)
                smaller = c["length"] is not None and (size is None or size > c["length"])
                if PLAN["target"] == "tsql" and (bigger or (c["unicode"] and not wide)):
                    if smaller:
                        ask.append(f"{table}.{c['name']} should hold any language, but it is "
                                   f"longer than the design. Change it by hand.")
                    else:
                        safe.append((f"{table}: make {c['name']} longer ({c['type']})", grow))
                elif bigger and SQL_SERVER:
                    ask.append(f"{table}.{c['name']} holds {size} characters and the design "
                               f"needs {c['type']}. Fabric may need the table rebuilt.")
            elif base in INTS and want in INTS:
                if INTS.index(want) > INTS.index(base):
                    ask.append(f"{table}.{c['name']} is {base} and the design needs {want}. "
                               f"Large values will fail to load.\n        {grow};")
            elif base == want == "decimal":
                whole = (c["precision"] - c["scale"]) > (digits or 18) - (scale or 0)
                if whole or c["scale"] > (scale or 0):
                    ask.append(f"{table}.{c['name']} is decimal({digits},{scale}) and the design "
                               f"needs {c['type']}. Values may not fit.\n        {grow};")
            elif base == want == "binary" and size is not None and (
                    c["length"] is None or c["length"] > size):
                ask.append(f"{table}.{c['name']} holds {size} bytes and the design needs "
                           f"{c['type']}.\n        {grow};")
            elif base != want and want == "varchar" and base in KNOWN:
                ask.append(f"{table}.{c['name']} is {base} and the design has text "
                           f"({c['type']}). Text will fail to load.\n        {grow};")
            elif base != want and want != "varchar":    # a type not known here lands as text
                ask.append(f"{table}.{c['name']} is {base} and the design has {c['type']}.")
        for old in left.values():
            if old[4]:
                continue
            free = may_be_empty(table, old)
            if free:
                safe.append((f"{table}: {old[6]} is not in the design any more. It stays, and new "
                             "rows leave it empty", free))
            else:
                ask.append(f"{table}.{old[6]} is not in the design any more and cannot be empty, "
                           "so new rows will fail. Give it a default or allow empty values.")
        joined = {j["table"] for j in joins_to_do(have)}
        key = [k for k in PLAN.get("keys", {}).get(table, []) if k.lower() not in now_there]
        if key and table not in joined and db.rows(f"SELECT COUNT(*) FROM {quoted(table)}")[0][0]:
            ask.append(f"{table} tells its rows apart by {', '.join(key)} now, and the rows it "
                       "has do not have that. Rename or drop the table (its history goes with "
                       "it), then deploy again.")
    return safe, ask


def may_be_empty(table: str, column: tuple) -> str | None:
    """The statement that lets a column nobody fills any more be empty. None: by hand."""
    base, size, digits, scale, _, wide, name = column
    if not SQL_SERVER:
        return f'ALTER TABLE {quoted(table)} ALTER COLUMN "{name}" DROP NOT NULL'
    kinds = {"varchar": f"{'N' if wide else ''}VARCHAR({size or 'MAX'})",
             "decimal": f"DECIMAL({digits},{scale})", "int": "INT", "bigint": "BIGINT",
             "smallint": "SMALLINT", "boolean": "BIT", "date": "DATE", "datetime": "DATETIME2(6)"}
    if PLAN["target"] != "tsql" or base not in kinds:
        return None         # Fabric Warehouse cannot change a column
    index = f"ix_{table.split('.')[1]}_{name}"[:120]        # the one 07_indexes.sql made
    return (f"DROP INDEX IF EXISTS {bracket(index)} ON {quoted(table)}; ALTER TABLE "
            f"{quoted(table)} ALTER COLUMN {bracket(name)} {kinds[base]} NULL")


def joins_to_do(have: dict) -> list[dict]:
    """Dimensions that now join several sources, and still hold rows of the first one alone."""
    return [j for j in PLAN.get("joins", []) if j["table"].lower() in have
            and j["match"].lower() not in have[j["table"].lower()]
            and j["old_key"].lower() in have[j["table"].lower()]]


def deployed(db: Warehouse) -> dict[str, str]:
    try:
        return {r[0]: r[1] for r in db.rows(
            "SELECT script, checksum FROM ops.deploy_log ORDER BY deployed_at")}
    except Exception:
        return {}                       # first deploy: the table is not there yet


def wider_type(old: str, new: str) -> bool:
    """Every value of type `old` still fits `new` ("VARCHAR(20)", "DECIMAL(10,2)", "INT")."""
    def parts(text: str) -> tuple[str, list[int]]:
        word = re.split(r"[ (]", text.strip().upper(), maxsplit=1)[0]
        any_language.append(word == "NVARCHAR")
        sizes = [10 ** 9 if x == "MAX" else int(x) for x in re.findall(r"\d+|MAX", text.upper())]
        return {"NVARCHAR": "VARCHAR", "STRING": "VARCHAR", "INTEGER": "INT"}.get(word, word), sizes
    any_language: list[bool] = []
    (a, size), (b, room) = parts(old), parts(new)
    whole = ["SMALLINT", "INT", "BIGINT"]
    if a in whole and b in whole:
        return whole.index(b) >= whole.index(a)
    if a != b or any_language == [True, False]:     # VARCHAR turns other alphabets into ?
        return False
    if a == "DECIMAL" and len(size) == len(room) == 2:
        return room[1] >= size[1] and room[0] - room[1] >= size[0] - size[1]
    return a not in ("VARCHAR", "VARBINARY") or not room or (bool(size) and room[0] >= size[0])


def contract_changes(old: list, new: list) -> tuple[list[str], list[str]]:
    """(changes that break what people were promised, changes that do not).
    Items are [kind, item, definition]."""
    before = {(k, i): d or "" for k, i, d in old}
    after = {(k, i): d or "" for k, i, d in new}
    breaking, safe = [], []
    gone_tables = {i for k, i in before if k == "table" and (k, i) not in after}
    new_tables = {i for k, i in after if k == "table" and (k, i) not in before}
    for (kind, item), was in before.items():
        inside = kind == "column" and item.rsplit(".", 1)[0]
        if inside and inside in gone_tables:
            continue
        now = after.get((kind, item))
        if now is None:
            if kind == "refresh":
                breaking.append(f"no refresh time is promised any more (was: {was})")
            else:
                breaking.append(f"{kind} {item} is gone")
        elif now == was:
            continue
        elif kind == "table":
            breaking.append(f"{item}: a row means something else now ({was} -> {now})")
        elif kind == "metric":
            breaking.append(f"metric {item} means something else now ({was} -> {now})")
        elif kind == "refresh":
            a, b = (int(re.search(r"\d+", x).group()) for x in (was, now))
            (breaking if b > a else safe).append(f"refresh: {was} -> {now}")
        else:
            must, still = "never empty" in was, "never empty" in now
            old_type, new_type = was.split(", never")[0], now.split(", never")[0]
            text = f"{item}: {was} -> {now}"
            if not wider_type(old_type, new_type):
                breaking.append(text)
            elif must and not still:
                breaking.append(f"{item} can be empty now")
            else:
                safe.append(text)
    for (kind, item), now in after.items():
        if (kind, item) in before or (kind == "column" and item.rsplit(".", 1)[0] in new_tables):
            continue
        safe.append(f"new {kind} {item}" if kind != "refresh" else f"refresh promised: {now}")
    return breaking, safe


def next_version(last: str, breaking: list, safe: list) -> str:
    """1.4.0 -> 2.0.0 when something breaks, 1.5.0 when something is added, else the same."""
    major, minor = (int(x) for x in (re.findall(r"\d+", last) + ["0", "0"])[:2])
    return f"{major + 1}.0.0" if breaking else f"{major}.{minor + 1}.0" if safe else last


def promised_here(db: Warehouse) -> tuple[str, list]:
    """(version, items) of the contract this warehouse was last deployed with."""
    try:
        got = db.rows("SELECT item_kind, item, definition, contract_version FROM ops.contract")
    except Exception:
        return "", []                   # no contract was ever deployed here
    return (got[0][3], [list(r[:3]) for r in got]) if got else ("", [])


def compare_contract(db: Warehouse) -> tuple[list[str], bool]:
    """(promises this deploy would break, does the stored contract need an update)."""
    mine = PLAN.get("contract")
    was, items = promised_here(db)
    if not mine:
        if items:
            say(f"\n  ! This warehouse has a contract (version {was}) and this folder has none. "
                "It is not checked.")
        return [], False
    if not items:
        say(f"\nContract: version {mine['version']}, the first one here.")
        return [], True
    breaking, safe = contract_changes(items, mine["items"])
    if not breaking and not safe:
        return [], was != mine["version"]
    say(f"\nContract: version {was} here, version {mine['version']} in this folder.")
    for x in safe:
        say(f"  - {x}")
    if was == mine["version"]:
        say("  ! It changed, but the version is the same. Press Publish in step 6c so people can "
            "see there is a new one.")
    return [f"This breaks the contract people have (version {was}): {x}" for x in breaking], True


def store_contract(db: Warehouse) -> None:
    mine = PLAN["contract"]
    db.rows("DELETE FROM ops.contract")
    at = now()
    for kind, item, definition in mine["items"]:
        db.rows("INSERT INTO ops.contract (item_kind, item, definition, contract_version, "
                "deployed_at) VALUES (?, ?, ?, ?, ?)", kind, item, definition, mine["version"], at)
    say(f"  contract version {mine['version']}")


def broken_promises(db: Warehouse, run: str, step: dict) -> list[tuple]:
    """DuckDB: check one source. Writes ops.contract_log, returns what is broken."""
    db.rows("DELETE FROM ops.contract_log WHERE run_id = ? AND contract = ?", run,
            step["contract"])
    found = [r for sql in step["sql"] for r in db.rows(sql)]
    for table, promise, broken in found:
        db.rows("INSERT INTO ops.contract_log (run_id, contract, table_name, promise, broken, "
                "on_break, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?)", run, step["contract"], table,
                promise, int(broken), step["on_break"], now())
    return found


def contract(cfg: dict, env: str, args) -> None:
    """Are the promises kept right now? Loads nothing."""
    mine = PLAN.get("contract")
    if not mine:
        raise Problem("This folder has no data contracts. Turn them on in step 6c.")
    db, bad, run = Warehouse(cfg), [], "by hand"
    for s in mine["sources"]:
        if PLAN["output"] == "dbt":
            break
        if SQL_SERVER:
            db.rows(f"EXEC ops.check_contract_{s['slug']} @run_id = ?, @quiet = 1", run)
            found = db.rows("SELECT table_name, promise, broken FROM ops.contract_log WHERE "
                            "run_id = ? AND contract = ? ORDER BY table_name, promise", run,
                            s["source"])
        else:
            step = next(x for x in PLAN["steps"] if x.get("contract") == s["source"])
            found = broken_promises(db, run, step)
        say(f"{'BROKEN' if found else 'kept':8} {s['source']}")
        for table, promise, broken in found:
            say(f"           {table}: {promise} ({broken:,} broken)")
        bad += [f"{s['source']}: {t}: {p} ({n:,})" for t, p, n in found]
    hours = mine.get("refresh_hours")
    if hours:
        last = db.rows("SELECT MAX(ended_at) FROM ops.run_log WHERE step_no = 0 AND "
                       "status = 'ok'")[0][0]
        age = (now() - last).total_seconds() / 3600 if last else None
        late = age is None or age > hours
        seen = "no good load yet" if age is None else f"last good load {age:,.1f} hours ago"
        say(f"{'BROKEN' if late else 'kept':8} a good load every {hours} hours: {seen}")
        if late:
            bad.append(f"a good load every {hours} hours: {seen}")
    if PLAN["output"] == "dbt":
        db.con.close()
        dbt(cfg, env, "test", "--select", *mine["dbt_tests"])
        say("kept     every source (dbt tests)")
    if bad:
        raise RuntimeError("Contract broken:\n" + "\n".join(bad))


def own_scripts() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "custom").glob("*.sql"))


def look(db: Warehouse, everything: bool) -> tuple[list, list[str], list[str], list[str]]:
    done = deployed(db)
    safe, ask = column_changes(db)
    scripts = [s for s in PLAN["scripts"] if everything or done.get(s) != checksum(s)]
    if safe:                            # views and procedures may use the new columns
        scripts = list(PLAN["scripts"])
    changed = [s for s in own_scripts() if s in done and done[s] != checksum(s)]
    for s in changed:
        ask.append(f"{s} already ran here and was edited since. Put the change in a new file.")
    mine = [s for s in own_scripts() if s not in done]
    return safe, scripts, mine, ask


def show(safe, scripts, mine, ask) -> None:
    for title, items in (("Columns to add or make longer", [s[0] for s in safe]),
                         ("Scripts to run", scripts), ("Your own scripts to run once", mine)):
        if items:
            say(f"\n{title}:")
            for x in items:
                say(f"  - {x}")
    if ask:
        say("\nNeeds a decision from you (nothing below is done for you):")
        for x in ask:
            say(f"  ! {x}")
    if not (safe or scripts or mine or ask):
        say("\nNothing to change. The warehouse matches this folder.")


def deploy(cfg: dict, env: str, args) -> None:
    db = Warehouse(cfg)
    say(f"Connected to {db.name} ({env}).")
    safe, scripts, mine, ask = look(db, args.all)
    sec = security_plan() if SQL_SERVER else {}
    if sec.get("script") and PLAN["output"] == "dbt":
        scripts = [s for s in scripts if s != sec["script"]]     # dbt makes the tables
        say("Privacy and access are applied after each load (dbt builds the tables).")
    elif sec.get("script") and scripts and sec["script"] not in scripts:
        scripts.append(sec["script"])       # rights and filters follow every change
    broken, renew = compare_contract(db)
    ask += broken
    show(safe, scripts, mine, ask)
    if not sec and "sql/10_security.sql" in deployed(db):
        say("\n  ! This warehouse has roles and protection from an earlier folder, and this one "
            "has no\n    sql/10_security.sql. They are still in place: remove them by hand or "
            "choose again in step 4c.")
    members = member_changes(db, cfg, sec) if sec.get("script") and args.command == "check" \
        else []
    for verb, role, member in members:
        say(f"  role member to {verb.lower()}: {member} ({role})")
    still = left_over(db, security_plan())
    if still:
        say("\nRemoved in the wizard but still in the warehouse (not dropped for you, see "
            "security/drop_removed_columns.sql):")
        for x in still:
            say(f"  ! {x}")
    if args.command == "check":
        return
    if ask and not args.skip_decisions:
        raise Problem("Stopped before changing anything. Sort out the points above, or add "
                      "--skip-decisions to deploy the rest and leave them as they are.")
    if not (safe or scripts or mine or renew):
        if sec.get("script"):
            set_members(db, member_changes(db, cfg, sec))    # only the settings changed
        return
    if not args.yes:
        if cfg.get("protected"):
            if input(f"\n{env} is protected. Type its name to continue: ").strip() != env:
                raise Problem("Nothing was changed.")
        elif input("\nContinue? [y/N] ").strip().lower() not in ("y", "yes"):
            raise Problem("Nothing was changed.")
    joining = joins_to_do(have_columns(db)) if safe else []
    first = PLAN["log_script"]
    for s in dict.fromkeys(["sql/00_schemas.sql", first]):
        db.script(s)
    if sec.get("encrypt"):
        master_key(db, cfg)
    if safe and sec.get("lift"):
        db.script(sec["lift"])          # a row filter blocks changes to the columns it reads
    for label, sql in safe:
        say(f"  {label}")
        db.rows(sql)
    who = getpass.getuser()[:200]
    for s in scripts + mine:
        say(f"  {s}")
        db.script(s)
        db.rows("DELETE FROM ops.deploy_log WHERE script = ?", s)
        db.rows("INSERT INTO ops.deploy_log (script, checksum, deployed_at, deployed_by, "
                "environment) VALUES (?, ?, ?, ?, ?)", s, checksum(s), now(), who, env)
    for j in joining:       # after the scripts: it reads the new silver view
        say(f"  {j['table']}: its rows get {j['match']}, so their keys and history stay")
        db.rows(j["fill"])
    if renew:
        store_contract(db)
    if sec.get("script") and PLAN["output"] != "dbt":
        set_members(db, member_changes(db, cfg, sec))
    say(f"\nDone. {env} is up to date.")


# ---------------------------------------------------------------- privacy and access
def security_plan() -> dict:
    path = ROOT / "security" / "tool.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def bracket(name: str) -> str:
    return "[" + str(name).replace("]", "]]") + "]"


def master_key(db: Warehouse, cfg: dict) -> None:
    """The database master key protects the encryption certificate. Made once. The password is
    read from where the settings say and is never printed or logged."""
    if db.rows("SELECT name FROM sys.symmetric_keys WHERE name = '##MS_DatabaseMasterKey##'"):
        return
    where = (cfg.get("security") or {}).get("master_key_password_from")
    if not where:
        raise Problem("Encryption needs a password. In the settings file add:\n[security]\n"
                      'master_key_password_from = "env:DW_KEY_PASSWORD"')
    password = secret(where, "database master key password")
    try:
        db.rows("CREATE MASTER KEY ENCRYPTION BY PASSWORD = '"
                + password.replace("'", "''") + "'")
    except Exception as error:      # the driver's message could repeat the statement
        raise Problem("The database master key could not be created "
                      f"({type(error).__name__}). Is the password strong enough, and may this "
                      "account create it?") from None
    say("  created the database master key")


def member_changes(db: Warehouse, cfg: dict, sec: dict) -> list[tuple[str, str, str]]:
    """(ADD or DROP, role, member): make each role under [roles] match the settings file."""
    out = []
    ours = set(sec.get("roles", {})) | {"dw_loader"}
    for role, members in (cfg.get("roles") or {}).items():
        if role not in ours:
            say(f"  ! [roles] {role} is not a role of this warehouse; skipped")
            continue
        have = [r[0] for r in db.rows(
            "SELECT m.name FROM sys.database_role_members AS rm "
            "JOIN sys.database_principals AS r ON r.principal_id = rm.role_principal_id "
            "JOIN sys.database_principals AS m ON m.principal_id = rm.member_principal_id "
            "WHERE r.name = ?", role)]
        low = {h.lower() for h in have}
        want = {str(m).lower() for m in members}
        out += [("ADD", role, str(m)) for m in members if str(m).lower() not in low]
        out += [("DROP", role, h) for h in have if h.lower() not in want]
    return out


def set_members(db: Warehouse, changes: list[tuple[str, str, str]]) -> None:
    for verb, role, member in changes:
        try:
            if verb == "ADD" and PLAN["target"] == "fabric":
                db.rows(f"GRANT CONNECT TO {bracket(member)}")      # makes the user
            db.rows(f"ALTER ROLE {bracket(role)} {verb} MEMBER {bracket(member)}")
            say(f"  {verb.lower()} {member} {'to' if verb == 'ADD' else 'from'} {role}")
        except Exception as error:
            how = "" if PLAN["target"] == "fabric" else (
                f"\n      If they are not a user of this database yet: CREATE USER "
                f"{bracket(member)} FROM EXTERNAL PROVIDER; (Entra ID) or CREATE USER "
                f"{bracket(member)}; (Windows or SQL login)")
            say(f"  ! could not {verb.lower()} {member} ({role}): {str(error)[:200]}{how}")


def left_over(db: Warehouse, sec: dict) -> list[str]:
    """Removed columns the warehouse still has. Never dropped for you."""
    if not sec.get("removed"):
        return []
    have = have_columns(db)
    return [f"{t}.{c}" for t, c in sec["removed"] if c.lower() in have.get(t.lower(), {})]


# ---------------------------------------------------------------- load
def write_log(db: Warehouse, run: str, no: int, step: str, status: str, started, before=None,
              after=None, message=None) -> None:
    db.rows("DELETE FROM ops.run_log WHERE run_id = ? AND step_no = ?", run, no)
    db.rows("INSERT INTO ops.run_log (run_id, step_no, step, status, started_at, ended_at, "
            "rows_before, rows_after, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", run, no, step,
            status, started, None if status == "running" else now(), before, after,
            (message or "")[:3900] or None)


def failed_step(db: Warehouse) -> tuple[str | None, int]:
    """(the last run, the step of today's plan to carry on at). 0 when it did not fail in a step.
    Steps are found by name: a deploy in between can add, drop or move tables. A table that is
    new since then, or never got its turn, is not skipped either."""
    last = db.rows("SELECT run_id, status FROM ops.run_log WHERE step_no = 0 "
                   "ORDER BY started_at DESC")
    if not last or last[0][1] == "ok":
        return None, 0
    run = last[0][0]
    failed = {r[0] for r in db.rows(
        "SELECT step FROM ops.run_log WHERE run_id = ? AND step_no BETWEEN 1 AND 8980 AND "
        "status NOT IN ('ok', 'warning')", run)}
    if not failed:
        return run, 0
    # What finished in the failed runs since the last good one. A restart logs only its own steps.
    done = {r[0] for r in db.rows(
        "SELECT s.step FROM ops.run_log AS s JOIN ops.run_log AS r ON r.run_id = s.run_id AND "
        "r.step_no = 0 WHERE s.step_no BETWEEN 1 AND 8980 AND s.status IN ('ok', 'warning') AND "
        "r.status <> 'ok' AND r.started_at > COALESCE((SELECT MAX(g.started_at) FROM ops.run_log "
        "AS g WHERE g.step_no = 0 AND g.status = 'ok'), CAST('1900-01-01' AS TIMESTAMP))")}
    for no, step in enumerate(PLAN["steps"], 1):
        if step["name"] in failed or (step["name"] not in done and not step["reload"]):
            if step["reload"]:
                raise Problem("The last run was a date reload, and it failed. Fix the cause and "
                              "run the reload again with its dates: --restart has no dates.")
            return run, no
    return run, 0


def steps_here(db: Warehouse, run: str, first: int, days: tuple[str, str] | None) -> None:
    """DuckDB: run the load step by step, each in its own transaction."""
    begun = now()
    write_log(db, run, 0, "run", "running", begun)

    def count(table):
        return db.rows(f"SELECT COUNT(*) FROM {quoted(table)}")[0][0]
    for no, step in enumerate(PLAN["steps"], 1):
        if no < first or (step["reload"] and not days):
            continue
        at = now()
        if step.get("contract"):
            write_log(db, run, no, step["name"], "running", at)
            found = broken_promises(db, run, step)
            text = "Broken promises: " + "; ".join(
                f"{t}: {p} ({n} broken)" for t, p, n in found)[:1700] + "." + (
                f" Ask {step['who']}." if step["who"] else "") if found else None
            stop = bool(found) and step["on_break"] == "stop"
            write_log(db, run, no, step["name"], "failed" if stop else "warning" if found
                      else "ok", at, message=text)
            if stop:
                write_log(db, run, 0, "run", "failed", begun, message=f"Step {step['name']}: {text}")
                raise RuntimeError(f"Step {step['name']}: {text}")
            continue
        before = count(step["table"])
        write_log(db, run, no, step["name"], "running", at, before)
        try:
            db.rows("BEGIN TRANSACTION")
            for sql in step["sql"]:
                if days:
                    sql = sql.replace("{from}", days[0]).replace("{to}", days[1])
                db.rows(sql)
            db.rows("COMMIT")
        except Exception as error:
            try:
                db.rows("ROLLBACK")
            except Exception:
                pass
            write_log(db, run, no, step["name"], "failed", at, before, None, str(error))
            write_log(db, run, 0, "run", "failed", begun, None, None,
                      f"Step {step['name']}: {error}")
            raise RuntimeError(f"Step {step['name']}: {error}") from error
        write_log(db, run, no, step["name"], "ok", at, before, count(step["table"]))
    write_log(db, run, 0, "run", "ok", begun)


def count_rows(db: Warehouse, run: str) -> None:
    """Compare the rows of every layer. SQL Server and Fabric do it in gold.load_all."""
    sql = PLAN.get("row_counts")
    if not sql:
        return
    at = now()
    try:
        db.rows("DELETE FROM ops.row_counts WHERE run_id = ?", run)
        db.rows(sql, run)
        bad = db.rows("SELECT source_table, not_arrived, not_in_gold, gold_table FROM "
                      "ops.row_counts WHERE run_id = ? AND not_arrived + not_in_gold > 0 "
                      "ORDER BY not_arrived + not_in_gold DESC, source_table", run)
        text = "Rows are missing. " + "; ".join(
            f"{t}: " + " ".join(([f"{a:,} row(s) did not reach bronze."] if a else []) + (
                [f"{b:,} row(s) are not in {g}."] if b else [])) for t, a, b, g in bad[:12]) \
            if bad else None
        write_log(db, run, 8990, "row counts", "warning" if bad else "ok", at, message=text)
    except Exception as error:      # gold is loaded: counting must not make that a failure
        write_log(db, run, 8990, "row counts", "warning", at,
                  message=f"The rows could not be counted: {str(error)[:600]}. A warehouse made "
                  "before DW Wizard 0.13 needs one deploy first.")


def show_counts(db: Warehouse, run: str | None = None) -> None:
    """Rows per table from the source to gold, with the reason for every difference."""
    try:
        run = run or next(iter(db.rows("SELECT run_id FROM ops.run_log WHERE step = 'row counts' "
                                       "ORDER BY started_at DESC")), [None])[0]
        found = db.rows("SELECT source_table, source_rows, bronze_rows, not_arrived, older_copies, "
                        "filtered_out, silver_rows, gold_table, not_in_gold FROM ops.row_counts "
                        "WHERE run_id = ? ORDER BY source_table", run) if run else []
    except Exception:
        found = []
    if not found:
        return
    wide = max(12, *(len(r[0]) for r in found))
    say(f"\n  {'Row counts':{wide}}{'source':>12}{'bronze':>12}{'silver':>12}")
    for name, src, bronze, lost, older, out, silver, gold, missing in found:
        why = ([f"{lost:,} did not arrive"] if lost else []) + \
            ([f"{older:,} older or double"] if older else []) + \
            ([f"{out:,} left out by a rule"] if out else []) + \
            ([f"{missing:,} not in {gold}"] if missing else [])
        say(f"  {name:{wide}}{'-' if src is None else format(src, ','):>12}{bronze:>12,}"
            f"{silver:>12,}   {'! ' if lost or missing else ''}"
            + (", ".join(why) or (f"all in {gold}" if gold else "")))


def counts(cfg: dict, env: str, args) -> None:
    db = Warehouse(cfg)
    show_counts(db)
    say("\nAs of the last load. Differences are explained; a line with ! needs a look."
        if db.rows("SELECT 1 FROM ops.row_counts") else "Nothing counted yet. Run a load first.")


def dbt(cfg: dict, env: str, *words: str) -> list[str]:
    """Runs dbt. Returns the source contracts that broke but may not stop the load."""
    where = ROOT / PLAN["dbt_project"]
    target = (cfg.get("dbt") or {}).get("target", env)
    done = subprocess.run(["dbt", "--no-use-colors", *(words or ("build",)), "--project-dir",
                           str(where), "--target", target], cwd=where, capture_output=True, text=True)
    say(done.stdout)
    if done.returncode:
        lines = (done.stdout + done.stderr).splitlines()
        bad = next((i for i, x in enumerate(lines) if " Failure in " in x or "Error" in x), 0)
        raise RuntimeError(f"dbt {words[0] if words else 'build'} failed:\n"
                           + "\n".join(lines[bad:])[:3000])
    return [m.group(1) for x in done.stdout.splitlines()
            if (m := re.search(r"\bWARN \d+ (contract_\w+)", x))]


def checks(db: Warehouse) -> list[str]:
    """Names of the error checks that found failing rows."""
    path = ROOT / "dq" / "dq_checks.sql"
    if not path.exists():
        return []
    bad = []
    if SQL_SERVER:
        found = [r for b in batches(path.read_text(encoding="utf-8"))
                 for part in re.split(r";\s*$", b, flags=re.M) if part.strip()
                 and re.sub(r"--.*", "", part).strip() for r in db.rows(part)]
    else:
        found = [db.con.execute(s).fetchone()
                 for s in db.con.extract_statements(path.read_text(encoding="utf-8"))]
    areas = dict(re.findall(r"^-- (\S+): .*\[(?:error|warn), (\w+)\]$",
                            path.read_text(encoding="utf-8"), re.M))
    score: dict[str, list[int]] = {}
    say()
    for name, level, rows in found:
        good = score.setdefault(areas.get(name, "other"), [0, 0])
        good[0] += not rows
        good[1] += 1
        if rows:
            say(f"  {level.upper()} {name}: {rows:,} failing row(s)")
            if level == "error":
                bad.append(f"{name} ({rows:,})")
    order = ["clean", "consistent", "conformed", "current", "comprehensive", "other"]
    say("  Checks passed: " + ", ".join(f"{k.capitalize()} {score[k][0]} of {score[k][1]}"
                                        for k in order if k in score))
    return bad


def sources(env: str) -> None:
    """Copy the sources into bronze. Before the warehouse opens: DuckDB has one writer."""
    for script in PLAN.get("loaders", []):
        say("Copying the sources" if script.endswith("load_tables.py") else f"Reading {script}")
        done = subprocess.run([sys.executable, str(ROOT / script)],
                              env={**os.environ, "DW_ENV": env})
        if done.returncode:
            raise RuntimeError(f"{script} failed (code {done.returncode}): gold was not loaded")


def check_sources(cfg: dict, env: str) -> None:
    script = "sources/load_tables.py"
    if script not in PLAN.get("loaders", []) or not cfg.get("source"):
        return
    say("\nSources:")
    done = subprocess.run([sys.executable, str(ROOT / script), "--check"],
                          env={**os.environ, "DW_ENV": env})
    if done.returncode:
        raise Problem("Fix the sources marked PROBLEM before you load.")


def ask_sources(env: str) -> list[str]:
    """The [source.*] sections: where each source is. Never a password."""
    lines: list[str] = []
    for s in PLAN.get("sources", []):
        name, engine, known = s["name"], s["engine"], s["known"] if env == "dev" else {}
        say(f"\nSource {name} ({s['label']})")
        if ask("Copy it into the warehouse on every load?", "y", ["y", "n"]) == "n":
            continue
        key = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else text_of(name)
        lines += ["", f"[source.{key}]"]
        if engine == "file":
            folder = ask("Folder with its files", f"data/{name}")
            lines.append(f"folder = {text_of(folder)}")
            where = pathlib.Path(folder)
            where = where if where.is_absolute() else ROOT / where
            where.mkdir(parents=True, exist_ok=True)
            say(f"  Put these files there: {', '.join(s['files'])}")
            continue
        if engine == "duckdb":
            lines.append(f"path = {text_of(ask('Database file', known.get('path', '')))}")
            continue
        lines += [f"server = {text_of(ask('Server', str(known.get('server', ''))))}",
                  f"database = {text_of(ask('Database', str(known.get('database', ''))))}"]
        login = "sql"
        if engine in ("sqlserver", "azuresql", "fabric"):
            login = ask("How do you sign in?", "entra" if engine != "sqlserver" else "windows",
                        ["windows", "entra", "sql", "service_principal", "managed_identity"])
            lines.append(f"login = {text_of(login)}")
            if engine == "sqlserver" and ask("Is it a local server with its own certificate?", "n",
                                             ["y", "n"]) == "y":
                lines.append("trust_server_certificate = true")
        elif known.get("port"):
            lines.append(f"port = {int(known['port'])}")
        if engine == "snowflake":
            lines.append(f"warehouse = {text_of(ask('Compute warehouse', known.get('warehouse', '')))}")
        if login in ("sql", "service_principal"):
            lines.append(f"user = {text_of(ask('User', str(known.get('username', ''))))}")
            variable = "DW_SOURCE_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()
            lines.append("password_from = " + text_of("env:" + ask(
                "Environment variable that holds its password", variable)))
    return lines


def load(cfg: dict, env: str, args) -> None:
    if args.command == "load" and not getattr(args, "restart", False):
        sources(env)
    db = Warehouse(cfg)
    run, days = str(uuid.uuid4()), None
    if args.command == "reload":
        if not PLAN["reloads"]:
            raise Problem("No fact in this design can be reloaded by date.")
        a, b = args.start, args.end or dt.date.today()
        if a > b:
            raise Problem("--from is after --to")
        days = (a.isoformat(), b.isoformat())
        say(f"Reloading {a} to {b}: {', '.join(PLAN['reloads'])}")
    say(f"Loading {db.name} ({env}), run {run}")
    begun = now()
    if PLAN["output"] == "dbt":
        write_log(db, run, 0, "run", "running", begun)
        sec = security_plan() if SQL_SERVER else {}
        if sec.get("script"):
            try:        # dbt must read real values, and rebuilds tables a filter would hold
                db.rows("IF OBJECT_ID(N'ops.assert_loader') IS NOT NULL EXEC ops.assert_loader")
            except Exception as error:
                write_log(db, run, 0, "run", "failed", begun, message=str(error))
                raise
            if deployed(db).get(sec["script"]):
                db.script(sec["lift"])
        if not SQL_SERVER:
            db.con.close()              # DuckDB allows one writer, and dbt needs it
        soft: list[str] = []
        try:
            soft = dbt(cfg, env)
            problem = None
        except Exception as error:
            problem = error
        db = db if SQL_SERVER else Warehouse(cfg)
        if sec.get("script"):       # put the protection back, also after a failed build
            try:
                if sec.get("encrypt"):
                    master_key(db, cfg)
                db.script(sec["script"])
                set_members(db, member_changes(db, cfg, sec))
                db.rows("DELETE FROM ops.deploy_log WHERE script = ?", sec["script"])
                db.rows("INSERT INTO ops.deploy_log (script, checksum, deployed_at, deployed_by, "
                        "environment) VALUES (?, ?, ?, ?, ?)", sec["script"],
                        checksum(sec["script"]), now(), getpass.getuser()[:200], env)
            except Exception as error:
                problem = problem or error
        write_log(db, run, 0, "run", "failed" if problem else "ok", begun,
                  message=str(problem) if problem else None)
        for no, name in enumerate(soft, 1):
            write_log(db, run, no, name, "warning", begun, message="Broken promise. The dbt test "
                      f"{name} lists the rows.")
        if problem:
            raise problem
        count_rows(db, run)
    else:
        try:
            if SQL_SERVER:
                db.rows("EXEC gold.load_all @run_id = ?, @restart = ?, @reload_from = ?, "
                        "@reload_to = ?", run, int(bool(getattr(args, "restart", False))),
                        *(days or (None, None)))
            else:
                first = 1
                if getattr(args, "restart", False):
                    old, first = failed_step(db)
                    say(f"Carrying on at step {first} of today's plan. The run that failed: {old}"
                        if first else "The last run did not fail in a step, so everything runs.")
                steps_here(db, run, first or 1, days)
        except Exception as error:
            if not days:
                raise
            raise RuntimeError(f"{error}\n\nThe dates were not all reloaded. When it is fixed, "
                               f"run the reload again from {days[0]} to {days[1]}.") from error
        if not SQL_SERVER:
            count_rows(db, run)
    for step, status, before, after in db.rows(
            "SELECT step, status, rows_before, rows_after FROM ops.run_log WHERE run_id = ? "
            "AND step_no > 0 ORDER BY step_no", run):
        more = "" if after is None or before is None else f"  ({after - before:+,})"
        say(f"  {status:8} {step}: {after if after is not None else '?':,} rows{more}"
            if after is not None else f"  {status:8} {step}")
    show_counts(db, run)
    warned = db.rows("SELECT step, message FROM ops.run_log WHERE run_id = ? AND "
                     "status = 'warning' ORDER BY step_no", run)
    for step, message in warned:
        say(f"  WARNING {step}: {message}")
    if warned:          # the load went on, but someone has to know
        alert(cfg, env, f"Look at this, the load went on: {PLAN['project']} ({env})",
              "\n".join(f"{s}: {m}" for s, m in warned) + f"\n\nRun: {run}")
    bad = [] if PLAN["output"] == "dbt" else checks(db)
    if bad:
        text = "Data checks failed: " + ", ".join(bad)
        write_log(db, run, 9000, "data checks", "failed", now(), message=text)
        db.rows("UPDATE ops.run_log SET status = 'failed', message = ? WHERE run_id = ? AND "
                "step_no = 0", text[:3900], run)
        if PLAN["stop_on_failed_checks"]:
            raise RuntimeError(text + "\n\nGold was loaded. Fix the data, then load again.")
    if PLAN["clean_up"] and not days:
        say("  removing old copies from bronze")
        db.rows("EXEC bronze.clean_up") if SQL_SERVER else db.script(PLAN["clean_up"])
    say("Load finished." if not bad else "Load finished, with failed checks.")


def status(cfg: dict, env: str, args) -> None:
    db = Warehouse(cfg)
    runs = db.rows("SELECT run_id, status, started_at, ended_at, message FROM ops.run_log "
                   "WHERE step_no = 0 ORDER BY started_at DESC")[:args.last]
    if not runs:
        say("No runs yet.")
        return
    say(f"Last {len(runs)} run(s) on {db.name}. Times are UTC.\n")
    for run, state, start, end, message in runs:
        took = f"{(end - start).total_seconds():,.0f} s" if end else "not finished"
        say(f"{start:%Y-%m-%d %H:%M}  {state:8} {took:>12}  {run}")
        if message:
            say(f"    {message.strip()[:300]}")
    say("\nSteps of the newest run:")
    for step, state, before, after, message in db.rows(
            "SELECT step, status, rows_before, rows_after, message FROM ops.run_log "
            "WHERE run_id = ? AND step_no > 0 ORDER BY step_no", runs[0][0]):
        rows = "" if after is None else f"{after:>14,} rows"
        more = "" if after is None or before is None else f"  ({after - before:+,})"
        say(f"  {state:8} {step:40}{rows}{more}")
        if message and state != "ok":
            say(f"           {message.strip()[:300]}")


# ---------------------------------------------------------------- setup and schedule
def show_table(cfg: dict, env: str, args) -> None:
    """Look at the result: every table with its rows, or the first rows of one. Read only."""
    db = Warehouse(cfg)
    there = [(s, t) for s, t in db.rows(
        "SELECT table_schema, table_name FROM information_schema.tables WHERE table_schema IN "
        "('gold', 'silver', 'bronze') ORDER BY table_schema, table_name")
        if not str(t).endswith("__dw_clean")]
    if not there:
        raise Problem(f"The warehouse is empty. First: python warehouse.py deploy --env {env}")
    if not args.table:
        for layer in ("gold", "silver", "bronze"):
            say(f"\n{layer}")
            for s, t in there:
                if s == layer:
                    rows = db.rows("SELECT COUNT(*) FROM " + quoted(f"{s}.{t}"))[0][0]
                    say(f"  {t:45}{rows:>12,} rows")
        first = next((t for s, t in there if s == "gold"), "dim_date")
        say(f"\nSee one: python warehouse.py show --env {env} gold.{first}")
        return
    want = args.table.lower()
    found = [x for x in there if want in (f"{x[0]}.{x[1]}".lower(), x[1].lower())]
    if not found:
        raise Problem(f"There is no table {args.table}. See them all: python warehouse.py show "
                      f"--env {env}")
    schema, table = sorted(found, key=lambda x: x[0] != "gold")[0]
    name = quoted(f"{schema}.{table}")
    names = [r[0] for r in db.rows(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = ? AND "
        "table_name = ? ORDER BY ordinal_position", schema, table)]
    top = max(1, args.rows)
    data = db.rows(f"SELECT TOP {top} * FROM {name}" if SQL_SERVER else
                   f"SELECT * FROM {name} LIMIT {top}")

    def short(value) -> str:
        if value is None:
            return ""
        if isinstance(value, dt.datetime):
            value = f"{value:%Y-%m-%d}" if value.time() == dt.time() else f"{value:%Y-%m-%d %H:%M}"
        text = " ".join(str(value).split())
        return text if len(text) <= 24 else text[:23] + "~"
    lines = [[short(n) for n in names]] + [[short(v) for v in r] for r in data]
    wide = [max(len(r[i]) for r in lines) for i in range(len(names))]
    total = db.rows(f"SELECT COUNT(*) FROM {name}")[0][0]
    say(f"{schema}.{table}: {f'the first {len(data)} of ' if total > len(data) else ''}{total:,} "
        "rows\n")
    at = 0          # as many columns side by side as fit, the rest below
    while at < len(names):
        end, room = at, 118
        while end < len(names) and (end == at or room >= wide[end]):
            room -= wide[end] + 2
            end += 1
        for i, r in enumerate(lines):
            say("  " + "  ".join(r[j].ljust(wide[j]) for j in range(at, end)).rstrip())
            if i == 0:
                say("  " + "  ".join("-" * wide[j] for j in range(at, end)))
        at = end
        say()


def ask(question: str, default: str = "", options: list[str] | None = None) -> str:
    hint = f" ({' / '.join(options)})" if options else ""
    while True:
        got = input(f"{question}{hint}{f' [{default}]' if default else ''}: ").strip() or default
        if not options or got in options:
            return got
        say(f"Please type one of: {', '.join(options)}")


def text_of(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def setup(env: str) -> None:
    path = settings_path(env)
    if path.exists() and ask(f"settings/{env}.toml exists. Replace it?", "n", ["y", "n"]) == "n":
        return
    lines = [f"# Settings for {env}. Names only: never put a password in this file.",
             "protected = " + ("true" if ask(f"Ask for the name before changing {env}?",
                                             "y" if env.startswith("prod") else "n",
                                             ["y", "n"]) == "y" else "false"), "", "[warehouse]"]
    if LAKEHOUSE:
        del lines[-1]
    elif SQL_SERVER:
        lines += [f"server = {text_of(ask('Server'))}", f"database = {text_of(ask('Database'))}"]
        login = ask("How do you sign in?", "windows" if PLAN["target"] == "tsql" else "entra",
                    ["windows", "entra", "sql", "service_principal", "managed_identity"])
        lines.append(f"login = {text_of(login)}")
        if login in ("sql", "service_principal"):
            lines.append(f"user = {text_of(ask('User or application ID'))}")
            name = ask("Environment variable that holds the password",
                       f"DW_PASSWORD_{env.upper()}")
            lines.append(f"password_from = {text_of('env:' + name)}")
        if PLAN["target"] == "tsql" and ask("Is it a local server with its own certificate?", "n",
                                            ["y", "n"]) == "y":
            lines.append("trust_server_certificate = true")
    else:
        lines.append(f"path = {text_of(ask('Database file', f'{env}.duckdb'))}")
    lines += ["", "[alerts]"]
    to = [x.strip() for x in re.split(r"[;,]", ask("Email failures to (blank for none)"))
          if x.strip()]
    lines.append(f"email_to = {json.dumps(to)}")
    if to:
        lines += [f"email_from = {text_of(ask('Send from', to[0]))}",
                  f"smtp_server = {text_of(ask('Mail server', 'smtp.office365.com'))}",
                  f"smtp_port = {int(ask('Mail port', '587'))}", 'smtp_security = "starttls"',
                  f"smtp_user = {text_of(ask('Mail user', to[0]))}"]
        name = ask("Environment variable that holds the mail password (blank for none)",
                   "DW_MAIL_PASSWORD")
        if name:
            lines.append(f"smtp_password_from = {text_of('env:' + name)}")
    hook = ask("Environment variable that holds a Teams or Power Automate address "
               "(blank for none)")
    if hook:
        lines.append(f"webhook_from = {text_of('env:' + hook)}")
    sec = security_plan() if SQL_SERVER else {}
    if sec.get("script"):
        lines += ["", "[roles]   # users or Entra groups of this environment, by name"]
        lines += [f"{name} = []" for name in ["dw_loader", *sec.get("roles", {})]
                  if name != "dw_loader"]
        lines.append("# dw_loader = []   # the account that loads, unless it owns the database")
    if sec.get("encrypt"):
        name = ask("Environment variable that holds the database master key password",
                   f"DW_KEY_PASSWORD_{env.upper()}")
        lines += ["", "[security]", f"master_key_password_from = {text_of('env:' + name)}"]
    lines += ask_sources(env)
    plan = pipeline_plan()
    asked = [v for v in (plan or {}).get("values", [])
             if v["section"] == "pipeline" and "default" not in v]
    if asked:
        say("\nThe pipeline. Names and IDs only. Press Enter to fill one in later.")
        lines += ["", "[pipeline]"]
        lines += [f"{v['key']} = " + text_of(ask(v["hint"], v.get("suggest", "")
                                                 if env == "dev" else ""))
                  for v in asked]
    path.parent.mkdir(exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    after = "pipeline" if LAKEHOUSE else "check"
    say(f"\nWrote settings/{env}.toml. Next:\n    python warehouse.py {after} --env {env}")


def schedule(env: str, at: str) -> None:
    read_settings(env)
    me = pathlib.Path(__file__).resolve()
    if os.name == "nt":
        name = f"DW Wizard load {PLAN['project']} {env}"
        done = subprocess.run(["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", at, "/TN", name,
                               "/TR", f'"{sys.executable}" "{me}" load --env {env}'],
                              capture_output=True, text=True)
        if done.returncode:
            raise Problem(done.stderr.strip() or done.stdout.strip())
        say(f'Windows will run the load every day at {at} (Task Scheduler: "{name}").\n'
            "It runs while you are signed in. Passwords must be in environment variables of "
            "your account, not only in this window.")
        return
    hour, minute = at.split(":")
    say("Add this line with: crontab -e\n\n"
        f"{int(minute)} {int(hour)} * * * {sys.executable} {me} load --env {env}")


def day(text: str) -> dt.date:
    return dt.date.fromisoformat(text)


def clock(text: str) -> str:
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text):
        raise argparse.ArgumentTypeError("write the time as HH:MM, for example 06:00")
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 usage="python warehouse.py <command> --env <environment>")
    sub = ap.add_subparsers(dest="command", metavar="command")
    parts = {}
    for name in ("setup", "check", "deploy", "load", "reload", "status", "counts", "alert", "run",
                 "schedule", "contract", "pipeline", "show"):
        parts[name] = sub.add_parser(name)
        parts[name].add_argument("--env", required=True, type=str.lower,
                                 help="for example dev, test or prod")
    for name in ("check", "deploy"):
        parts[name].add_argument("--all", action="store_true",
                                 help="run every script again, changed or not")
    parts["deploy"].add_argument("--yes", action="store_true", help="do not ask (automation)")
    parts["deploy"].add_argument("--skip-decisions", action="store_true",
                                 help="leave the points that need a decision as they are")
    parts["load"].add_argument("--restart", action="store_true",
                               help="carry on at the step that failed last time")
    parts["reload"].add_argument("--from", dest="start", required=True, type=day)
    parts["reload"].add_argument("--to", dest="end", type=day)
    parts["status"].add_argument("--last", type=int, default=10)
    parts["schedule"].add_argument("--at", required=True, type=clock)
    parts["pipeline"].add_argument("--library", action="store_true",
                                   help="Fabric: one set of files for every workspace, with the "
                                        "values in a variable library")
    parts["show"].add_argument("table", nargs="?", help="for example gold.fact_order")
    parts["show"].add_argument("--rows", type=int, default=10)
    parts["run"].add_argument("script")
    parts["run"].add_argument("arguments", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    if not args.command:
        ap.print_help()
        return 0
    cfg: dict = {}
    try:
        if not re.fullmatch(r"[a-z0-9_-]+", args.env):
            raise Problem("Use letters, digits, - and _ in an environment name.")
        if args.command == "setup":
            setup(args.env)
            return 0
        if args.command == "pipeline":
            pipeline(args.env, args.library)
            return 0
        if LAKEHOUSE:
            raise Problem("For a Lakehouse this tool has setup and pipeline. Fabric runs the load.")
        cfg = read_settings(args.env)
        if args.command in ("check", "deploy"):
            deploy(cfg, args.env, args)
            if args.command == "check":
                check_sources(cfg, args.env)
        elif args.command in ("load", "reload"):
            load(cfg, args.env, args)
        elif args.command == "status":
            status(cfg, args.env, args)
        elif args.command == "show":
            show_table(cfg, args.env, args)
        elif args.command == "counts":
            counts(cfg, args.env, args)
        elif args.command == "contract":
            contract(cfg, args.env, args)
        elif args.command == "schedule":
            schedule(args.env, args.at)
        elif args.command == "alert":
            sent = alert(cfg, args.env, f"Test alert from the warehouse ({args.env})",
                         "Alerts work. You get one like this when a deploy, load or script fails.")
            if not sent:
                raise Problem("Nothing was sent. Fill in [alerts] in the settings file.")
            say("Sent: " + " and ".join(sent))
        else:
            done = subprocess.run([sys.executable, str(ROOT / args.script), *args.arguments],
                                  env={**os.environ, "DW_ENV": args.env})
            if done.returncode:
                raise RuntimeError(f"{args.script} ended with code {done.returncode}")
        return 0
    except KeyboardInterrupt:
        say("\nStopped.")
        return 130
    except Exception as error:
        text = str(error) or type(error).__name__
        say(f"\nFAILED: {text}")
        if args.command in ("deploy", "load", "reload", "run", "contract"):
            # An interactive "no" is not a failure to tell the team about.
            if not (isinstance(error, Problem) and sys.stdin and sys.stdin.isatty()):
                sent = alert(cfg, args.env,
                             f"Warehouse {args.command} failed: {PLAN['project']} ({args.env})",
                             f"{text[:3000]}\n\nTime: {now():%Y-%m-%d %H:%M} UTC\nSee more with: "
                             f"python warehouse.py status --env {args.env}")
                say("Alert sent: " + " and ".join(sent) if sent else
                    "No alert was sent: [alerts] is empty in the settings file."
                    if not cfg.get("alerts") else "No alert was sent.")
        if not isinstance(error, (Problem, RuntimeError)):
            traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
