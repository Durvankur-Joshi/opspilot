"""Tests for /sessions listing, safe apply_change errors, and run_turn CLI recovery."""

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
from opspilot.session import Change, Session, list_sessions
from opspilot.tools import apply_change
from opspilot.ui import TerminalUI


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Create a tiny workspace for improvement tests."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return ws


def test_list_sessions_and_cli_rendering(tmp_path: Path, workspace: Path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", sessions_dir)

    # 1. Empty SESSIONS_DIR
    assert list_sessions() == []
    rec_empty = Console(record=True, width=120)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec_empty))
    monkeypatch.setattr(sys, "argv", ["opspilot", "sessions"])
    main_mod.main()
    assert "No saved sessions found." in rec_empty.export_text()

    # 2. Multiple saved sessions + corrupt directory skipped
    s_old = Session(
        id="s_20261201_100000",
        workspace=workspace,
        title="Older session",
        spent_usd=0.05,
        status="ended",
        started_at="2026-12-01 10:00:00",
    )
    s_old.save_meta()

    s_new = Session(
        id="s_20261202_210000",
        workspace=workspace,
        title="Newer session",
        spent_usd=0.12,
        status="active",
        started_at="2026-12-02 21:00:00",
    )
    s_new.save_meta()

    corrupt_dir = sessions_dir / "s_corrupt"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "meta.json").write_text("{not valid json", encoding="utf-8")

    items = list_sessions()
    assert [i["id"] for i in items] == ["s_20261202_210000", "s_20261201_100000"]
    assert items[0]["title"] == "Newer session"
    assert items[0]["spent_usd"] == pytest.approx(0.12)
    assert items[0]["status"] == "active"
    assert items[1]["status"] == "ended"

    # 3. `python -m opspilot sessions` and in-CLI `/sessions`
    rec_cli = Console(record=True, width=220)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec_cli))
    monkeypatch.setattr(sys, "argv", ["opspilot", "sessions"])
    main_mod.main()
    cli_out = rec_cli.export_text()
    assert cli_out.index("s_20261202_210000") < cli_out.index("s_20261201_100000")
    assert "Newer session" in cli_out
    assert "$0.12" in cli_out
    assert "ended" in cli_out

    rec_repl = Console(record=True, width=220)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec_repl))
    prompts = iter(["/sessions", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))
    monkeypatch.setattr(sys, "argv", ["opspilot", "resume", "s_20261202_210000"])
    main_mod.main()
    repl_out = rec_repl.export_text()
    assert "s_20261202_210000 (current)" in repl_out
    assert "Older session" in repl_out


def test_apply_change_handles_deleted_file_and_tool_error_without_crashing_cli(
    tmp_path: Path, workspace: Path, monkeypatch
):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", sessions_dir)

    # Direct ToolError test (path escape & blocked file)
    s_err = Session(id="s_tool_err", workspace=workspace, title="err")
    s_err.changes["c_escape"] = Change("c_escape", "../outside.py", "a", "b", "Escape")
    s_err.changes["c_blocked"] = Change("c_blocked", ".env", "", "SECRET=1\n", "Blocked")
    res_escape = apply_change(s_err, "c_escape")
    res_blocked = apply_change(s_err, "c_blocked")
    assert res_escape.startswith("c_escape failed: ToolError:")
    assert s_err.changes["c_escape"].status == "failed"
    assert "ToolError:" in s_err.changes["c_escape"].note
    assert res_blocked.startswith("c_blocked failed: ToolError:")
    assert s_err.changes["c_blocked"].status == "failed"

    # Deleted file before /accept inside CLI does not crash session
    rec = Console(record=True, width=200)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))

    prompts = iter(["Propose fix", "/accept c1", "/changes", "/end"])

    def fake_run_turn(session, user_text, ui=None):
        session.changes["c1"] = Change(
            "c1",
            "calc.py",
            "    return a - b",
            "    return a + b",
            "Fix addition",
        )
        session.save()
        # Delete the file after proposal, before /accept
        (workspace / "calc.py").unlink()
        return "ok"

    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))
    monkeypatch.setattr(main_mod, "run_turn", fake_run_turn)
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(workspace), "--title", "del test"])
    main_mod.main()

    out = rec.export_text()
    assert "c1 failed: FileNotFoundError:" in out
    assert "failed c1 calc.py: Fix addition" in out

    session_dirs = [p for p in sessions_dir.iterdir() if p.is_dir()]
    assert len(session_dirs) == 1
    reloaded = Session.load(session_dirs[0].name)
    assert reloaded.changes["c1"].status == "failed"
    assert "FileNotFoundError:" in reloaded.changes["c1"].note


def test_cli_recovers_and_reloads_saved_state_on_run_turn_error(
    tmp_path: Path, workspace: Path, monkeypatch
):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", sessions_dir)

    # Seed an existing saved session with 1 completed turn
    orig = Session(
        id="s_recover",
        workspace=workspace,
        title="recover",
        messages=[
            types.Content(role="user", parts=[types.Part.from_text(text="Turn 1")]),
            types.Content(role="model", parts=[types.Part.from_text(text="Reply 1")]),
        ],
        spent_usd=0.02,
    )
    orig.save()

    rec = Console(record=True, width=200)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))
    prompts = iter(["Failing turn", "Recovered turn", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))

    calls = {"n": 0}
    seen_histories = []

    def flaky_run_turn(session, user_text, ui=None):
        calls["n"] += 1
        seen_histories.append((user_text, len(session.messages), [m.role for m in session.messages]))
        if calls["n"] == 1:
            # Simulate loop mutating in-memory messages before raising a network error
            session.messages.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))
            session.messages.append(
                types.Content(
                    role="model",
                    parts=[types.Part(function_call=types.FunctionCall(id="x", name="read_file", args={"path": "calc.py"}))],
                )
            )
            raise ConnectionError("network timeout")
        session.messages.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))
        session.messages.append(types.Content(role="model", parts=[types.Part.from_text(text="Reply 2")]))
        session.save()
        return "ok"

    monkeypatch.setattr(main_mod, "run_turn", flaky_run_turn)
    monkeypatch.setattr(sys, "argv", ["opspilot", "resume", orig.id])
    main_mod.main()

    out = rec.export_text()
    assert "Turn failed (ConnectionError: network timeout). Restored last saved state." in out
    # Next turn must receive the clean 2-message saved history, NOT the dangling 4-message mutated list
    assert seen_histories == [
        ("Failing turn", 2, ["user", "model"]),
        ("Recovered turn", 2, ["user", "model"]),
    ]
    final = Session.load(orig.id)
    assert len(final.messages) == 4
    assert final.messages[-1].parts[0].text == "Reply 2"


def test_cli_recovers_cleanly_when_first_turn_fails_before_save(
    tmp_path: Path, workspace: Path, monkeypatch
):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    rec = Console(record=True, width=200)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec))
    prompts = iter(["Turn 1 fails", "Turn 2 succeeds", "/end"])
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))

    calls = {"n": 0}
    seen_lengths = []

    def flaky_first_turn(session, user_text, ui=None):
        calls["n"] += 1
        seen_lengths.append(len(session.messages))
        if calls["n"] == 1:
            session.messages.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))
            raise RuntimeError("rate limit 429")
        session.messages.append(types.Content(role="user", parts=[types.Part.from_text(text=user_text)]))
        session.messages.append(types.Content(role="model", parts=[types.Part.from_text(text="OK")]))
        session.save()
        return "ok"

    monkeypatch.setattr(main_mod, "run_turn", flaky_first_turn)
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(workspace)])
    main_mod.main()

    out = rec.export_text()
    assert "Turn failed (RuntimeError: rate limit 429). Restored last saved state." in out
    assert seen_lengths == [0, 0]
