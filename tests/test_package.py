"""Packaging: settings layers, the dw-wizard command, and files shipped in the package."""
from pathlib import Path

import pytest

from dwwizard import __version__, cli, config

PKG = Path(config.__file__).resolve().parent


@pytest.fixture
def clean_config(tmp_path, monkeypatch):
    """No config file or env overrides; per-user folder inside tmp_path."""
    for var in ("DWW_CONFIG", "DWW_SAMPLE_ROWS", "DWW_SAMPLE_ROWS_MAX"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)
    config.settings.cache_clear()
    yield tmp_path
    config.settings.cache_clear()


def test_shipped_files_exist():
    assert (PKG / "default_config.toml").is_file()
    assert (PKG / "samples" / "logistics_schema.csv").is_file()
    assert len(list((PKG / "samples" / "logistics_data").glob("*.csv"))) >= 9


def test_defaults_only(clean_config):
    assert config.config_file() is None
    assert config.settings()["sample"]["rows"] == 100
    assert "llm" in config.settings()          # comes from default_config.toml


def test_cwd_file_overrides_one_key(clean_config):
    (clean_config / "config.toml").write_text("[sample]\nrows = 250\n")
    s = config.settings()
    assert config.config_file() == clean_config / "config.toml"
    assert s["sample"]["rows"] == 250 and s["sample"]["rows_max"] == 10000   # merged, not replaced


def test_env_beats_files(clean_config, monkeypatch):
    (clean_config / "config.toml").write_text("[sample]\nrows = 250\n")
    monkeypatch.setenv("DWW_SAMPLE_ROWS", "40")
    assert config.settings()["sample"]["rows"] == 40


def test_dww_config_beats_cwd(clean_config, monkeypatch):
    (clean_config / "config.toml").write_text("[sample]\nrows = 250\n")
    other = clean_config / "other.toml"
    other.write_text("[sample]\nrows = 7\n")
    monkeypatch.setenv("DWW_CONFIG", str(other))
    assert config.settings()["sample"]["rows"] == 7


def test_config_command_creates_user_file_once(clean_config, capsys):
    assert cli.main(["config"]) == 0
    path = config.user_config_path()
    assert path.is_file() and str(path) in capsys.readouterr().out
    path.write_text("[sample]\nrows = 55\n")
    cli.main(["config"])                              # keeps the edited file
    assert path.read_text() == "[sample]\nrows = 55\n"
    config.settings.cache_clear()
    assert config.settings()["sample"]["rows"] == 55


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0 and __version__ in capsys.readouterr().out


def test_free_port_skips_busy_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert cli.free_port("127.0.0.1", busy) != busy
