"""Personal data, encryption, roles and row access.

Three things happen here:

1. `find` flags source columns that may hold personal data (by name, type and, when the browser
   has sample rows, by the shape of the values). Values are never returned or sent anywhere.
2. `without_removed` takes the columns you chose to remove out of the project, so nothing built
   from it ever sees them. `protect` marks the columns that are stored encrypted.
3. `files` writes the T-SQL for masks, roles, row filters and encryption.

Facts about each product were checked on Microsoft Learn: dynamic data masking with UNMASK on a
column (Fabric Warehouse; SQL Server 2022 and later), CREATE ROLE and security policies
(both), ENCRYPTBYKEY and certificates (not Fabric Warehouse).
"""
from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass
from typing import Optional

from .project import ColumnPrivacy, Project

SCRIPT = "sql/10_security.sql"
SECRETS_SCRIPT = "sql/01b_secrets.sql"
LOADER = "dw_loader"            # the account that runs the loads: never masked, never filtered
ROLE_PREFIX = "dwr_"            # access roles the wizard owns (and may drop)

# ---------------------------------------------------------------- finding personal data
KINDS = {
    "person_name": "name of a person", "email": "email address", "phone": "phone number",
    "address": "street address", "postal_code": "postal code", "birth_date": "birth date",
    "national_id": "national ID or SSN", "driver_license": "driver license",
    "bank_card": "bank or card number", "ip_address": "IP address", "geo": "geo location",
    "health": "health", "gender": "gender", "sensitive": "sensitive personal fact",
    "salary": "pay or salary", "password": "password or secret",
}
PERSON_TABLE = {"person", "persons", "people", "employee", "employees", "emp", "contact",
                "contacts", "user", "users", "driver", "drivers", "patient", "patients",
                "passenger", "passengers", "member", "members", "student", "students", "staff",
                "applicant", "applicants", "guest", "guests", "subscriber", "subscribers",
                "consultant", "salesperson", "cashier", "tenant", "rider"}
MAYBE_PERSON_TABLE = {"customer", "customers", "client", "clients", "account", "accounts",
                      "lead", "leads", "buyer", "buyers"}
THING_TABLE = {"product", "products", "item", "items", "file", "files", "warehouse",
               "warehouses", "location", "locations", "carrier", "carriers", "vendor",
               "vendors", "supplier", "suppliers", "company", "companies", "store", "stores",
               "facility", "facilities", "site", "sites"}
# A column that says something about the value, not the value itself.
NOT_THE_VALUE = {"flag", "flg", "ind", "count", "cnt", "type", "status", "sent", "verified",
                 "enabled", "preference", "optin", "opt", "format", "length", "id", "key", "sk",
                 "seq", "bounced", "confirmed", "template", "subject"}


def words(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", spaced)
    return [w for w in re.split(r"[^a-z]+", spaced.lower()) if w]


def table_key(t) -> str:
    return f"{t.source}.{t.schema_name}.{t.name}".lower()


def _by_name(column: str, table: str, type_: str) -> Optional[tuple[str, str, str]]:
    """(kind, confidence, reason) from the column name and type, or None."""
    w = words(column)
    s, j = set(w), "".join(w)
    tw = set(words(table))
    base = re.sub(r"\(.*", "", type_.lower()).strip()
    text = "char" in base or base in ("text", "ntext", "string", "")
    number = any(x in base for x in ("int", "dec", "num", "money", "float", "real", "double"))
    temporal = "date" in base or "time" in base
    if base in ("bit", "boolean", "bool") or (w and w[0] in ("is", "has", "num", "nbr_of")):
        return None
    person = "likely" if tw & PERSON_TABLE else "maybe" if tw & MAYBE_PERSON_TABLE else ""

    def hit(kind, conf, why):
        return kind, conf, why

    ids = s & {"ssn", "nino", "itin", "passport"} or j in ("socialsecuritynumber", "nationalid",
                                                           "nationalidnumber", "sinnumber",
                                                           "socialsecurity") \
        or {"social", "security"} <= s or {"national", "id"} <= s or {"national", "insurance"} <= s
    if ids:
        return hit("national_id", "likely", "the name says it is a government ID")
    if ({"license", "licence"} & s and s & {"driver", "drivers", "driving", "dl"}) \
            or j in ("dlnumber", "dlnum", "driverlicense"):
        return hit("driver_license", "likely", "the name says driver license")
    if {"license", "licence"} & s and s & {"plate"}:
        return hit("driver_license", "maybe", "a licence plate can point to a person")
    if s & {"iban", "cvv", "cvc"} or {"credit", "card"} <= s or {"card", "number"} <= s \
            or {"bank", "account"} <= s or j in ("creditcard", "cardnumber", "bankaccount"):
        return hit("bank_card", "likely", "the name says bank or card number")
    if s & {"routing", "swift"} or (s & {"account", "acct"} and s & {"number", "num", "no"}):
        return hit("bank_card", "maybe", "it may be a bank account number")
    if {"tax", "id"} <= s or j in ("taxid", "tin"):
        return hit("national_id", "maybe", "a tax ID can belong to a person or a company")
    if s & {"password", "passwd", "pwd", "secret", "pin"}:
        return hit("password", "likely", "the name says password or secret")
    if (s & {"dob", "birthdate", "birthday", "birth"}) and not s & {"place", "country", "city"}:
        return hit("birth_date", "likely", "the name says birth date")
    if (s & NOT_THE_VALUE and "blood" not in s) or (temporal and w and w[-1] in ("date", "dt", "at", "on", "ts")):
        return None
    if s & {"email", "emails"} or j.endswith(("emailaddress", "email")) or {"e", "mail"} <= s:
        return hit("email", "likely", "the name says email") if text else None
    if s & {"ip"} or j in ("ipaddress", "ipaddr"):
        return hit("ip_address", "likely", "the name says IP address") if text else None
    if (s & {"phone", "telephone", "mobile", "cellphone"} or j.endswith(("phone", "phonenumber"))
            or ("cell" in s and s & {"number", "no"})) and not s & {"model", "plan", "app"}:
        return hit("phone", "likely", "the name says phone") if text or number else None
    if "fax" in s:
        return hit("phone", "maybe", "fax numbers are often company numbers")
    if s & {"salary", "salaries", "wage", "wages", "compensation", "payrate"} \
            or {"pay", "rate"} <= s:
        return hit("salary", "likely", "the name says pay")
    if "income" in s and (person or s & {"household", "annual"}):
        return hit("salary", "maybe", "it may be a person's income")
    if s & {"diagnosis", "medical", "disability", "allergy", "allergies", "medication",
            "prescription", "health"} or {"blood", "type"} <= s or j == "bloodtype":
        if "health" in s and s & {"check", "score"}:
            return None
        return hit("health", "likely" if person else "maybe", "it may describe someone's health")
    if s & {"gender"} or (w == ["sex"]):
        return hit("gender", "likely", "the name says gender")
    if s & {"ethnicity", "religion", "nationality", "marital", "veteran"} \
            or ("race" in s and person):
        return hit("sensitive", "likely" if person else "maybe", "a sensitive personal fact")
    # ---- names
    if j in ("firstname", "lastname", "middlename", "surname", "fullname", "maidenname",
             "givenname", "familyname", "nickname", "preferredname", "fname", "lname") or \
            s & {"surname"} or (s & {"first", "last", "middle", "full", "given", "maiden"}
                                and "name" in s and not tw & THING_TABLE):
        return hit("person_name", "likely", "the name says a person's name") if text else None
    if "name" in s or j.endswith("name"):
        if not text:
            return None
        who = s | set(w)
        if who & {"employee", "driver", "patient", "passenger", "student", "person",
                  "contact", "member", "guest", "applicant", "salesperson", "cashier", "rider",
                  "emp", "salesrep", "rep", "manager", "owner", "user"} and "user" + "name" != j:
            return hit("person_name", "likely", "the name of a person")
        if who & {"customer", "client", "cust", "consignee", "shipper", "account", "billto",
                  "shipto", "bill", "ship", "buyer", "recipient"}:
            return hit("person_name", "maybe", "may be a person, or a company")
        if j in ("username", "loginname"):
            return hit("person_name", "maybe", "a user name often names a person")
        if len(w) == 1 and tw & PERSON_TABLE:
            return hit("person_name", "likely", "the name column of a table of people")
        if len(w) == 1 and tw & MAYBE_PERSON_TABLE:
            return hit("person_name", "maybe", "may be a person, or a company")
        return None
    # ---- addresses and places
    if (s & {"address", "addr", "street"} or j.endswith(("address", "addressline"))
            or re.search(r"address(line)?\d?$", j)) and not s & {"mac", "web", "url"}:
        if not text:
            return None
        return hit("address", "maybe" if tw & THING_TABLE else "likely",
                   "a business address is often public" if tw & THING_TABLE
                   else "the name says address")
    if s & {"zip", "zipcode", "postcode", "postal"} or j.endswith(("zipcode", "postalcode")):
        return hit("postal_code", "likely" if tw & PERSON_TABLE else "maybe",
                   "a postal code narrows down where someone lives")
    if s & {"latitude", "longitude", "lat", "lng", "lon", "geolocation", "gps"} \
            or {"geo", "location"} <= s:
        if tw & THING_TABLE:
            return None
        return hit("geo", "likely" if tw & PERSON_TABLE else "maybe",
                   "an exact position can point to a person")
    return None


def _luhn(digits: str) -> bool:
    total = 0
    for i, c in enumerate(reversed(digits)):
        n = int(c) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _is_card(v: str) -> bool:
    d = re.sub(r"[ -]", "", v)
    return bool(re.fullmatch(r"\d{13,19}", d)) and d[0] in "3456" and _luhn(d)


PATTERNS = [
    ("email", lambda v: bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", v))),
    ("national_id", lambda v: bool(re.fullmatch(r"(?!000|666|9)\d{3}-(?!00)\d\d-(?!0000)\d{4}", v))),
    ("bank_card", _is_card),
    ("ip_address", lambda v: bool(re.fullmatch(
        r"((25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(25[0-5]|2[0-4]\d|1?\d?\d)", v))),
    ("phone", lambda v: bool(re.fullmatch(r"\+?[\d\s().-]{10,20}", v))
        and 10 <= len(re.sub(r"\D", "", v)) <= 15
        and bool(re.search(r"^\+|^\(|\d{3}[\s.-]\d{3}[\s.-]\d{4}$", v))),
]


def _by_values(values: list) -> Optional[str]:
    """The kind most sample values look like. Only the kind leaves this function."""
    got = [str(v).strip() for v in values if v is not None and str(v).strip()][:200]
    if len(got) < 2:
        return None
    for kind, test in PATTERNS:
        if sum(1 for v in got if test(v)) >= 0.6 * len(got):
            return kind
    return None


def _rows(samples: Optional[dict], key: str, column: str) -> list:
    sample = (samples or {}).get(key)
    if sample is None:
        return []
    columns = getattr(sample, "columns", None)
    rows = getattr(sample, "rows", None)
    if columns is None:
        columns, rows = sample.get("columns", []), sample.get("rows", [])
    i = next((n for n, c in enumerate(columns) if c.lower() == column.lower()), None)
    return [] if i is None else [r[i] for r in rows if i < len(r)]


def find(p: Project, samples: Optional[dict] = None) -> list[dict]:
    """Source columns that may hold personal data: table, column, kind, confidence, reason."""
    out = []
    for t in p.schema_.tables:
        key = table_key(t)
        for c in t.columns:
            named = _by_name(c.name, t.name, c.source_type or c.data_type)
            seen = _by_values(_rows(samples, key, c.name))
            if named is None and seen is None:
                continue
            if seen and (named is None or named[0] != seen):
                kind, conf, why = seen, "likely", "the sample values look like " + KINDS[seen]
            else:
                kind, conf, why = named
                if seen:
                    conf, why = "likely", why + ", and the sample values look like it"
            out.append({"table": key, "column": c.name, "type": c.data_type, "kind": kind,
                        "confidence": conf, "reason": why})
    return out


# ---------------------------------------------------------------- what stands in the way
def _suggestions(p: Project) -> dict:
    return {s.key: s for s in (p.suggestions.tables if p.suggestions else [])}


def _kind_of(p: Project, key: str, sugg: dict) -> str:
    kind = p.kind_overrides.get(key) or (sugg[key].kind if key in sugg else "unknown")
    return getattr(kind, "value", str(kind))


def blockers(p: Project) -> dict[tuple[str, str], dict[str, str]]:
    """{(table, column): {"remove": why not, "encrypt": why not}} (only the reasons there are)."""
    out: dict[tuple[str, str], dict[str, str]] = {}
    sugg = _suggestions(p)

    def block(key: str, column: Optional[str], why: str, *what: str) -> None:
        if column:
            for x in what or ("remove", "encrypt"):
                out.setdefault((key, column), {}).setdefault(x, why)

    by_name: dict[str, list] = {}
    for t in p.schema_.tables:
        by_name.setdefault(t.name.lower(), []).append(t)
        by_name.setdefault(f"{t.schema_name}.{t.name}".lower(), []).append(t)
    for t in p.schema_.tables:
        k = table_key(t)
        s = sugg.get(k)
        for c in t.columns:
            if c.is_primary_key:
                block(k, c.name, "it is part of the table's key")
            if c.foreign_key:
                block(k, c.name, f"it links to {c.foreign_key.ref_table}")
                for other in by_name.get(c.foreign_key.ref_table.lower(), []):
                    block(table_key(other), c.foreign_key.ref_column, f"{t.name} links to it")
        if not s:
            continue
        for n in s.natural_key:
            block(k, n, "it is the key that tells rows apart")
        for n in s.grain:
            block(k, n, "it is part of what one row means (the grain)")
        for dl in s.dimension_links:
            block(k, dl.column, "it links to a dimension")
            if dl.dimension_key:
                block(dl.dimension_key, dl.dim_column, f"{t.name} links to it")
        temporal = {c.name for c in t.columns
                    if "date" in c.data_type.lower() or "time" in c.data_type.lower()}
        if _kind_of(p, k, sugg) in ("fact", "bridge"):
            for n in temporal:
                block(k, n, "reports use it as a date", "encrypt")
        for n in s.measures:
            block(k, n, "reports add it up, and encrypted values cannot be added", "encrypt")
    for h in (p.suggestions.header_lines if p.suggestions else []):
        block(h.line, h.line_column, "it links lines to their header")
        block(h.header, h.header_column, "it links lines to their header")
    for r in p.rules:
        used = [r.column, *r.columns, r.left.column if r.left else None,
                r.right.column if r.right else None]
        for n in used:
            if r.enabled:
                block(r.table, n, "a business rule uses it (step 4b)", "remove")
                if r.kind != "filter":
                    block(r.table, n, "a business rule uses it (step 4b)", "encrypt")
    for g in p.shared:
        for m in g.members if g.on else []:
            for n in m.match:
                block(m.table.lower(), n, "it recognizes the same record in another source "
                      "(step 2)", "remove")
    for k, f in p.facts.items():
        block(k, f.asof_column, "history lookups use it as the date")
        block(k, f.bridge_group, "bridge weights are grouped by it")
    for k, choice in p.scd.items():
        block(k, choice.effective_column, "history is dated by it")
    for k, n in p.latest_columns.items():
        block(k, n, "it says which copy of a row is newest", "encrypt")
    for t in p.schema_.tables:
        for c in t.columns:
            base = c.data_type.lower().split("(")[0]
            if base in ("bit", "boolean", "binary", "varbinary", "image"):
                block(table_key(t), c.name, "this type is not encrypted", "encrypt")
            size = re.search(r"char\w*\((\d+|max)\)", c.data_type.lower())
            if size and (size[1] == "max" or int(size[1]) > 3900):
                block(table_key(t), c.name, "the values can be too long to encrypt", "encrypt")
    return out


# ---------------------------------------------------------------- the choices
@dataclass
class Choice:
    how: str                    # remove | mask | encrypt
    roles: list[str]            # role IDs that see the real value
    kind: str
    blocked: str = ""           # why it is not what was asked for


def decisions(p: Project) -> dict[tuple[str, str], Choice]:
    """What happens to each column that has a choice. Blockers and the target are applied."""
    have = {(table_key(t), c.name) for t in p.schema_.tables for c in t.columns}
    mine = [c for c in p.security.columns
            if c.action in ("remove", "keep") and (c.table.lower(), c.column) in have]
    if not mine:
        return {}
    stop = blockers(p)
    detected = {(f["table"], f["column"]): f["kind"] for f in find(p)}
    mine = [c.model_copy(update={"kind": c.kind or detected.get((c.table.lower(), c.column), "")})
            for c in mine]
    out = {}
    for c in mine:
        key = (c.table.lower(), c.column)
        no = stop.get(key, {})
        if c.action == "remove":
            out[key] = Choice("mask", [], c.kind, f"not removed: {no['remove']}") \
                if "remove" in no else Choice("remove", [], c.kind)
        elif c.encrypt and p.target == "tsql" and "encrypt" not in no:
            out[key] = Choice("encrypt", c.roles, c.kind)
        else:
            why = ""
            if c.encrypt:
                why = f"not encrypted: {no['encrypt']}" if "encrypt" in no else \
                    "not encrypted: only SQL Server can do it here"
            out[key] = Choice("mask", c.roles, c.kind, why)
    return out


def removed(p: Project) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for (k, col), choice in decisions(p).items():
        if choice.how == "remove":
            out.setdefault(k, set()).add(col)
    return out


def without_removed(p: Project) -> Project:
    """A copy of the project that has never heard of the removed columns. Safe to call twice."""
    gone = removed(p)
    if not gone:
        return p
    q = p.model_copy(deep=True)
    for t in q.schema_.tables:
        cols = gone.get(table_key(t))
        if cols:
            t.columns = [c for c in t.columns if c.name not in cols]
    for s in (q.suggestions.tables if q.suggestions else []):
        cols = gone.get(s.key, set())
        if not cols:
            continue
        for attr in ("measures", "degenerate_dims", "natural_key", "grain", "scd_tracked"):
            setattr(s, attr, [x for x in getattr(s, attr) if x not in cols])
        s.measure_additivity = {k: v for k, v in (s.measure_additivity or {}).items()
                                if k not in cols}
    for h in (q.suggestions.header_lines if q.suggestions else []):
        h.header_measures = [x for x in h.header_measures if x not in gone.get(h.header, set())]
    for k, cols in gone.items():
        if k in q.scd:
            q.scd[k].tracked = [x for x in q.scd[k].tracked if x not in cols]
            q.scd[k].mini = [x for x in q.scd[k].mini if x not in cols]
        if q.latest_columns.get(k) in cols:
            del q.latest_columns[k]
    if q.naming:
        for name, table in q.naming.tables.items():
            cols = gone.get(name.lower(), set())
            table.columns = {k: v for k, v in table.columns.items() if k not in cols}
        q.naming.collisions = [c for c in q.naming.collisions
                               if not set(c.get("columns", [])) &
                               gone.get(str(c.get("table", "")).lower(), set())]
    return q


def strip_samples(gone: dict[str, set[str]], samples: dict) -> dict:
    """Sample rows without the removed columns, so no report ever names or holds them."""
    out = dict(samples)
    for key, cols in gone.items():
        t = out.get(key)
        if t is None:
            continue
        low = {c.lower() for c in cols}
        keep = [i for i, c in enumerate(t.columns) if c.lower() not in low]
        out[key] = t.model_copy(update={
            "columns": [t.columns[i] for i in keep],
            "rows": [[r[i] for i in keep if i < len(r)] for r in t.rows]})
    return out


def protect(d, full: Project) -> None:
    """Called at the end of build_design with the project as the user has it."""
    from .design import CType
    d.removed = removed(full)
    chosen = decisions(full)
    for (k, col), c in chosen.items():
        if c.blocked:
            d.warnings.append(f"{k}.{col}: {c.blocked}; it is kept and hidden instead")
    if d.removed:
        n = sum(len(v) for v in d.removed.values())
        d.warnings.append(f"{n} personal data column(s) left out; see security/README.md")
    secret = {key for key, c in chosen.items() if c.how == "encrypt"}
    if not secret:
        return
    where = silver_origins(d, full)
    for s in d.shared:          # one encrypted source: the others may not fill it in the clear
        for c in s.columns:
            if where[(s.name, c.name)] & secret:
                secret |= where[(s.name, c.name)]
                c.expr, c.expr_of, c.ctype = None, None, CType("varchar", length=64)
                s.plain[c.name] = c.ctype
                d.hidden.add(f"silver.{s.name}.{c.name}")
    for s in d.silver:
        for c in s.columns:
            hits = where.get((s.name, c.name), set()) & secret
            if not hits:
                continue
            if not c.fold:                  # a folded column copies an already hidden one
                d.secrets.append((s.key, c.name, c.ctype))
                c.secret, c.expr, c.expr_of = True, None, None
            c.ctype = CType("varchar", length=64)
            d.hidden.add(f"silver.{s.name}.{c.name}")
    origins = gold_origins(d, full)
    for g in d.gold:
        for c in g.columns:
            if origins.get((g.name, c.name), set()) & secret:
                c.ctype = CType("varchar", length=64)
                d.hidden.add(f"gold.{g.name}.{c.name}")


def drop_checks(checks: list, d, full: Project) -> list:
    """Checks that name a removed column go quietly. An encrypted column holds a code, so only
    'is filled' and 'is unique' still mean something."""
    if d.removed:
        from .design import build_design
        before = full.model_copy(deep=True)
        for c in before.security.columns:
            if c.action == "remove":
                c.action = "undecided"
        was = build_design(before)
        had = {f"{layer}.{t.name}.{c.name}" for layer, ts in (("silver", was.views),
               ("gold", was.gold)) for t in ts for c in t.columns}
        have = {f"{layer}.{t.name}.{c.name}" for layer, ts in (("silver", d.views),
                ("gold", d.gold)) for t in ts for c in t.columns}
        gone = had - have
        checks = [c for c in checks if not any(
            f"{c.table}.{x}" in gone for x in c.columns)
            and f"{c.ref_table}.{c.ref_column}" not in gone]
    return [c for c in checks if c.kind in ("not_null", "unique", "relationship")
            or not any(f"{c.table}.{x}" in d.hidden for x in c.columns)]


# ---------------------------------------------------------------- where values end up
def silver_origins(d, p: Project) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """{(silver view, column): the source columns (table key, column) its values come from}."""
    out: dict[tuple[str, str], set] = {}
    views = {s.name: s for s in d.silver}

    def of(s, c) -> set:
        if c.fold:
            alias, column = c.fold
            view = next((v for a, v, _, _ in s.folds if a == alias), None)
            other = views.get(view)
            col = other.col(column) if other else None
            return of(other, col) if col else set()
        if c.bronze:
            return {(s.key, c.bronze)}
        if c.expr_of:
            return {(s.key, c.expr_of)}
        got = set()
        for r in p.rules:
            if r.id == c.rule_id and r.table == s.key:
                got |= {(s.key, x) for x in [r.column, *r.columns,
                                             r.left.column if r.left else None,
                                             r.right.column if r.right else None] if x}
        return got

    for s in d.silver:
        for c in s.columns:
            out[(s.name, c.name)] = of(s, c)
    for s in d.shared:          # the match ID is a number when it would show personal data
        for c in s.columns:
            base = c.name if any(c.name in m.picks for m in s.members) else next(
                (x.name for x in s.columns if x.bronze and x.bronze == c.expr_of), c.name)
            out[(s.name, c.name)] = set() if base == s.natural_key[0] else set().union(*[
                out.get((m.view, m.picks[base]), set()) for m in s.members if base in m.picks])
    return out


def gold_origins(d, p: Project) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """The same for gold, including history tables."""
    from .sqlgen import history_columns
    silver = silver_origins(d, p)
    out: dict[tuple[str, str], set] = {}
    for g in d.gold:
        views = {"s": g.silver} | {j.alias: j.silver for j in g.joins}
        for c in g.columns:
            got: set = set()
            if c.role == "date_key" and c.name in g.date_src:
                alias, col = g.date_src[c.name]
                got = silver.get((views.get(alias), col), set())
            elif c.name in g.allocated:
                got = silver.get((views.get("h"), g.allocated[c.name]), set())
            elif c.src == "l":
                join = next((j for j in g.joins if j.alias == "l"), None)
                col = next((a for a, b in join.sums if b == c.silver), None) if join else None
                got = silver.get((join.silver, col), set()) if col else set()
            elif c.silver and c.role not in ("key", "durable", "sk"):
                got = silver.get((views.get(c.src), c.silver), set())
            if got:
                out[(g.name, c.name)] = got
        if g.history:
            for name, _, _ in history_columns(d, g):
                if (g.name, name) in out:
                    out[(g.history, name)] = out[(g.name, name)]
    return out


# ---------------------------------------------------------------- roles
def role_names(p: Project) -> dict[str, str]:
    """{role ID: database role name}."""
    out: dict[str, str] = {}
    for r in p.security.roles:
        base = ROLE_PREFIX + (re.sub(r"[^a-z0-9]+", "_", (r.name or r.id).lower()).strip("_")
                              or "role")[:60]
        name, n = base, 2
        while name in out.values():
            name, n = f"{base}_{n}", n + 1
        out[r.id] = name
    return out


def used(p: Project) -> bool:
    """Has the user chosen anything that needs a security script (or undoing one)?"""
    s = p.security
    return bool(s.roles or s.limit_rows or s.limit_tables or
                any(c.action != "undecided" for c in s.columns))


@dataclass
class Plan:
    """Everything the script needs, resolved against the design."""
    objects: list[str]                          # everything in gold a role can read
    tables: dict[str, list[str]]                # role ID -> objects it reads
    masks: dict[tuple[str, str], list[str]]     # (table, column) -> role IDs that see it
    mask_kind: dict[tuple[str, str], str]
    hidden: dict[tuple[str, str], list[str]]    # encrypted gold columns -> role IDs
    candidates: list[tuple[str, str]]           # columns that may have carried a mask before
    filtered: dict[str, list[tuple[str, str]]]  # table -> (key column, dimension)
    warnings: list[str]


def _objects(d) -> list[str]:
    out = [g.name for g in d.gold] + [g.history for g in d.gold if g.history] \
        + [f"{g.name}_current" for g in d.gold if g.durable_key]
    return out + (["dim_date"] if d.date_dim else []) + (["dim_audit"] if d.audit_dim else [])


def _wanted(name: str) -> str:
    return name.split(".", 1)[1] if name.lower().startswith("gold.") else name


def plan(d, full: Project) -> Plan:
    """`d` is the design built from `full`."""
    p = without_removed(full)
    chosen = decisions(full)
    origins = gold_origins(d, p)
    warnings: list[str] = []
    objects = _objects(d)
    gold = {g.name: g for g in d.gold}
    tables: dict[str, list[str]] = {}
    for r in full.security.roles:
        picked = {_wanted(x) for x in r.tables} if full.security.limit_tables else set()
        missing = picked - set(objects)
        if missing:
            warnings.append(f"Role {r.name}: no table {', '.join(sorted(missing))} in gold")
        if not picked:
            tables[r.id] = list(objects)
            continue
        for g in d.gold:
            if g.name in picked:
                picked |= {x for x in (g.history, f"{g.name}_current") if x}
        tables[r.id] = [o for o in objects if o in picked or o == "dim_date"]

    masks: dict[tuple[str, str], list[str]] = {}
    mask_kind: dict[tuple[str, str], str] = {}
    hidden: dict[tuple[str, str], list[str]] = {}
    known = {r.id for r in full.security.roles}
    for where, sources in origins.items():
        hits = [chosen[s] for s in sources if s in chosen and chosen[s].how != "remove"]
        if not hits:
            continue
        roles = set.intersection(*[set(h.roles) for h in hits]) & known
        ordered = [r.id for r in full.security.roles if r.id in roles]
        if any(h.how == "encrypt" for h in hits):
            hidden[where] = ordered
        else:
            masks[where] = ordered
            mask_kind[where] = hits[0].kind
    was = {(c.table.lower(), c.column) for c in full.security.columns} | \
        {(f["table"], f["column"]) for f in find(p)}
    candidates = [w for w, sources in origins.items() if sources & was]

    filtered: dict[str, list[tuple[str, str]]] = {}
    if full.security.limit_rows:
        dims = {}
        for r in full.security.roles:
            for row in r.rows:
                name = _wanted(row.dimension)
                g = gold.get(name)
                if g is None or not g.is_dim or not any(c.name == row.column for c in g.columns):
                    warnings.append(f"Role {r.name}: {name}.{row.column} is not in gold, so this "
                                    "role sees no rows of the tables it limits")
                    if g is None or not g.is_dim:
                        continue
                if (name, row.column) in hidden:
                    warnings.append(f"Role {r.name}: {name}.{row.column} is encrypted and cannot "
                                    "be used to pick rows; this role sees none of them")
                dims[name] = g
        for g in d.gold:
            keys = []
            for name, dim in dims.items():
                if g.name == name:
                    keys.append((dim.sk, name))
                elif not g.is_dim:
                    links = [lk for lk in g.links if lk.dim == name]
                    link = next((x for x in links if not x.role), links[0] if links else None)
                    if link:
                        keys.append((link.key_col, name))
                        if len(links) > 1:
                            warnings.append(f"{g.name} links to {name} {len(links)} times; rows "
                                            f"are limited through {link.key_col}")
            if keys:
                filtered[g.name] = keys
                if g.history:
                    filtered[g.history] = keys
        for g in d.gold:
            if g.kind == "fact":
                for name in dims:
                    if not any(n == name for _, n in filtered.get(g.name, [])):
                        warnings.append(f"gold.{g.name} has no link to {name}, so limits on "
                                        f"{name} do not apply to it")
    return Plan(objects=objects, tables=tables, masks=masks, mask_kind=mask_kind, hidden=hidden,
                candidates=candidates, filtered=filtered, warnings=warnings)


# ---------------------------------------------------------------- the row filter
def row_condition(d, full: Project, table: str, keys: list[tuple[str, str]], *,
                  member, user: str, key, name, text, own=None) -> str:
    """Who sees a row of `table`, as a condition. The SQL Server script and the DuckDB test
    that proves it share this, so they cannot disagree.

    member(role) is "the current person is in this database role", key(i, column) the row's
    key value, name(schema, table) and text(value) spell a table and a string. own(column) is
    a column of the row itself, used when `table` is the limited dimension: a filter must not
    read the table it filters (SQL Server warns against recursion there).
    """
    gold = {g.name: g for g in d.gold}
    hidden = plan(d, full).hidden
    names = role_names(full)
    anyone = []
    for r in full.security.roles:
        parts = [member(names[r.id])]
        for row in r.rows:
            dim_name = _wanted(row.dimension)
            at = next((i for i, (_, n) in enumerate(keys) if n == dim_name), None)
            if at is None:
                continue
            dim = gold[dim_name]
            column = next((c.name for c in dim.columns if c.name == row.column), None)
            ways = []
            itself = own is not None and dim_name == table
            if column and (dim_name, column) not in hidden:
                value = own(column) if itself else f'CAST("d".{_q(column)} AS VARCHAR(400))'
                if row.values:
                    ways.append(f"{value} IN ({', '.join(text(v) for v in row.values)})")
                if row.by_user:
                    ways.append(
                        f"EXISTS (SELECT 1 FROM {name('ops', 'user_access')} AS \"u\" WHERE "
                        f'"u"."user_name" = {user} AND "u"."role_id" = {text(r.id)} AND '
                        f'"u"."dimension" = {text(dim_name)} AND "u"."value" = {value})')
            if not ways:
                parts.append("1 = 0")
                continue
            if itself:
                parts.append("(" + " OR ".join(ways) + ")")
                continue
            parts.append(f"EXISTS (SELECT 1 FROM {name('gold', dim_name)} AS \"d\" WHERE "
                         f'"d".{_q(dim.sk)} = {key(at, keys[at][0])} AND ({" OR ".join(ways)}))')
        anyone.append("(" + " AND ".join(parts) + ")")
    return "\n       OR ".join(anyone) or "1 = 0"


def _q(n: str) -> str:
    return '"' + n.replace('"', '""') + '"'


# ---------------------------------------------------------------- T-SQL
def _b(name: str) -> str:
    return "[" + name.replace("]", "]]") + "]"


def _s(text: str) -> str:
    return "N'" + text.replace("'", "''") + "'"


def _brackets(sql: str) -> str:
    """"name" -> [name], outside of string literals."""
    parts = re.split(r"('(?:[^']|'')*')", sql)
    return "".join(x if i % 2 else re.sub(r'"((?:[^"]|"")*)"',
                                          lambda m: _b(m[1].replace('""', '"')), x)
                   for i, x in enumerate(parts))


def _exempt() -> str:
    """The loading account and database owners: never filtered. Same test everywhere."""
    return (f"(COALESCE(IS_MEMBER(N'{LOADER}'), 0) = 1 OR COALESCE(IS_MEMBER(N'db_owner'), 0) = 1 "
            "OR USER_NAME() = N'dbo')")


NEW_VERSION = ("(CAST(SERVERPROPERTY('EngineEdition') AS INT) IN (5, 8) OR "
               "CAST(SERVERPROPERTY('ProductMajorVersion') AS INT) >= 16)")


def _tsql_batches(d, full: Project, pl: Plan) -> list[str]:
    t = d.target
    fabric = t == "fabric"
    names = role_names(full)
    obj = lambda n: f"[gold].{_b(n)}"                               # noqa: E731
    there = lambda n, s="gold": f"OBJECT_ID({_s(f'{s}.{n}')}) IS NOT NULL"   # noqa: E731
    out: list[str] = []

    out.append("-- 1. Roles. Members are per environment: [roles] in settings/<env>.toml.\n"
               + "\n".join(f"IF DATABASE_PRINCIPAL_ID({_s(n)}) IS NULL CREATE ROLE {_b(n)};"
                           for n in [LOADER, *names.values()]))
    keep = ", ".join(_s(n) for n in names.values()) or "N''"
    out.append(f"""-- Roles this script made for choices that are gone.
DECLARE @role VARCHAR(128), @member VARCHAR(128), @sql VARCHAR(600);
SET @role = (SELECT MIN(name) FROM sys.database_principals WHERE type = 'R'
             AND name LIKE 'dwr!_%' ESCAPE '!' AND name NOT IN ({keep}));
WHILE @role IS NOT NULL
BEGIN
    SET @member = (SELECT MIN(m.name) FROM sys.database_role_members AS rm
                   JOIN sys.database_principals AS r ON r.principal_id = rm.role_principal_id
                   JOIN sys.database_principals AS m ON m.principal_id = rm.member_principal_id
                   WHERE r.name = @role);
    IF @member IS NOT NULL
        SET @sql = 'ALTER ROLE ' + QUOTENAME(@role) + ' DROP MEMBER ' + QUOTENAME(@member);
    ELSE
        SET @sql = 'DROP ROLE ' + QUOTENAME(@role);
    EXEC(@sql);
    SET @role = (SELECT MIN(name) FROM sys.database_principals WHERE type = 'R'
                 AND name LIKE 'dwr!_%' ESCAPE '!' AND name NOT IN ({keep}));
END;""")

    out.append("-- 2. Take every right away first. If anything below fails, people see nothing\n"
               "-- instead of too much. Roles get no rights on bronze, silver or ops.\n"
               + "\n".join(_revokes(d, full, pl)))

    out.append("-- 3. Take the old row filter down (it is rebuilt below).\n"
               + "\n".join(_drop_filters(pl)))

    unmasked = [f"IF {_masked(table, column)}\nBEGIN\n"
                + _around_indexes(d, table, column, _unmask(
                    f"ALTER TABLE {obj(table)} ALTER COLUMN {_b(column)} DROP MASKED;")) + "\nEND;"
                for table, column in pl.candidates if (table, column) not in pl.masks]
    if unmasked:
        out.append("-- Masks that are no longer wanted.\n" + "\n".join(unmasked))

    if d.secrets:
        out += _encryption(d, full, pl)
    else:
        out.append("-- No encrypted columns: remove views an earlier choice may have left.\n" +
                   "\n".join(f"IF OBJECT_ID(N'gold.{o}_private') IS NOT NULL "
                             f"DROP VIEW [gold].{_b(o + '_private')};" for o in pl.objects))

    lines = []
    types = {(g.name, c.name): c.ctype for g in d.gold for c in g.columns}
    for (table, column) in pl.masks:
        ct = types.get((table, column))
        fn = "email()" if pl.mask_kind[(table, column)] == "email" and ct is not None \
            and ct.base == "varchar" else "default()"
        lines.append(f"IF NOT {_masked(table, column)}\n"
                     + _around_indexes(d, table, column, f"ALTER TABLE {obj(table)} ALTER COLUMN "
                                       f"{_b(column)} ADD MASKED WITH (FUNCTION = '{fn}');"))
    if lines:
        out.append("-- 4. Masks. Everyone without UNMASK sees a masked value.\n" + "\n".join(lines))

    active = bool(pl.masks or pl.filtered or d.secrets)
    loader = []
    if active:
        if fabric:
            loader = [f"GRANT UNMASK ON {obj(tb)} ({_b(c)}) TO {_b(LOADER)};" for tb, c in pl.masks]
        elif pl.masks:
            loader = [f"GRANT UNMASK TO {_b(LOADER)};"]
    if loader:
        out.append("-- 5. The loading account compares real values on every run.\n"
                   + "\n".join(loader))
    body = (f"    IF NOT {_exempt()}\n"
            f"        THROW 50003, N'This account would load masked or filtered rows. Add it to "
            f"the role {LOADER} ([roles] in settings/<env>.toml), then deploy.', 1;"
            if active else "    RETURN;")
    out.append("-- Every load calls this first.\nCREATE OR ALTER PROCEDURE [ops].[assert_loader]\n"
               f"AS\nBEGIN\n    SET NOCOUNT ON;\n{body}\nEND;")

    if pl.filtered:
        out.append("-- 6. Who sees which rows, looked up per person.\n"
                   "IF OBJECT_ID(N'ops.user_access') IS NULL\nCREATE TABLE [ops].[user_access] (\n"
                   "    [user_name] VARCHAR(256) NOT NULL,\n    [role_id] VARCHAR(100) NOT NULL,\n"
                   "    [dimension] VARCHAR(200) NOT NULL,\n    [value] VARCHAR(400) NOT NULL\n);")
        predicates = []
        for table, keys in pl.filtered.items():
            # The limited dimension checks its own values, passed in; the rest look them up.
            mine: list[str] = []

            def own(column: str, mine=mine) -> str:
                if column not in mine:
                    mine.append(column)
                return f"@v{mine.index(column)}"
            cond = row_condition(
                d, full, table, keys, own=own, member=lambda r: f"IS_MEMBER({_s(r)}) = 1",
                user="USER_NAME()", key=lambda i, c: f"@k{i}",
                name=lambda s, n: f"{_b(s)}.{_b(n)}", text=_s)
            read = [(f"@k{i} BIGINT", c) for i, (c, _) in enumerate(keys) if f"@k{i}" in cond]
            read += [(f"@v{i} VARCHAR(400)", c) for i, c in enumerate(mine)]
            read = read or [("@k0 BIGINT", keys[0][0])]         # a policy needs a column
            params = ", ".join(x for x, _ in read)
            out.append(f"CREATE FUNCTION [ops].{_b('rls_' + table)} ({params})\nRETURNS TABLE\n"
                       f"WITH SCHEMABINDING\nAS\nRETURN SELECT 1 AS [visible]\n"
                       f"WHERE {_exempt()}\n       OR {_brackets(cond)};")
            predicates.append(f"ADD FILTER PREDICATE [ops].{_b('rls_' + table)}"
                              f"({', '.join(_b(c) for _, c in read)}) ON {obj(table)}")
        out.append("CREATE SECURITY POLICY [ops].[dw_rows]\n" + ",\n".join(predicates)
                   + "\nWITH (STATE = ON, SCHEMABINDING = ON);")

    grants = []
    for r in full.security.roles:
        role = _b(names[r.id])
        for o in pl.tables[r.id]:
            guards = [there(o)]
            guards += [f"COLUMNPROPERTY(OBJECT_ID({_s('gold.' + tb)}), {_s(c)}, 'ColumnId') > 0 "
                       f"AND {_masked(tb, c)}"
                       for tb, c in pl.masks
                       if tb == o or (o.endswith("_current") and tb == o[:-8])]
            if o in pl.filtered:
                guards.append("OBJECT_ID(N'ops.dw_rows') IS NOT NULL")
            grants.append(f"IF {' AND '.join(guards)}\n    GRANT SELECT ON {obj(o)} TO {role};")
            if d.secrets and any(tb == o for tb, _ in pl.hidden):
                grants.append(f"IF {there(o + '_private')}\n    GRANT SELECT ON "
                              f"{obj(o + '_private')} TO {role};")
    if grants:
        out.append("-- 7. Rights. A table with a mask or a row filter is only granted once that "
                   "protection is in place.\n" + "\n".join(grants))
    if d.secrets:
        key_grants = []
        for r in full.security.roles:
            if any(r.id in v for v in pl.hidden.values()):
                key_grants += [f"GRANT CONTROL ON CERTIFICATE::[dw_cert] TO {_b(names[r.id])};",
                               f"GRANT VIEW DEFINITION ON SYMMETRIC KEY::[dw_key] TO "
                               f"{_b(names[r.id])};",
                               f"GRANT EXECUTE ON [gold].[open_personal_data] TO "
                               f"{_b(names[r.id])};"]
        if key_grants:
            out.append("-- Roles that may read encrypted values.\n" + "\n".join(key_grants))

    unmask = [f"GRANT UNMASK ON {obj(tb)} ({_b(c)}) TO {_b(names[r])};"
              for (tb, c), roles in pl.masks.items() for r in roles]
    if unmask and fabric:
        out.append("-- 8. Who sees the real value.\n" + "\n".join(unmask))
    elif unmask:
        out.append("-- 8. Who sees the real value (UNMASK on one column needs SQL Server 2022 or "
                   f"Azure SQL).\nIF {NEW_VERSION}\nBEGIN\n"
                   + "\n".join(f"    EXEC({_s(x)});" for x in unmask) + "\nEND\nELSE\n"
                   "    THROW 50012, N'This SQL Server is older than 2022: it cannot show one "
                   "masked column to a role. Everyone else is masked. Only database owners see "
                   "the real values.', 1;")
    return out


def _revokes(d, full: Project, pl: Plan) -> list[str]:
    fabric = d.target == "fabric"
    out = []
    for name in role_names(full).values():
        role = _b(name)
        out += [f"REVOKE SELECT ON SCHEMA::[{s}] FROM {role};"
                for s in ("bronze", "silver", "gold", "ops")]
        for o in pl.objects:
            for x in (o, f"{o}_private"):
                out.append(f"IF OBJECT_ID(N'gold.{x}') IS NOT NULL REVOKE SELECT ON [gold]."
                           f"{_b(x)} FROM {role};")
        for table, column in pl.candidates:
            stmt = f"REVOKE UNMASK ON [gold].{_b(table)} ({_b(column)}) FROM {role};"
            out.append(f"IF OBJECT_ID(N'gold.{table}') IS NOT NULL "
                       + (stmt if fabric else f"AND {NEW_VERSION}\n    EXEC({_s(stmt)});"))
    return out


def _drop_filters(pl: Plan) -> list[str]:
    return ["IF OBJECT_ID(N'ops.dw_rows') IS NOT NULL DROP SECURITY POLICY [ops].[dw_rows];"] + \
        [f"IF OBJECT_ID(N'ops.rls_{o}') IS NOT NULL DROP FUNCTION [ops].{_b('rls_' + o)};"
         for o in pl.objects]


def _masked(table: str, column: str) -> str:
    """The view has an is_masked flag, so the flag is asked too, not only the row."""
    return (f"EXISTS (SELECT 1 FROM sys.masked_columns WHERE object_id = "
            f"OBJECT_ID({_s('gold.' + table)}) AND name = {_s(column)} AND is_masked = 1)")


def _unmask(statement: str) -> str:
    """SQL Server checks DROP MASKED even inside an IF that is false (error 16007 on a column
    that never had a mask), so it runs as text, only when the IF is true."""
    return (f"BEGIN TRY\n    EXEC({_s(statement)});\nEND TRY\nBEGIN CATCH\n"
            "    IF ERROR_NUMBER() <> 16007 THROW;\nEND CATCH;")


def _around_indexes(d, table: str, column: str, statement: str) -> str:
    """A mask cannot be put on (or taken off) an indexed column: drop the index, rebuild it."""
    from .output import index_statements
    found = []
    for sql in (index_statements(d) if d.target == "tsql" else []):
        m = re.search(r"CREATE NONCLUSTERED INDEX (\[[^\]]+\]) ON \[gold\]\.\[([^\]]+)\] \((.*)\);", sql)
        if m and m[2] == table and _b(column) in m[3]:
            found.append((m[1], sql))
    if not found:
        return "    " + statement.replace("\n", "\n    ")
    lines = [f"DROP INDEX IF EXISTS {name} ON [gold].{_b(table)};" for name, _ in found] \
        + [statement] + [sql for _, sql in found]
    return "BEGIN\n" + "\n".join("    " + x.replace("\n", "\n    ") for x in lines) + "\nEND;"


# ---------------------------------------------------------------- encryption (SQL Server)
def _style(ct) -> int:
    return 3 if ct.base == "float" else 121


def _secrets_script(header: str) -> str:
    return header + """
-- A secret salt and the function that turns a value into a stable code. Gold holds the code,
-- never the value. The value is kept encrypted in ops.dw_secret (sql/10_security.sql).
IF OBJECT_ID(N'ops.dw_salt') IS NULL
CREATE TABLE [ops].[dw_salt] ([salt] NVARCHAR(64) NOT NULL);
GO

-- Made once, inside the database. Never written to a file.
IF NOT EXISTS (SELECT 1 FROM [ops].[dw_salt])
    INSERT INTO [ops].[dw_salt] ([salt]) VALUES (CONVERT(NVARCHAR(64), CRYPT_GEN_RANDOM(32), 2));
GO

CREATE OR ALTER FUNCTION [ops].[hide] (@value NVARCHAR(4000))
RETURNS VARCHAR(64)
AS
BEGIN
    RETURN (SELECT CASE WHEN @value IS NULL THEN NULL ELSE
                CONVERT(VARCHAR(64), HASHBYTES('SHA2_256', [s].[salt] + @value), 2) END
            FROM [ops].[dw_salt] AS [s]);
END;
"""


def _encryption(d, full: Project, pl: Plan) -> list[str]:
    from .sqlgen import finalize, silver_select
    p = without_removed(full)
    names = role_names(full)
    out = ["""-- Encryption: certificate and key, made only if missing.
-- The database master key protects them. warehouse.py creates it with your password; by hand:
--     CREATE MASTER KEY ENCRYPTION BY PASSWORD = '<a long password you keep safe>';
IF NOT EXISTS (SELECT 1 FROM sys.symmetric_keys WHERE name = N'##MS_DatabaseMasterKey##')
    THROW 50011, N'Create the database master key first (warehouse.py deploy does it).', 1;
IF CERT_ID(N'dw_cert') IS NULL
    CREATE CERTIFICATE [dw_cert] WITH SUBJECT = N'DW Wizard personal data';
IF NOT EXISTS (SELECT 1 FROM sys.symmetric_keys WHERE name = N'dw_key')
    CREATE SYMMETRIC KEY [dw_key] WITH ALGORITHM = AES_256
        ENCRYPTION BY CERTIFICATE [dw_cert];
IF OBJECT_ID(N'ops.dw_secret') IS NULL
CREATE TABLE [ops].[dw_secret] ([value_hash] VARCHAR(64) NOT NULL PRIMARY KEY,
    [cipher] VARBINARY(8000) NOT NULL);""",
           f"GRANT CONTROL ON CERTIFICATE::[dw_cert] TO {_b(LOADER)};\n"
           f"GRANT VIEW DEFINITION ON SYMMETRIC KEY::[dw_key] TO {_b(LOADER)};"]

    def store(value_from: str, column: str, style: int) -> str:
        v = f"CONVERT(NVARCHAR(4000), [c].{_b(column)}, {style})"
        return (f"    INSERT INTO [ops].[dw_secret] ([value_hash], [cipher])\n"
                f"    SELECT [n].[h], ENCRYPTBYKEY(KEY_GUID(N'dw_key'), [n].[v])\n"
                f"    FROM (SELECT [ops].[hide]({v}) AS [h], MIN({v}) AS [v]\n"
                f"          FROM {value_from} AS [c] WHERE [c].{_b(column)} IS NOT NULL\n"
                f"          GROUP BY [ops].[hide]({v})) AS [n]\n"
                f"    WHERE NOT EXISTS (SELECT 1 FROM [ops].[dw_secret] AS [s] "
                f"WHERE [s].[value_hash] = [n].[h]);")

    body = []
    for key, column, ct in d.secrets:
        s = d.silver_by_key(key)
        clear = dataclasses.replace(s, dedupe=False, columns=[
            dataclasses.replace(c, secret=False) for c in s.columns])
        sql, _ = silver_select(clear, p.rules)
        source = "(\n" + finalize(sql, "tsql") + "\n    )"
        body.append(f"    -- silver.{s.name}.{column}\n" + store(source, column, _style(ct)))
    out.append("CREATE OR ALTER PROCEDURE [ops].[encrypt_values]\nAS\nBEGIN\n    SET NOCOUNT ON;\n"
               "    OPEN SYMMETRIC KEY [dw_key] DECRYPTION BY CERTIFICATE [dw_cert];\n\n"
               + "\n\n".join(body) + "\n\n    CLOSE SYMMETRIC KEY [dw_key];\nEND;")
    out.append("EXEC [ops].[encrypt_values];")

    convert = []
    types = {(g.name, c.name): c.ctype for g in d.gold for c in g.columns}
    for table, column in pl.hidden:
        t, c = f"[gold].{_b(table)}", _b(column)
        plain = (f"{c} IS NOT NULL AND {c} <> 'Unknown' AND (LEN({c}) <> 64 OR {c} LIKE "
                 "'%[^0-9A-F]%')")
        convert.append(
            f"IF COL_LENGTH(N'gold.{table}', {_s(column)}) < 64 OR EXISTS (SELECT 1 FROM "
            f"sys.columns WHERE object_id = OBJECT_ID(N'gold.{table}') AND name = {_s(column)} "
            f"AND TYPE_NAME(system_type_id) NOT IN ('varchar', 'nvarchar'))\n"
            f"    ALTER TABLE {t} ALTER COLUMN {c} VARCHAR(64) NULL;")
        if (table, column) in types:
            # EXEC: the column may only now have become text.
            fill = ("OPEN SYMMETRIC KEY [dw_key] DECRYPTION BY CERTIFICATE [dw_cert];\n"
                    + store(f"(SELECT {c} FROM {t} WHERE {plain})", column, 121) +
                    f"\nUPDATE {t} SET {c} = [ops].[hide](CONVERT(NVARCHAR(4000), {c}, 121)) "
                    f"WHERE {plain};\nCLOSE SYMMETRIC KEY [dw_key];")
            convert.append(f"EXEC({_s(fill)});")
    out.append("-- Rows loaded before a column was encrypted still hold the value: hide them.\n"
               + "\n".join(convert))

    out.append("-- Azure SQL Database: run this once per session before reading a _private view.\n"
               "CREATE OR ALTER PROCEDURE [gold].[open_personal_data]\nAS\nBEGIN\n"
               "    OPEN SYMMETRIC KEY [dw_key] DECRYPTION BY CERTIFICATE [dw_cert];\nEND;")

    gold = {g.name: g for g in d.gold}
    history = {g.history: g for g in d.gold if g.history}
    for table in dict.fromkeys(tb for tb, _ in pl.hidden):
        columns = [c.name for c in gold[table].columns] if table in gold else \
            [n for n, _, _ in _history(d, history[table])]
        picks, joins = [], []
        for column in columns:
            if (table, column) not in pl.hidden:
                picks.append(f"    [g].{_b(column)}")
                continue
            allowed = [f"IS_MEMBER({_s(names[r])}) = 1" for r in pl.hidden[(table, column)]] \
                + [_exempt()]
            a = f"s{len(joins)}"
            joins.append(f"LEFT JOIN [ops].[dw_secret] AS [{a}] ON [{a}].[value_hash] = "
                         f"[g].{_b(column)}")
            picks.append(f"    CASE WHEN {' OR '.join(allowed)}\n         THEN COALESCE(CONVERT("
                         f"NVARCHAR(4000), __OPEN__[{a}].[cipher])), [g].{_b(column)})\n"
                         f"         ELSE [g].{_b(column)} END AS {_b(column)}")
        view = (f"CREATE OR ALTER VIEW [gold].{_b(table + '_private')} AS\nSELECT\n"
                + ",\n".join(picks) + f"\nFROM [gold].{_b(table)} AS [g]\n" + "\n".join(joins))
        autocert = "DECRYPTBYKEYAUTOCERT(CERT_ID(N'dw_cert'), NULL, "
        out.append(f"-- The real values, for the roles that may see them.\n"
                   f"DECLARE @view NVARCHAR(MAX) = {_s(view)};\n"
                   f"SET @view = REPLACE(@view, N'__OPEN__', CASE WHEN CAST(SERVERPROPERTY("
                   f"'EngineEdition') AS INT) = 5\n    THEN N'DECRYPTBYKEY(' ELSE "
                   f"{_s(autocert)} END);\nEXEC sys.sp_executesql @view;")
    return out


def _history(d, g):
    from .sqlgen import history_columns
    return history_columns(d, g)


# ---------------------------------------------------------------- documents
def _cell(v: str) -> str:
    return v.replace("|", "\\|").replace("\n", " ")


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)] + \
        ["| " + " | ".join(_cell(x) for x in r) + " |" for r in rows]


def undecided(p: Project) -> list[dict]:
    done = {(c.table.lower(), c.column) for c in p.security.columns if c.action != "undecided"}
    return [f for f in find(p) if (f["table"], f["column"]) not in done]


def doc(d, full: Project) -> list[str]:
    """The privacy section of docs/design.md. Removed columns are not named here."""
    p = without_removed(full)
    open_ = undecided(p)
    if not open_ and not used(full):
        return []
    out = ["## Privacy and access", ""]
    if open_:
        out += [f"**{len(open_)} column(s) may hold personal data and have no choice yet** "
                "(step 4c):", ""]
        out += _table(["Source column", "Looks like", "How sure"],
                      [[f"{f['table']}.{f['column']}", KINDS[f["kind"]], f["confidence"]]
                       for f in open_]) + [""]
    if used(full) and d.target in ("tsql", "fabric"):
        out += ["Who sees what, and how to run it: `security/README.md`.", ""]
    elif used(full):
        out += ["This target has no database roles, masks or row filters; see "
                "`security/README.md`.", ""]
    return out


def readme(d, full: Project, pl: Optional[Plan]) -> str:
    chosen = decisions(full)
    s = full.security
    out = [f"# {full.name or 'Warehouse'}: who sees what", ""]
    if pl is None:
        out += [f"{'DuckDB' if d.target == 'duckdb' else 'Spark'} has no database roles here: "
                "removed columns are left out, but nothing is masked, filtered or encrypted.", ""]
        if d.target == "spark":
            out += ["In a Fabric Lakehouse, use OneLake security (lakehouse, Manage OneLake "
                    "security): roles can limit tables, rows and columns. Workspace Admins, "
                    "Members and Contributors keep full access, so give report readers the "
                    "Viewer role or item access only. Check what your tenant offers today.", ""]
    else:
        names = role_names(full)
        rows = []
        for r in s.roles:
            objects = [o for o in pl.tables[r.id] if o != "dim_date"]
            every = len(pl.tables[r.id]) == len(pl.objects)
            limits = []
            for x in (r.rows if s.limit_rows else []):
                how = [", ".join(x.values)] if x.values else []
                how += ["the values listed for the person in ops.user_access"] if x.by_user else []
                limits.append(f"{_wanted(x.dimension)}.{x.column} = "
                              f"{' or '.join(how) or 'nothing'}")
            real = [f"{tb}.{c}" for (tb, c), v in {**pl.masks, **pl.hidden}.items() if r.id in v]
            rows.append([f"{r.name} (`{names[r.id]}`)",
                         "all of gold" if every else ", ".join(objects) or "nothing",
                         "; ".join(limits) or "all rows", ", ".join(real) or "none"])
        rows.append(["Loading account (`dw_loader`) and database owners", "all of gold",
                     "all rows", "all"])
        rows.append(["Everyone else", "nothing from this script", "none", "none"])
        out += _table(["Who", "Reads", "Rows", "Sees real values of"], rows) + [""]
        out += ["A person in two roles sees what either role sees. Roles get no rights on "
                "bronze, silver or ops. Rights given by hand or by workspace roles "
                "(db_datareader, Fabric ReadData) are not removed by this script.", ""]
    if chosen:
        rows = []
        for (k, col), c in chosen.items():
            how = {"remove": "Removed", "mask": "Masked", "encrypt": "Encrypted"}[c.how]
            if pl is None and c.how != "remove":
                how = "Plain (no roles on this target)"
            rows.append([f"{k}.{col}", how, c.blocked])
        out += ["## Personal data", ""] + _table(["Source column", "What happens", "Note"],
                                                 rows) + [""]
    open_ = undecided(without_removed(full))
    if open_:
        out += ["Not decided yet: " + ", ".join(f"{f['table']}.{f['column']}" for f in open_)
                + ". These are plain for everyone who can read them.", ""]
    if any(c.how == "remove" for c in chosen.values()):
        out += ["## Removed columns", "",
                "They are not in bronze, silver, gold, the pipeline or the documents.",
                "- A source file (CSV, Excel, JSON) still holds the column. The copy does not "
                "write it, but the file and its archived copy do contain it. Ask for it to be "
                "left out of the extract.",
                "- A warehouse that already has the column keeps it until you drop it: see "
                "`security/drop_removed_columns.sql`.",
                "- `project.dwwizard.json` still lists it, so the choice can be changed.", ""]
    if pl is None:
        return "\n".join(out)
    if pl.warnings:
        out += ["## Check these", ""] + [f"- {w}" for w in pl.warnings] + [""]
    if pl.masks:
        out += ["## Masking is not strong protection", "",
                "A mask changes what a query returns, not what is stored. Someone who can write "
                "their own queries can work values out, for example with `WHERE salary > 90000`. "
                "Use it to stop accidents. To keep someone away from a value, remove the column "
                "or do not give them the table. Bronze and silver hold the plain value.", ""]
    if d.secrets:
        out += ["## Encryption", "",
                "- Gold holds a code (salted hash) instead of the value. Equal values have equal "
                "codes, so counts and joins still work.",
                "- The value is stored encrypted in `ops.dw_secret`. Allowed roles read it from "
                "`gold.<table>_private`. On Azure SQL Database run "
                "`EXEC gold.open_personal_data;` first, in the same session.",
                "- **Bronze still holds the plain value.** Limit who can read bronze.",
                "- Set `master_key_password_from` under `[security]` in the settings file (an "
                "environment variable or Key Vault).",
                "- **Back up the certificate**, or a restore on another server cannot read the "
                "values. SQL Server: `BACKUP CERTIFICATE dw_cert TO FILE = 'dw_cert.cer' WITH "
                "PRIVATE KEY (FILE = 'dw_cert.pvk', ENCRYPTION BY PASSWORD = '<password>');` "
                "Keep the two files and the password apart from the database backup. Azure SQL "
                "Database: the certificate is inside the database backup.",
                "- Turning encryption off later: the next load writes plain values again; old "
                "history rows keep the code.",
                "- Values of people who left the source stay in `ops.dw_secret` until you delete "
                "them.", ""]
    if pl.filtered:
        out += ["## Rows", "",
                "Limited through: " + "; ".join(
                    f"{t} ({', '.join(n for _, n in keys)})" for t, keys in pl.filtered.items())
                + ". A table with no link to the dimension is not limited by it.", "",
                "Per person: add rows to `ops.user_access` (user_name, role_id, dimension, "
                "value). user_name is what `SELECT USER_NAME()` returns for that person. "
                "Role IDs: " + ", ".join(f"{r.name} = `{r.id}`" for r in s.roles) + ".", "",
                "With history (Type 2), a fact keeps the version it was loaded with, so it is "
                "limited by the value at that time.", ""]
    out += ["## Running it", "",
            "`python warehouse.py deploy --env dev` applies the script and adds the members "
            "listed under `[roles]`. Put the account that runs the loads (pipeline or "
            "scheduled task) in `dw_loader` unless it owns the database. A load stops with a "
            "clear message if it would read masked or filtered rows."
            + (" With dbt, `warehouse.py load` takes the protection down, runs dbt and puts it "
               "back; do not run `dbt build` alone." if full.output.output == "dbt" else ""), ""]
    return "\n".join(out)


def settings_example(p: Project, target: str) -> str:
    """Added to settings/example.toml."""
    if target not in ("tsql", "fabric") or not used(p):
        return ""
    names = role_names(p)
    lines = ["", "[roles]                 # names of users or Entra groups in THIS environment",
             "# dw_loader = []       # the account that runs the loads, unless it owns the database"]
    for r in p.security.roles:
        lines.append(f"{names[r.id]} = {json.dumps(r.members)}")
    if target == "tsql" and any(c.encrypt for c in p.security.columns if c.action == "keep"):
        lines += ["", "[security]", 'master_key_password_from = "env:DW_KEY_PASSWORD"']
    return "\n".join(lines) + "\n"


def _drop_script(d, full: Project, header: str) -> str:
    """Commented ALTER TABLE statements for columns that are no longer in the design."""
    from .compare import expected
    from .design import build_design
    from .sqlgen import qtable, qtarget
    before = full.model_copy(deep=True)
    for c in before.security.columns:
        if c.action == "remove":
            c.action = "undecided"
    was, now = expected(build_design(before)), expected(d)
    lines = []
    for table, columns in was.items():
        if table not in now:
            continue
        have = {n.lower() for n, _, _ in now[table]}
        schema, name = table.split(".", 1)
        lines += [f"-- ALTER TABLE {qtable(schema, name, d.target)} DROP COLUMN "
                  f"{qtarget(c, d.target)};" for c, _, _ in columns if c.lower() not in have]
    return (header + "-- These columns were removed in the wizard. An existing warehouse keeps "
            "them until you drop them.\n-- Dropping deletes the values for good, history "
            "included. Take a backup, then remove the\n-- two dashes on the lines you want. Drop "
            "an index or mask on the column first.\n\n" + "\n".join(lines) + "\n"), lines


def guard(p: Project, target: str, sql: str, load_all: bool = False) -> str:
    """Add the loader check (and, in load_all, the encryption step) to a load procedure."""
    if target not in ("tsql", "fabric") or not used(p):
        return sql
    add = "    IF OBJECT_ID(N'ops.assert_loader') IS NOT NULL EXEC [ops].[assert_loader];\n"
    if load_all and any(c.how == "encrypt" for c in decisions(p).values()):
        add += "    IF OBJECT_ID(N'ops.encrypt_values') IS NOT NULL EXEC [ops].[encrypt_values];\n"
    return sql.replace("    SET NOCOUNT ON;\n", "    SET NOCOUNT ON;\n" + add, 1)


def files(d, p: Project) -> dict[str, str]:
    """Files for the zip. `p` is the project as the user has it (removed columns included)."""
    from .output import _hdr
    if not used(p):
        return {}
    tsql = d.target in ("tsql", "fabric")
    out: dict[str, str] = {}
    pl = plan(d, p) if tsql else None
    info: dict = {"roles": {}, "loader": False, "encrypt": False, "removed": [], "script": None,
                  "lift": None}
    if tsql:
        names = role_names(p)
        if d.secrets:
            out[SECRETS_SCRIPT] = _secrets_script(
                _hdr(d.target, "Encryption: the salt and the function the silver views use."))
        out[SCRIPT] = _hdr(d.target, "Privacy and access: roles, masks, row filters and "
                                     "encryption. Run after the gold tables exist.") \
            + "\n" + "\nGO\n\n".join(_tsql_batches(d, p, pl)) + "\n"
        out["security/lift.sql"] = (
            "-- Takes rights and row filters down so tables can be changed or rebuilt. People in "
            "the\n-- roles see nothing until sql/10_security.sql runs again. warehouse.py does "
            "both.\n\n" + "\n".join(_revokes(d, p, pl)) + "\nGO\n\n"
            + "\n".join(_drop_filters(pl)) + "\n")
        active = bool(pl.masks or pl.filtered or d.secrets)
        info |= {"roles": {names[r.id]: r.members for r in p.security.roles},
                 "loader": active, "encrypt": bool(d.secrets), "script": SCRIPT,
                 "lift": "security/lift.sql"}
    if removed(p):
        text, lines = _drop_script(d, p, _hdr(d.target, "Drop removed columns (by hand)."))
        out["security/drop_removed_columns.sql"] = text
        info["removed"] = [[m[1].replace("[", "").replace("]", "").replace('"', "")
                            .replace("`", ""), m[2].strip('[]"`')]
                           for line in lines
                           if (m := re.match(r"-- ALTER TABLE (\S+) DROP COLUMN (.+);", line))]
    out["security/README.md"] = readme(d, p, pl)
    out["security/tool.json"] = json.dumps(info, indent=1, ensure_ascii=False)
    return out


# ---------------------------------------------------------------- what the screen needs
def review(p: Project, samples: Optional[dict] = None) -> dict:
    """POST /api/privacy: flagged columns, what stands in the way, and what the target can do."""
    from .design import build_design
    found = {(f["table"], f["column"]): f for f in find(p, samples)}
    mine = {(c.table.lower(), c.column): c for c in p.security.columns}
    for key, c in mine.items():
        if key not in found and c.action != "undecided":
            found[key] = {"table": key[0], "column": key[1], "type": "",
                          "kind": c.kind if c.kind in KINDS else "sensitive",
                          "confidence": "maybe", "reason": "you added it"}
    stop = blockers(p)
    have = {(table_key(t), c.name): t for t in p.schema_.tables for c in t.columns}
    columns = []
    for key, f in found.items():
        t = have.get(key)
        if t is None:
            continue
        c = mine.get(key) or ColumnPrivacy(table=key[0], column=key[1])
        columns.append({**f, "label": f"{t.name}.{key[1]}", "kind_label": KINDS[f["kind"]],
                        "action": c.action, "roles": c.roles, "encrypt": c.encrypt,
                        "block_remove": stop.get(key, {}).get("remove", ""),
                        "block_encrypt": stop.get(key, {}).get("encrypt", "")})
    gold, warnings = [], []
    try:
        d = build_design(p)
        gold = [{"name": g.name, "kind": "dimension" if g.is_dim else g.kind,
                 "columns": [c.name for c in g.columns if c.role in ("nk", "attribute")],
                 "links": sorted({lk.dim for lk in g.links})} for g in d.gold]
        if p.target in ("tsql", "fabric") and used(p):
            warnings = plan(d, p).warnings
    except (ValueError, KeyError) as e:
        warnings = [str(e)]
    tsql = p.target in ("tsql", "fabric")
    note = "" if p.target == "tsql" else \
        "Fabric Warehouse cannot encrypt single columns. Mask or remove instead." \
        if p.target == "fabric" else \
        f"{'DuckDB' if p.target == 'duckdb' else 'Spark'} has no roles here: you can remove " \
        "columns, but not mask, encrypt or limit access."
    return {"columns": columns, "gold": gold, "warnings": warnings,
            "supports": {"remove": True, "mask": tsql, "encrypt": p.target == "tsql",
                         "rows": tsql, "tables": tsql, "note": note}}


