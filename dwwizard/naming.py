"""Header standardization for silver and gold.

Turns source names like 'CustName', 'ORDER_DT', 'Ship Date' into
consistent snake_case with common abbreviations expanded.
"""
from __future__ import annotations

import csv
import io
import re

DEFAULT_ABBREVIATIONS: dict[str, str] = {
    "addr": "address", "amt": "amount", "avg": "average", "cd": "code",
    "cnt": "count", "cust": "customer", "desc": "description",
    "dest": "destination", "dt": "date", "dttm": "datetime", "emp": "employee",
    "id": "id", "loc": "location", "mc": "mc", "mgr": "manager",
    "flg": "flag", "nm": "name", "nbr": "number", "nb": "number", "no": "number", "num": "number", "orig": "origin",
    "pct": "percent", "qty": "quantity", "ts": "timestamp", "wt": "weight",
}

_SPLIT_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")   # HTTPServer -> HTTP_Server
_SPLIT_CAMEL = re.compile(r"([a-z0-9])([A-Z])")        # custName -> cust_Name
_SPLIT_DIGIT = re.compile(r"([a-zA-Z])([0-9])")        # Addr1 -> Addr_1
_NON_WORD = re.compile(r"[^0-9a-zA-Z]+")


def split_words(name: str) -> list[str]:
    s = _SPLIT_ACRONYM.sub(r"\1_\2", name.strip())
    s = _SPLIT_CAMEL.sub(r"\1_\2", s)
    s = _SPLIT_DIGIT.sub(r"\1_\2", s)
    return [w.lower() for w in _NON_WORD.split(s) if w]


def standardize(name: str, abbreviations: dict[str, str] | None = None) -> str:
    abbr = DEFAULT_ABBREVIATIONS if abbreviations is None else abbreviations
    words = [abbr.get(w, w) for w in split_words(name)]
    out = "_".join(words)
    if out and out[0].isdigit():
        out = f"c_{out}"
    return out or "unnamed"


def singular(word: str) -> str:
    """Very small singularizer, good enough for table names."""
    irregular = {"people": "person", "children": "child", "men": "man", "women": "woman",
                 "data": "data", "criteria": "criterion", "indices": "index",
                 "diagnoses": "diagnosis", "prognoses": "prognosis", "crises": "crisis",
                 "theses": "thesis", "axes": "axis", "bases": "base", "matrices": "matrix",
                 "vertices": "vertex", "movies": "movie", "cookies": "cookie",
                 "calories": "calorie", "series": "series", "species": "species",
                 "news": "news", "gas": "gas", "lens": "lens", "canvas": "canvas",
                 "atlas": "atlas", "heroes": "hero", "potatoes": "potato",
                 "tomatoes": "tomato", "echoes": "echo", "knives": "knife", "lives": "life",
                 "shelves": "shelf", "leaves": "leaf", "halves": "half", "wolves": "wolf",
                 "goods": "goods", "analytics": "analytics", "logistics": "logistics",
                 "sms": "sms", "gps": "gps", "sales": "sale", "yes": "yes"}
    if word in irregular:
        return irregular[word]
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("yses"):                                   # analyses
        return word[:-4] + "ysis"
    if word.endswith(("sses", "xes", "ches", "shes", "zzes")):  # addresses, boxes, batches
        return word[:-2]
    if word.endswith(("ouses", "auses", "euses")):              # warehouses, causes
        return word[:-1]
    if word.endswith("uses"):                                   # statuses, bonuses
        return word[:-2]
    if word.endswith("ses"):                                    # purchases, cases, courses
        return word[:-1]
    if word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def standardize_table(name: str, abbreviations: dict[str, str] | None = None) -> str:
    parts = standardize(name, abbreviations).split("_")
    parts[-1] = singular(parts[-1])
    return "_".join(parts)


# ---------------------------------------------------------------- column naming standards
# Summarised in docs/column-naming.md. Names say what a column
# means: the last word is a "class word" (id, code, date, amount), never a storage type.
STANDARDS: dict[str, dict] = {
    "house": {"name": "House standard (short suffixes)", "key": "sk",
              "example": "customer_sk, customer_id, status_cd, order_dt, updated_ts, freight_amt",
              "what": "Lowercase snake_case. Keys _sk and _id; _dt, _ts, _tm; _cd, _nm, _num, "
                      "_amt; is_ / has_ for true-false and _flg for Y/N codes."},
    "dbt": {"name": "dbt style", "key": "key",
            "example": "customer_key, customer_id, status_code, order_date, updated_at",
            "what": "Lowercase snake_case with full words. _date for dates, _at for timestamps "
                    "(dbt means UTC by it), is_ / has_ for true-false."},
    "readable": {"name": "Full words", "key": "key",
                 "example": "customer_key, customer_id, status_code, order_date",
                 "what": "Lowercase snake_case, abbreviations spelled out, nothing else changed."},
    "upper": {"name": "UPPER_CASE (short suffixes)", "key": "sk",
              "example": "CUSTOMER_SK, CUSTOMER_ID, STATUS_CD, ORDER_DT, UPDATED_TS, FREIGHT_AMT",
              "what": "The house standard in capitals. Import your abbreviation list and tick "
                      "shorten to get names like CUST_ACCT_NUM."},
}
SHORT = {"code": "cd", "name": "nm", "number": "num", "amount": "amt"}
OBJECT_PREFIX = {"tbl", "fld", "col"}
TYPE_WORDS = {"int", "bigint", "str", "varchar", "nvarchar", "vch", "bit", "bool", "chr", "dbl",
              "flt"}
TIME_WORDS = {"date", "time", "datetime", "timestamp", "at", "on", "when"}
MONEY_WORDS = {"amount", "price", "cost", "rate", "balance", "fee", "tax", "total", "percent",
               "charge", "salary", "premium", "revenue", "profit", "margin"}
BOOL_START = {"is", "has", "can", "was", "will", "should", "allow", "allows"}
FLAG_END = {"flag", "indicator", "ind", "yn"}


def column_standard_name(column: str, data_type: str, table: str, standard: str = "readable",
                         abbreviations: dict[str, str] | None = None, prefix: str = "",
                         shorten: bool = False) -> str:
    """The name `standard` gives a source column. Running it on its own result changes nothing.

    `shorten` also swaps full words for your abbreviations (customer -> cust)."""
    name = _standard_name(column, data_type, table, "house" if standard == "upper" else standard,
                          abbreviations, prefix)
    if shorten:
        name = "_".join(_short(name.split("_"), abbreviations or {}))
    return name.upper() if standard == "upper" else name


def _short(words: list[str], abbreviations: dict[str, str]) -> list[str]:
    back: dict[str, str] = {}
    for short, full in abbreviations.items():
        back.setdefault(full, short)
    return [back.get(w, w) for w in words]


def _standard_name(column: str, data_type: str, table: str, standard: str,
                   abbreviations: dict[str, str] | None, prefix: str) -> str:
    """The name in lowercase, before any shortening.

    `prefix` is a short prefix every column of the table shares (TPC-H "c_"): it repeats the
    table name, so the house and dbt standards drop it.
    """
    abbr = {**DEFAULT_ABBREVIATIONS, **(abbreviations or {})}
    plain = standardize(column, abbr)
    if standard == "readable":
        return plain
    words = plain.split("_")
    if prefix and len(words) > 1 and words[0] == prefix.strip("_"):
        words = words[1:]
    base = data_type.lower().split("(")[0].strip()
    is_bool = base in ("bit", "bool", "boolean")
    is_date, is_time = base == "date", base == "time"
    is_stamp = base.startswith(("datetime", "smalldatetime", "timestamp"))
    numeric = base in ("int", "bigint", "smallint", "tinyint", "integer", "decimal", "numeric",
                       "money", "smallmoney", "float", "real", "double", "number")
    # tbl_ / col_ and type words (intCustomerId, Date_int) say nothing about the meaning
    while len(words) > 1 and words[0] in OBJECT_PREFIX | TYPE_WORDS:
        words = words[1:]
    while len(words) > 1 and words[-1] in TYPE_WORDS:
        words = words[:-1]
    owner = standardize_table(table, abbr).split("_")
    short = standard == "house"
    if is_bool or (words[-1] in FLAG_END and words[0] not in BOOL_START):
        core = words[:-1] if words[-1] in FLAG_END and len(words) > 1 else words
        if is_bool:
            return "_".join(core if core[0] in BOOL_START else ["is"] + core)
        return "_".join(core + ["flg" if short else "flag"])
    if is_date or is_stamp or words[-1] == "date":
        core = list(words)
        if core[:2] == ["date", "of"] and len(core) > 2:        # date_of_birth -> birth
            core = core[2:]
        elif core[0] == "date" and len(core) > 1 and core[1] not in TIME_WORDS:
            core = core[1:]                                     # date_created -> created
        while core and core[-1] in TIME_WORDS:
            core.pop()
        suffix = ("ts" if is_stamp else "dt") if short else ("at" if is_stamp else "date")
        return "_".join((core or owner) + [suffix])
    if is_time:
        core = words[:-1] if words[-1] in ("time", "tm") else words
        return "_".join((core or owner) + ["tm" if short else "time"])
    if not numeric and words[-1] != "data":
        words = words[:-1] + [singular(words[-1])]
    if base in ("money", "smallmoney") and not set(words) & MONEY_WORDS:
        words = words + ["amount"]
    if len(words) == 1 and words[0] in {"id", *SHORT, "key"}:    # a bare id or name
        words = owner + words
    if short:
        words = words[:-1] + [SHORT.get(words[-1], words[-1])]
    return "_".join(words)


def lint_column(name: str, data_type: str, table: str, standard: str = "readable",
                abbreviations: dict[str, str] | None = None, shorten: bool = False) -> list[str]:
    """Why a name breaks the chosen standard; empty when it follows it."""
    upper = standard == "upper"
    if not re.fullmatch(r"[A-Z][A-Z0-9]*(_[A-Z0-9]+)*" if upper else
                        r"[a-z][a-z0-9]*(_[a-z0-9]+)*", name or ""):
        return [f"use {'capital' if upper else 'lowercase'} words joined with single underscores"]
    words = name.lower().split("_")
    if words[0] in OBJECT_PREFIX | {"pk", "fk"} and len(words) > 1:
        return [f"drop the {words[0]}_ prefix"]
    want = column_standard_name(name, data_type, table, standard, abbreviations, "", shorten)
    return [f"the standard gives {want}"] if want != name else []


def standard_columns(table: str, columns: list[tuple[str, str]], standard: str = "readable",
                     abbreviations: dict[str, str] | None = None,
                     prefix: str = "", shorten: bool = False) -> dict[str, str]:
    return {c: column_standard_name(c, t, table, standard, abbreviations, prefix, shorten)
            for c, t in columns}


def standardize_schema_names(
    table_columns: dict[str, list],
    abbreviations: dict[str, str] | None = None,
    standard: str = "readable",
    prefixes: dict[str, str] | None = None,
    shorten: bool = False,
) -> dict:
    """Return a rename map plus collisions (two sources mapping to one name).

    Columns are names, or (name, data type) pairs when the standard needs the type.
    """
    result: dict = {"tables": {}, "collisions": [], "standard": standard,
                    "abbreviations": dict(abbreviations or {}), "shorten": shorten}
    abbr = {**DEFAULT_ABBREVIATIONS, **(abbreviations or {})}
    for table, cols in table_columns.items():
        pairs = [(c, "") if isinstance(c, str) else tuple(c) for c in cols]
        short_name = table.split(".")[-1]
        col_map = standard_columns(short_name, pairs, standard, abbreviations,
                                   (prefixes or {}).get(table, ""), shorten)
        seen: dict[str, str] = {}
        for c, new in col_map.items():
            if new in seen:
                result["collisions"].append(
                    {"table": table, "columns": [seen[new], c], "standard_name": new}
                )
            seen[new] = c
        result["tables"][table] = {"standard_name": standardize_table(short_name, abbr),
                                   "columns": col_map}
    return result


def parse_abbreviations(text: str) -> tuple[dict[str, str], list[str]]:
    """Your abbreviation list as CSV: a word and its abbreviation, in either order.

    The header says which is which (Word, Abbreviation); with no header the shorter one is
    the abbreviation. Returns ({short: full}, lines that could not be used)."""
    rows = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text.lstrip("\ufeff")))]
    rows = [r for r in rows if any(r)]
    if not rows:
        return {}, []
    head = [c.lower() for c in rows[0]]
    short_at = next((i for i, c in enumerate(head) if re.search(r"abbr|short|acronym", c)), None)
    full_at = next((i for i, c in enumerate(head) if i != short_at and
                    re.search(r"word|full|name|term|meaning|description", c)), None)
    if short_at is not None:
        rows = rows[1:]
        full_at = full_at if full_at is not None else 1 - min(short_at, 1)
    out: dict[str, str] = {}
    skipped = []
    for r in rows:
        if len(r) < 2 or (short_at is not None and max(short_at, full_at) >= len(r)):
            skipped.append(",".join(r))
            continue
        a, b = (r[short_at], r[full_at]) if short_at is not None else \
            sorted(r[:2], key=len)
        a, b = a.lower(), b.lower()
        if not re.fullmatch(r"[a-z0-9]+", a) or not re.fullmatch(r"[a-z0-9]+", b):
            skipped.append(",".join(r))         # one word each: a phrase cannot be matched
        elif a != b:
            if a in out and out[a] != b:
                skipped.append(f"{b} (the short form {a} already means {out[a]})")
            else:
                out[a] = b
    return out, skipped
