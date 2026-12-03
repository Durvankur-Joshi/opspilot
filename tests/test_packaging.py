"""Tests for package metadata, OPSPILOT_HOME paths, `opspilot init`, and CLI defaults."""

import importlib
import os
from pathlib import Path
import stat
import subprocess
import sys
import tomllib
import pytest
from rich.console import Console
import opspilot
import opspilot.__main__ as main_mod
import opspilot.config as config_mod
import opspilot.session as session_mod
from opspilot.session import Session
from opspilot.ui import TerminalUI


def test_version_constant_and_cli_version_flag():
    assert opspilot.__version__ == "0.1.0"
    res = subprocess.run(
        [sys.executable, "-m", "opspilot", "--version"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0
    assert res.stdout.strip() == "opspilot 0.1.0"


def test_cmd_init_saves_key_with_restricted_permissions(tmp_path: Path, monkeypatch, capsys):
    home_dir = tmp_path / "home_opspilot"
    env_file = home_dir / ".env"
    monkeypatch.setattr(config_mod, "HOME", home_dir)
    monkeypatch.setattr(config_mod, "ENV_FILE", env_file)
    monkeypatch.setattr(main_mod.getpass, "getpass", lambda prompt="": "  AIza_test_secret_123  ")
    monkeypatch.setattr(sys, "argv", ["opspilot", "init"])

    main_mod.main()

    assert env_file.is_file()
    assert env_file.read_text(encoding="utf-8") == "GEMINI_API_KEY=AIza_test_secret_123\n"
    if os.name == "posix":
        mode = stat.S_IMODE(env_file.stat().st_mode)
        assert mode == 0o600
    out = capsys.readouterr().out
    assert str(env_file) in out

    # Empty key exits with SystemExit
    monkeypatch.setattr(main_mod.getpass, "getpass", lambda prompt="": "   ")
    with pytest.raises(SystemExit, match="No key entered"):
        main_mod.cmd_init()


def test_cli_workspace_defaults_to_current_directory(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    project = tmp_path / "my_project"
    project.mkdir()
    monkeypatch.chdir(project)

    rec = Console(record=True, width=240)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: "/end")
    monkeypatch.setattr(sys, "argv", ["opspilot"])

    main_mod.main()

    out = rec.export_text()
    assert str(project.resolve()) in out
    assert "Summary written to" in out


def test_opspilot_home_controls_sessions_dir_and_env_file(tmp_path: Path, monkeypatch):
    custom_home = tmp_path / "custom_opspilot_home"
    monkeypatch.setenv("OPSPILOT_HOME", str(custom_home))
    reloaded_cfg = importlib.reload(config_mod)
    try:
        assert reloaded_cfg.HOME == custom_home
        assert reloaded_cfg.SESSIONS_DIR == custom_home / "sessions"
        assert reloaded_cfg.ENV_FILE == custom_home / ".env"
        assert str(reloaded_cfg.SESSIONS_DIR).startswith(str(custom_home))

        monkeypatch.setattr(session_mod, "SESSIONS_DIR", reloaded_cfg.SESSIONS_DIR)
        s = Session(id="s_home_test", workspace=tmp_path, title="home")
        assert s.dir == custom_home / "sessions" / "s_home_test"
        assert s.dir.is_dir()
    finally:
        monkeypatch.delenv("OPSPILOT_HOME", raising=False)
        importlib.reload(config_mod)


def test_pyproject_toml_packaging_and_package_data_exist():
    repo_root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    assert data["project"]["name"] == "opspilot"
    assert data["project"]["dynamic"] == ["version"]
    assert data["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "opspilot.__version__"}
    assert data["project"]["scripts"]["opspilot"] == "opspilot.__main__:main"

    pkg_data = data["tool"]["setuptools"]["package-data"]["opspilot"]
    assert "prompts/*.md" in pkg_data
    assert "web/*.html" in pkg_data
    assert (repo_root / "opspilot" / "prompts" / "system.md").is_file()
    assert (repo_root / "opspilot" / "prompts" / "reviewer.md").is_file()
    assert (repo_root / "opspilot" / "web" / "index.html").is_file()
    assert (repo_root / "opspilot" / "web" / "__init__.py").is_file()
