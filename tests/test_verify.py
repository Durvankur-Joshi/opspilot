"""Tests for staged workspace verification (/verify and verify_changes)."""

import sys
import time
from pathlib import Path
import pytest
from rich.console import Console
import opspilot.__main__ as main_mod
import opspilot.session as session_mod
from opspilot.session import Session
from opspilot.tools import DISPATCH, ToolError, propose_edit, run_verification, verify_changes
from opspilot.ui import TerminalUI


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    """Capture exact relative-path -> raw bytes snapshot of a directory tree."""
    snap: dict[str, bytes] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_symlink():
            snap[rel] = f"SYMLINK->{p.readlink()}".encode("utf-8")
        elif p.is_file():
            snap[rel] = p.read_bytes()
    return snap


@pytest.fixture()
def calc_session(tmp_path: Path) -> Session:
    """Create a fixture project with one passing test and one failing test."""
    ws = tmp_path / "calc_ws"
    ws.mkdir()
    (ws / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    (ws / "test_calc.py").write_text(
        "from calc import add, mul\n\n"
        "def test_add():\n    assert add(2, 3) == 5\n\n"
        "def test_mul():\n    assert mul(2, 3) == 6\n",
        encoding="utf-8",
    )
    return Session(id="s_verify", workspace=ws, title="verify calc")


def test_verify_fix_classified_fixed_and_workspace_untouched(calc_session: Session):
    before = _snapshot_tree(calc_session.workspace)
    propose_edit(calc_session, "calc.py", "    return a - b", "    return a + b", "Fix add")

    report = run_verification(calc_session)
    assert report.status == "ok"
    assert report.tested_ids == ["c1"]
    assert any("test_add" in t for t in report.fixed)
    assert any("test_mul" in t for t in report.unchanged)
    assert report.newly_broken == []
    assert report.still_failing == []

    # Real workspace and real change queue are completely unchanged
    assert _snapshot_tree(calc_session.workspace) == before
    assert calc_session.changes["c1"].status == "pending"

    tool_out = DISPATCH["verify_changes"](calc_session)
    assert "status: ok" in tool_out
    assert "fixed:" in tool_out
    assert _snapshot_tree(calc_session.workspace) == before


def test_verify_regression_classified_newly_broken(calc_session: Session):
    propose_edit(calc_session, "calc.py", "    return a * b", "    return a + b", "Break mul")

    report = run_verification(calc_session)
    assert report.status == "regressions"
    assert any("test_mul" in t for t in report.newly_broken)
    assert any("test_add" in t for t in report.still_failing)
    assert report.fixed == []


def test_verify_isolates_culprit_among_multiple_pending_changes(
    calc_session: Session, monkeypatch
):
    propose_edit(calc_session, "calc.py", "    return a - b", "    return a + b", "Good fix")
    propose_edit(calc_session, "calc.py", "    return a * b", "    return 0", "Bad edit")

    report = run_verification(calc_session)
    assert report.status == "regressions"
    assert any("test_mul" in t for t in report.newly_broken)
    assert "c2" in report.culprits
    assert "c1" not in report.culprits
    assert any("test_mul" in t for t in report.culprits["c2"])
    assert report.isolation_truncated is False

    # Verify isolation honors max-isolate cap
    monkeypatch.setattr("opspilot.tools.verify.VERIFY_MAX_ISOLATE_CHANGES", 1)
    report_capped = run_verification(calc_session)
    assert report_capped.isolation_truncated is True
    assert "c2" not in report_capped.culprits


def test_verify_skips_blocked_files_symlinks_and_strips_secret_env(
    tmp_path: Path, monkeypatch
):
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")

    ws = tmp_path / "sec_ws"
    ws.mkdir()
    (ws / ".env").write_text("GEMINI_API_KEY=real\n", encoding="utf-8")
    (ws / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
    (ws / ".env.example").write_text("EXAMPLE=1\n", encoding="utf-8")
    (ws / "secret.key").write_text("KEYDATA\n", encoding="utf-8")
    (ws / "cert.pem").write_text("PEMDATA\n", encoding="utf-8")
    (ws / "credentials.json").write_text("{}\n", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (ws / "ext_link.txt").symlink_to(outside)

    (ws / "app.py").write_text("VAL = 1\n", encoding="utf-8")
    (ws / "test_security.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "from app import VAL\n\n"
        "def test_env_and_files():\n"
        "    for name in ['.env', '.env.local', 'secret.key', 'cert.pem', 'credentials.json', '.git']:\n"
        "        assert not Path(name).exists(), f'{name} should not be copied'\n"
        "    assert Path('.env.example').exists()\n"
        "    for k in os.environ:\n"
        "        upper = k.upper()\n"
        "        for bad in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD'):\n"
        "            assert bad not in upper, f'secret env leaked: {k}'\n"
        "    assert VAL == 2\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("GEMINI_API_KEY", "secret-gemini-key")
    monkeypatch.setenv("MY_API_TOKEN", "secret-token")
    monkeypatch.setenv("APP_SECRET", "secret-val")
    monkeypatch.setenv("DB_PASSWORD", "secret-pw")

    s = Session(id="s_sec", workspace=ws, title="sec")
    propose_edit(s, "app.py", "VAL = 1", "VAL = 2", "Update VAL")

    report = run_verification(s)
    assert report.status == "ok", report.format_text()
    assert any("test_env_and_files" in t for t in report.fixed)


def test_verify_timeout_returns_clear_result_without_hanging(tmp_path: Path):
    ws = tmp_path / "slow_ws"
    ws.mkdir()
    (ws / "mod.py").write_text("DELAY = 0.0\n", encoding="utf-8")
    (ws / "test_slow.py").write_text(
        "import time\n"
        "from mod import DELAY\n\n"
        "def test_sleep():\n"
        "    time.sleep(DELAY)\n"
        "    assert True\n",
        encoding="utf-8",
    )
    s = Session(id="s_timeout", workspace=ws, title="timeout")
    propose_edit(s, "mod.py", "DELAY = 0.0", "DELAY = 5.0", "Slow down")

    t0 = time.monotonic()
    report = run_verification(s, timeout=1)
    elapsed = time.monotonic() - t0

    assert report.status == "timeout"
    assert "timed out" in report.message.lower()
    assert elapsed < 4.0


def test_verify_enforces_size_cap(calc_session: Session):
    propose_edit(calc_session, "calc.py", "    return a - b", "    return a + b", "Fix")
    with pytest.raises(ToolError, match="exceeds size cap"):
        run_verification(calc_session, max_bytes=10)


def test_verify_baseline_collection_failure_reports_could_not_verify(tmp_path: Path):
    ws = tmp_path / "env_ws"
    ws.mkdir()
    (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
    (ws / "test_needs_env.py").write_text(
        "import os\n"
        "assert os.environ['REQUIRED_DB_URL']\n\n"
        "def test_ok():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    s = Session(id="s_unverifiable", workspace=ws, title="needs env")
    propose_edit(s, "app.py", "X = 1", "X = 2", "Edit X")

    report = run_verification(s)
    assert report.status == "could_not_verify"
    assert "could not verify" in report.message.lower()


def test_cli_verify_command_renders_panel_and_keeps_workspace_untouched(
    tmp_path: Path, calc_session: Session, monkeypatch
):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    before = _snapshot_tree(calc_session.workspace)

    rec = Console(record=True, width=120)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))

    prompts = iter(["propose fix", "/verify", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))

    def fake_run_turn(session, user_text, ui=None):
        propose_edit(session, "calc.py", "    return a - b", "    return a + b", "Fix add")
        session.save()
        return "ok"

    monkeypatch.setattr(main_mod, "run_turn", fake_run_turn)
    monkeypatch.setattr(
        sys, "argv", ["opspilot", "start", "--workspace", str(calc_session.workspace), "--title", "cli verify"]
    )

    main_mod.main()

    out = rec.export_text()
    assert "Verification Passed" in out
    assert "Fixed: 1" in out
    assert "test_add" in out
    # Still untouched because /accept was not run
    assert _snapshot_tree(calc_session.workspace) == before
