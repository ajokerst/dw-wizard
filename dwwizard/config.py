"""Settings, in layers (later wins):

1. dwwizard/default_config.toml, shipped with the package
2. your config file, the first that exists of:
     DWW_CONFIG (environment variable)
     config.toml in the folder you start the wizard from
     %APPDATA%\\dw-wizard\\config.toml on Windows, ~/.config/dw-wizard/config.toml elsewhere
3. environment variables (DWW_SAMPLE_ROWS, DWW_SAMPLE_ROWS_MAX)

`dw-wizard config` creates the per-user file from the defaults and prints its path.
"""
from __future__ import annotations

import os
import shutil
import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Optional

PKG = Path(__file__).resolve().parent
DEFAULT_CONFIG = PKG / "default_config.toml"

DEFAULTS = {
    "sample": {"rows": 100, "rows_max": 10000},
    "types": {"varchar_length": 255, "decimal_precision": 18, "decimal_scale": 4},
    "date_dimension": {"start_year": 2015, "end_year": 2035},
}
ENV = {
    ("sample", "rows"): "DWW_SAMPLE_ROWS",
    ("sample", "rows_max"): "DWW_SAMPLE_ROWS_MAX",
}


def user_config_path() -> Path:
    base = os.getenv("APPDATA") if os.name == "nt" else \
        os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base or Path.home()) / "dw-wizard" / "config.toml"


def config_file() -> Optional[Path]:
    """The user's config file in effect, or None when only the defaults apply."""
    if os.getenv("DWW_CONFIG"):
        return Path(os.environ["DWW_CONFIG"])
    for p in (Path.cwd() / "config.toml", user_config_path()):
        if p.is_file():
            return p
    return None


def _merge(into: dict, more: dict) -> None:
    for k, v in more.items():
        if isinstance(v, dict) and isinstance(into.get(k), dict):
            _merge(into[k], v)
        else:
            into[k] = v


@lru_cache(maxsize=1)
def settings() -> dict:
    data = {k: dict(v) for k, v in DEFAULTS.items()}
    for path in (DEFAULT_CONFIG, config_file()):
        if path is not None and path.is_file():
            with open(path, "rb") as f:
                _merge(data, tomllib.load(f))
    for (section, key), var in ENV.items():
        if os.getenv(var):
            data[section][key] = int(os.environ[var])
    return data


def create_user_config() -> Path:
    """Copy the defaults to the per-user config file (kept if it already exists)."""
    path = user_config_path()
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DEFAULT_CONFIG, path)
    return path


def sample_rows(requested: int | None = None) -> int:
    s = settings()["sample"]
    n = s["rows"] if requested is None else requested
    return max(1, min(int(n), int(s["rows_max"])))


def date_years(date_min: str | None = None, date_max: str | None = None) -> tuple[int, int]:
    """dim_date year bounds: the config range widened to cover sampled dates (YYYY-MM-DD)."""
    cfg = settings()["date_dimension"]
    start, end = int(cfg["start_year"]), int(cfg["end_year"])
    if date_min:
        start = min(start, int(date_min[:4]))
    if date_max:
        end = max(end, int(date_max[:4]))
    return start, end
