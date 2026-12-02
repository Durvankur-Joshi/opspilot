"""Tests for load_session, CLI `resume <id>`, and in-CLI `/resume <id>`."""

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from google.genai import types
from rich.console import Console
import opspilot.__main__ as main_mod
import opspilot.loop as loop_mod
import opspilot.session as session_mod
from opspilot.session import Change, Session, load_session
from opspilot.tools import apply_change
from opspilot.ui import TerminalUI


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Create a tiny workspace for resume tests."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return ws


def _seed_saved_session(workspace: Path, session_id: str = "s_20261202_171525") -> Session:
    s = Session(
        id=session_id,
        workspace=workspace,
        title="fix add",
        messages=[
            types.Content(role="user", parts=[types.Part.from_text(text="Fix calc.py")]),
            types.Content(role="model", parts=[types.Part.from_text(text="### Summary\n\nProposed c1.")]),
        ],
        changes={
            "c1": Change("c1", "calc.py", "    return a - b", "    return a + b", "Fix addition", status="accepted"),
        },
        spent_usd=0.05,
        pending_notes=["[review] c1 applied"],
    )
    s.save()
    return s


def test_load_session_and_reject_missing_or_traversal(tmp_path: Path, workspace: Path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", sessions_dir)
    saved = _seed_saved_session(workspace)

    # Create a decoy meta.json outside SESSIONS_DIR to verify path-traversal rejection.
    outside = tmp_path / "escape"
    outside.mkdir()
    (outside / "meta.json").write_text('{"id":"escape","workspace":"."}', encoding="utf-8")

    loaded = load_session(saved.id)
    assert loaded.id == saved.id
    assert loaded.workspace == workspace
    assert loaded.changes == saved.changes
    assert loaded.messages == saved.messages
    assert loaded.spent_usd == pytest.approx(0.05)

    with pytest.raises(FileNotFoundError):
        load_session("s_does_not_exist")
    with pytest.raises(FileNotFoundError):
        load_session("../escape")
    with pytest.raises(FileNotFoundError):
        load_session(".")


def test_cli_resume_subcommand_without_workspace(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    saved = _seed_saved_session(workspace)

    rec = Console(record=True, width=100)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))

    prompts = iter(["what did we change?", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))

    seen = []

    def fake_run_turn(session, user_text, ui=None):
        seen.append((session.id, session.workspace, len(session.messages), session.spent_usd, user_text))
        return "turn done"

    monkeypatch.setattr(main_mod, "run_turn", fake_run_turn)
    monkeypatch.setattr(sys, "argv", ["opspilot", "resume", saved.id])

    main_mod.main()

    output = rec.export_text()
    assert "(resumed)" in output
    assert "2 messages" in output
    assert "1 changes" in output
    assert seen == [(saved.id, workspace, 2, 0.05, "what did we change?")]


def test_cli_default_start_without_subcommand_still_works(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    rec = Console(record=True, width=240)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: "/end")
    monkeypatch.setattr(sys, "argv", ["opspilot", "--workspace", str(workspace)])

    main_mod.main()

    output = rec.export_text()
    assert str(workspace.resolve()) in output
    assert "Session ended." in output


def test_missing_workspace_errors_on_cli_and_repl_resume(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    saved = _seed_saved_session(workspace)

    # Delete workspace after saving session
    shutil.rmtree(workspace)

    # 1. CLI `resume <id>` exits 1 with clear error
    rec_cli = Console(record=True, width=100)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec_cli))
    monkeypatch.setattr(sys, "argv", ["opspilot", "resume", saved.id])
    with pytest.raises(SystemExit) as exc:
        main_mod.main()
    assert exc.value.code == 1
    assert "Workspace folder no longer exists" in rec_cli.export_text()

    # 2. REPL `/resume <id>` prints error and keeps current session active
    other_ws = tmp_path / "other_ws"
    other_ws.mkdir()
    rec_repl = Console(record=True, width=100)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec_repl))
    prompts = iter([f"/resume {saved.id}", "still here", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))

    seen_workspaces = []
    monkeypatch.setattr(
        main_mod,
        "run_turn",
        lambda session, user_text, ui=None: seen_workspaces.append(session.workspace) or "ok",
    )
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(other_ws)])

    main_mod.main()

    assert "Workspace folder no longer exists" in rec_repl.export_text()
    assert seen_workspaces == [other_ws.resolve()]


def test_repl_resume_switches_session_and_shows_changes(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    saved = _seed_saved_session(workspace)

    other_ws = tmp_path / "other_ws"
    other_ws.mkdir()
    rec = Console(record=True, width=100)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))

    prompts = iter([f"/resume {saved.id}", "/changes", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(other_ws)])

    main_mod.main()

    output = rec.export_text()
    assert "(resumed)" in output
    assert "accepted c1 calc.py: Fix addition" in output


def test_stale_change_protected_across_resume(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_stale", workspace=workspace, title="stale")
    s.changes["c1"] = Change(
        "c1",
        "calc.py",
        "    return a - b",
        "    return a + b",
        "Fix addition",
        status="pending",
    )
    s.save()

    # Hand-edit the file between sessions
    manual_content = "def add(a, b):\n    return a * b\n"
    (workspace / "calc.py").write_text(manual_content, encoding="utf-8")

    resumed = load_session("s_stale")
    msg = apply_change(resumed, "c1")
    assert "stale" in msg
    assert resumed.changes["c1"].status == "failed"
    assert (workspace / "calc.py").read_text(encoding="utf-8") == manual_content


def test_session_cap_continues_across_resume(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(
        id="s_cap",
        workspace=workspace,
        title="cap",
        spent_usd=loop_mod.SESSION_CAP_USD,
    )
    s.save()

    resumed = load_session("s_cap")
    assert resumed.spent_usd == pytest.approx(loop_mod.SESSION_CAP_USD)

    ui = TerminalUI(Console(quiet=True))
    ret = loop_mod.run_turn(resumed, "Continue working", ui=ui)
    assert "budget_exceeded" in ret
