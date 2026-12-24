"""One set of pipeline files for every environment: values come from settings/<env>.toml."""
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tomllib
import uuid
import zipfile

import pytest

import industry as I
import test_more_databases as M
from dwwizard.output import build_bundle
from dwwizard.project import SourceInfo

REST = {"base_url": "https://api-from-project.example.net/v1",
        "auth": {"kind": "oauth2", "client_id": "client-from-project",
                 "token_url": "https://login-from-project.example.net/token", "scope": "read"},
        "endpoints": [], "tables": []}
FROM_PROJECT = ("server-from-project", "database-from-project", "user-from-project",
                "api-from-project", "client-from-project", "login-from-project", "p@ssw0rd")


def mixed(target, kind="sqlserver"):
    """A database, two kinds of files, with the failure alert."""
    p = I.project(I.load("retail")["tables"], target=target)
    p.output.output = "pipeline"
    p.output.failure_alert = True
    p.output.alert_to = "team@example.com"
    p.sources = {"s": SourceInfo(kind="db", connection={
        "kind": kind, "server": "server-from-project", "database": "database-from-project",
        "username": "user-from-project", "password": "p@ssw0rd", "auth": "sql"})}
    p.extracts = {"s": "changes"}
    return p


def files_only(target):
    p = mixed(target)
    p.sources = {"s": SourceInfo(kind="file", files={"stores": {"name": "stores.csv"}})}
    p.extracts = {"s": "full"}
    return p


def rest(target):
    p = mixed(target)
    p.sources = {"s": SourceInfo(kind="rest", rest=REST)}
    return p


def unpack(p, folder: pathlib.Path) -> dict[str, str]:
    data, _ = build_bundle(p)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        out = {n.split("/", 1)[1]: z.read(n).decode() for n in z.namelist()}
    for name, text in out.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return out


def tool(folder, *args, typed=""):
    done = subprocess.run([sys.executable, "warehouse.py", *args], cwd=folder, input=typed,
                          capture_output=True, text=True, env=dict(os.environ))
    return done.returncode, done.stdout + done.stderr


def manifest(folder):
    return json.loads((folder / "deploy/pipeline.json").read_text())["values"]


def made_up(v, env):
    """A value that says which environment and which setting it came from."""
    name, kind = v["name"], v["kind"]
    if kind == "bool":
        return True             # true or false only: nothing to tell environments apart by
    if kind == "int":
        return 1111 if env == "dev" else 2222
    if kind == "guid":
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{env}/{name}"))
    if kind == "url":
        return f"https://{name.replace('_', '-')}.{env}.example.com/"
    if kind == "secret_name":
        return f"secret-{name.replace('_', '-')}-{env}"
    if name == "alert_to":
        return f"{env}-team@example.com"
    return f"{name}--{env}"


def settings(folder, env, skip=(), extra=None):
    sections = {"warehouse": {}, "pipeline": {}, "alerts": {}}
    for v in manifest(folder):
        if v["name"] in skip:
            continue
        value = made_up(v, env)
        sections[v["section"]][v["key"]] = [value] if v["name"] == "alert_to" else value
    sections["pipeline"].update(extra or {})
    text = "".join(f"[{s}]\n" + "".join(f"{k} = {json.dumps(x)}\n" for k, x in d.items())
                   for s, d in sections.items())
    (folder / "settings").mkdir(exist_ok=True)
    (folder / "settings" / f"{env}.toml").write_text(text, encoding="utf-8")


def built(folder, root):
    return {p.relative_to(folder / root).as_posix(): json.loads(p.read_text(encoding="utf-8"))
            for p in sorted((folder / root).rglob("*")) if p.is_file()}


def leaves(node, at=""):
    if isinstance(node, dict):
        for k, x in node.items():
            yield from leaves(x, f"{at}/{k}")
    elif isinstance(node, list):
        for i, x in enumerate(node):
            yield from leaves(x, f"{at}/{i}")
    else:
        yield at, node


def as_test(value, plan):
    """What a dev leaf has to be in test: the same text with each dev value swapped."""
    pairs = []
    for v in plan:
        a, b = made_up(v, "dev"), made_up(v, "test")
        if v["kind"] in ("bool", "int"):
            if v["kind"] == "int" and value == a and type(value) is int:
                return b
            continue
        pairs.append((a, b))
        if v["name"] == "key_vault":
            pairs.append((a.rstrip("/"), b.rstrip("/")))
    if isinstance(value, str):
        for a, b in sorted(pairs, key=lambda x: -len(x[0])):
            value = value.replace(a, b)
    return value


def only_values_differ(dev: dict, test: dict, plan):
    assert dev.keys() == test.keys()
    for name in dev:
        a, b = dict(leaves(dev[name])), dict(leaves(test[name]))
        assert a.keys() == b.keys(), name
        for at in a:
            assert as_test(a[at], plan) == b[at], (name, at, a[at], b[at])


CASES = [("sqlserver", lambda t: mixed(t)), ("postgres", lambda t: mixed(t, "postgres")),
         ("mysql", lambda t: mixed(t, "mysql")), ("files", files_only),
         ("snowflake", lambda t: M.warehouse_project("snowflake", "snowflake", target=t)),
         ("rest", rest)]


@pytest.mark.parametrize("target", ["tsql", "fabric", "spark"])
@pytest.mark.parametrize("name, make", CASES, ids=[c[0] for c in CASES])
def test_no_value_of_one_environment_is_generated(tmp_path, target, name, make):
    files = unpack(make(target), tmp_path)
    pipeline = {k: v for k, v in files.items() if k.startswith("pipeline/")}
    assert pipeline
    for path, text in pipeline.items():
        for bad in (*FROM_PROJECT, "REPLACE:", "REPLACE_", "WORKSPACE_ID", "CONNECTION_ID_OF",
                    "LAKEHOUSE_ID", "WAREHOUSE_ID", "NOTEBOOK_ID_OF", "host1", "db1"):
            assert bad not in text, (path, bad)
    plan = manifest(tmp_path)
    example = tomllib.loads(files["settings/example.toml"])
    for v in plan:                  # the example names every value that has to be filled in
        if v["section"] == "pipeline" and "default" not in v:
            assert example["pipeline"][v["key"]] == ""


@pytest.mark.parametrize("target", ["tsql", "fabric", "spark"])
@pytest.mark.parametrize("name, make", CASES, ids=[c[0] for c in CASES])
def test_two_environments_differ_only_in_their_values(tmp_path, target, name, make):
    unpack(make(target), tmp_path)
    plan = manifest(tmp_path)
    for env in ("dev", "test"):
        settings(tmp_path, env)
    if target == "tsql":
        for env in ("dev", "test"):
            code, said = tool(tmp_path, "pipeline", "--env", env)
            assert code == 0, said
            assert f"--parameters @build/{env}/adf/parameters.json" in said
        dev, test = built(tmp_path, "build/dev/adf"), built(tmp_path, "build/test/adf")
        assert dev["template.json"] == test["template.json"]    # same file everywhere
        only_values_differ(dev, test, plan)
        everything = json.dumps(dev)
        assert "{{" not in everything and "--test" not in everything
        for v in plan:              # each value reached the files
            if v["name"] not in ("integration_runtime", "resource_group"):
                assert str(made_up(v, "dev")).rstrip("/") in everything \
                    or v["kind"] in ("bool", "int"), v["name"]
        check_arm(dev)
    else:
        code, said = tool(tmp_path, "pipeline", "--env", "test", "--library")
        assert code == 0 and "make 'test' the active value set" in said, said
        both = built(tmp_path, "build/fabric")
        code, said = tool(tmp_path, "pipeline", "--env", "dev", "--library")
        assert code == 0 and built(tmp_path, "build/fabric") == both, said
        check_library(both, plan, ["dev", "test"])
        text = json.dumps({k: v for k, v in both.items() if "VariableLibrary" not in k})
        assert "--dev" not in text and not any(str(made_up(v, "dev")) in text for v in plan
                                               if v["kind"] in ("guid", "url", "text"))
        for env in ("dev", "test"):
            code, said = tool(tmp_path, "pipeline", "--env", env)
            assert code == 0, said
        dev, test = built(tmp_path, "build/dev/fabric"), built(tmp_path, "build/test/fabric")
        assert "libraryVariables" not in json.dumps(dev)
        only_values_differ(dev, test, plan)


def arm_value(node, params):
    """Just enough of ARM's expressions to read the template back."""
    if isinstance(node, list):
        return [arm_value(x, params) for x in node]
    if isinstance(node, dict):
        return {k: y for k, x in node.items() if (y := arm_value(x, params)) is not None}
    if not isinstance(node, str) or not (node.startswith("[") and node.endswith("]")):
        return node
    if node.startswith("[["):
        return node[1:]
    if m := re.fullmatch(r"\[parameters\('(\w+)'\)\]", node):
        return params[m[1]]
    if node.startswith("[concat("):
        parts = re.findall(r"parameters\('(\w+)'\)|'((?:[^']|'')*)'", node[8:-2])
        return "".join(str(params[n]) if n else lit.replace("''", "'") for n, lit in parts)
    m = re.match(r"\[if\(empty\(parameters\('(\w+)'\)\), json\('null'\), createObject", node)
    assert m, node
    return {"referenceName": params[m[1]], "type": "IntegrationRuntimeReference"} \
        if params[m[1]] else None


def check_arm(build):
    template, params = build["template.json"], build["parameters.json"]["parameters"]
    assert set(template["parameters"]) == set(params)
    used = set(re.findall(r"parameters\('(\w+)'\)", json.dumps(template["resources"])))
    assert used == set(params)
    values = {k: x["value"] for k, x in params.items()}
    have = {}
    for r in template["resources"]:
        name = re.search(r"'/([\w.-]+)'\)\]$", r["name"])[1]
        have[(r["type"].rsplit("/", 1)[1], name)] = r
    for (kind, name), r in have.items():    # the template says what the factory files say
        folder = {"linkedServices": "linkedService", "datasets": "dataset",
                  "pipelines": "pipeline", "triggers": "trigger"}[kind]
        same = build[f"factory/{folder}/{name}.json"]["properties"]
        assert arm_value(r["properties"], values) == same, name
        for dep in r["dependsOn"]:
            k, n = re.search(r"factories/(\w+)', parameters\('factoryName'\), '([\w.-]+)'", dep).groups()
            assert (k, n) in have, dep
    assert len(have) == sum(k.startswith("factory/") for k in build)


def check_library(build, plan, envs):
    body = build["pl_load_warehouse.DataPipeline/pipeline-content.json"]["properties"]
    text = json.dumps(body)
    used = set(re.findall(r"libraryVariables\.(\w+)", text))
    assert used == set(body["libraryVariables"]) == {v["name"] for v in plan}
    assert {x["libraryName"] for x in body["libraryVariables"].values()} == {"vl_warehouse"}
    library = {k.split("/", 1)[1]: v for k, v in build.items() if "VariableLibrary/" in k}
    assert {v["name"] for v in library["variables.json"]["variables"]} == used
    assert library["settings.json"]["valueSetsOrder"] == envs
    assert library[".platform"]["metadata"]["type"] == "VariableLibrary"
    sets = [library[f"valueSets/{env}.json"] for env in envs]
    for env, got in zip(envs, sets):
        assert got["name"] == env
        assert {o["name"] for o in got["variableOverrides"]} == used
        for o in got["variableOverrides"]:
            v = next(v for v in plan if v["name"] == o["name"])
            assert o["value"] == str(made_up(v, env))
    defaults = {v["name"]: v["value"] for v in library["variables.json"]["variables"]}
    assert defaults == {o["name"]: o["value"] for o in sets[0]["variableOverrides"]}


@pytest.mark.parametrize("target", ["tsql", "fabric"])
def test_missing_values_stop_with_the_whole_list(tmp_path, target):
    unpack(mixed(target), tmp_path)
    code, said = tool(tmp_path, "pipeline", "--env", "dev")
    assert code == 1 and "setup --env dev" in said
    (tmp_path / "settings/dev.toml").write_text('[warehouse]\nserver = "REPLACE"\n')
    code, said = tool(tmp_path, "pipeline", "--env", "dev")
    assert code == 1 and "Nothing was written" in said
    for v in manifest(tmp_path):
        assert (f'{v["key"]} = ""' in said) is ("default" not in v), v["name"]
    assert not (tmp_path / "build").exists()
    one = next(v for v in manifest(tmp_path) if "default" not in v and v["section"] == "pipeline")
    settings(tmp_path, "dev", skip=(one["name"],))
    code, said = tool(tmp_path, "pipeline", "--env", "dev")
    assert code == 1 and "1 value(s)" in said and one["key"] in said, said


def test_fabric_leaves_out_an_unfinished_environment(tmp_path):
    unpack(mixed("fabric"), tmp_path)
    settings(tmp_path, "dev")
    (tmp_path / "settings/prod.toml").write_text("[pipeline]\n")
    code, said = tool(tmp_path, "pipeline", "--env", "dev", "--library")
    assert code == 0 and "Not in them yet: prod" in said and "Git repository" in said, said
    assert not (tmp_path / "build/fabric/vl_warehouse.VariableLibrary/valueSets/prod.json").exists()
    (tmp_path / "settings/dev.toml").write_text("[pipeline]\n")
    code, said = tool(tmp_path, "pipeline", "--env", "prod")
    assert code == 1 and "settings/prod.toml" in said


@pytest.mark.parametrize("target", ["tsql", "fabric"])
@pytest.mark.parametrize("bad", ["Server=x;Password=hunter2", "https://me:hunter2@host/",
                                 "https://h/c?sv=1&sig=hunter2"])
def test_a_secret_in_the_settings_is_refused(tmp_path, target, bad):
    unpack(mixed(target), tmp_path)
    v = next(v for v in manifest(tmp_path) if v["section"] == "pipeline" and v["kind"] != "bool"
             and "default" not in v)
    settings(tmp_path, "dev", extra={v["key"]: bad})
    code, said = tool(tmp_path, "pipeline", "--env", "dev")
    assert code == 1 and "secret" in said or "after a ?" in said, said
    assert not (tmp_path / "build").exists()


def test_adf_secrets_are_key_vault_references(tmp_path):
    files = unpack(mixed("tsql"), tmp_path)
    assert "SecureString" not in "".join(files[k] for k in files if k.startswith("pipeline/"))
    settings(tmp_path, "dev", extra={"src_s_password_secret": "Sup3r$ecret!"})
    code, said = tool(tmp_path, "pipeline", "--env", "dev")
    assert code == 1 and "NAME of the Key Vault secret" in said
    settings(tmp_path, "dev")
    assert tool(tmp_path, "pipeline", "--env", "dev")[0] == 0
    build = built(tmp_path, "build/dev/adf")
    password = build["factory/linkedService/ls_src_s.json"]["properties"]["typeProperties"]["password"]
    assert password["type"] == "AzureKeyVaultSecret"
    assert password["secretName"] == "secret-src-s-password-secret-dev"
    vault = build["factory/linkedService/ls_keyvault.json"]["properties"]["typeProperties"]
    assert vault["baseUrl"] == "https://key-vault.dev.example.com/"
    body = build["factory/pipeline/pl_load_warehouse.json"]["properties"]
    acts = {a["name"]: a for a in body["activities"]}
    look = acts["Get alert address"]
    assert look["policy"]["secureOutput"] and look["typeProperties"]["url"] == \
        "https://key-vault.dev.example.com/secrets/secret-alert-secret-dev?api-version=7.5"
    assert acts["Tell the team"]["dependsOn"][0]["activity"] == "Get alert address"
    assert "alert_url" not in body.get("parameters", {})
    assert '"to": "dev-team@example.com"' in acts["Tell the team"]["typeProperties"]["body"]["value"]
    escaped = json.dumps(build["template.json"])
    assert "[[gold].[load_all]" in escaped


def test_integration_runtime_only_where_named(tmp_path):
    unpack(mixed("tsql"), tmp_path)
    settings(tmp_path, "dev")
    settings(tmp_path, "test", extra={"src_s_integration_runtime": ""})
    for env in ("dev", "test"):
        assert tool(tmp_path, "pipeline", "--env", env)[0] == 0
    path = "factory/linkedService/ls_src_s.json"
    dev, test = built(tmp_path, "build/dev/adf"), built(tmp_path, "build/test/adf")
    assert dev[path]["properties"]["connectVia"]["referenceName"] == "src_s_integration_runtime--dev"
    assert "connectVia" not in test[path]["properties"]
    assert dev["template.json"] == test["template.json"]
    check_arm(test)


def test_setup_asks_and_the_answers_are_enough(tmp_path):
    unpack(mixed("tsql"), tmp_path)
    asked = [v for v in manifest(tmp_path) if v["section"] == "pipeline" and "default" not in v]
    answers = ["", "wh.example.net", "dw", "", "", "", ""]
    answers += [str(made_up(v, "test")) for v in asked]
    code, said = tool(tmp_path, "setup", "--env", "test", typed="\n".join(answers) + "\n")
    assert code == 0, said
    code, said = tool(tmp_path, "pipeline", "--env", "test")
    assert code == 0, said
    assert "wh.example.net" in (tmp_path / "build/test/adf/parameters.json").read_text()


def test_lakehouse_has_only_setup_and_pipeline(tmp_path):
    unpack(mixed("spark"), tmp_path)
    code, said = tool(tmp_path, "load", "--env", "dev")
    assert code == 1 and "setup and pipeline" in said
    asked = [v for v in manifest(tmp_path) if v["section"] == "pipeline" and "default" not in v]
    answers = ["", "", ""] + [str(made_up(v, "dev")) for v in asked]
    code, said = tool(tmp_path, "setup", "--env", "dev", typed="\n".join(answers) + "\n")
    assert code == 0 and "warehouse.py pipeline --env dev" in said, said
    code, said = tool(tmp_path, "pipeline", "--env", "dev")
    assert code == 0, said


def test_readme_gives_the_new_steps(tmp_path):
    for target in ("tsql", "fabric", "spark"):
        readme = unpack(mixed(target), tmp_path / target)["README.md"]
        assert "warehouse.py pipeline --env dev" in readme
        assert "Replace these values" not in readme and "alert_url" not in readme
