"""Tests for /end summary.md generation and session status='ended'."""

import json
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
from opspilot.session import Change, Session
from opspilot.tools import apply_change, reject_change
from opspilot.ui import TerminalUI


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Create a tiny workspace for end/summary tests."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return ws


def _usage() -> types.GenerateContentResponseUsageMetadata:
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=500,
        candidates_token_count=100,
        total_token_count=600,
    )


def _chunk(parts=None, finish_reason=None):
    content = types.Content(role="model", parts=parts) if parts is not None else None
    return SimpleNamespace(
        usage_metadata=_usage(),
        candidates=[SimpleNamespace(finish_reason=finish_reason, content=content)],
    )


def test_end_writes_summary_and_marks_ended(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(
        id="s_20261202_184500",
        workspace=workspace,
        title="Fix calc add",
        started_at="2026-12-02 18:45:00",
    )
    ui = TerminalUI(Console(quiet=True))
    step = {"n": 0}

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            step["n"] += 1
            if step["n"] == 1:
                yield _chunk(
                    parts=[
                        types.Part(function_call=types.FunctionCall(id="1", name="read_file", args={"path": "calc.py"})),
                        types.Part(
                            function_call=types.FunctionCall(
                                id="2",
                                name="propose_edit",
                                args={
                                    "path": "calc.py",
                                    "old_text": "    return a - b",
                                    "new_text": "    return a + b",
                                    "reason": "Fix addition",
                                },
                            )
                        ),
                    ]
                )
                yield _chunk(finish_reason="STOP")
            elif step["n"] == 2:
                yield _chunk(parts=[types.Part(text="### Summary\n\nProposed c1.")])
                yield _chunk(finish_reason="STOP")
            else:
                yield _chunk(parts=[types.Part(text="### Summary\n\nFollow-up complete.")])
                yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        loop_mod.run_turn(s, "Fix calc.py", ui=ui)
        s.changes["c2"] = Change("c2", "calc.py", "def add(a, b):", "def sum2(a, b):", "Rename")
        assert apply_change(s, "c1") == "c1 applied"
        assert reject_change(s, "c2", "keep old API") == "c2 rejected"
        loop_mod.run_turn(s, "Any risks?", ui=ui)

    summary_path = s.end()
    assert summary_path == s.dir / "summary.md"
    assert summary_path.exists()
    assert not list(s.dir.glob("*.tmp"))

    text = summary_path.read_text(encoding="utf-8")
    assert "Fix calc add" in text
    assert str(workspace) in text
    assert "2026-12-02 18:45:00" in text
    assert "**Status:** ended" in text
    assert "**Turns:** 2" in text
    assert "**Tool calls:** 2" in text
    assert "| c1 | `calc.py` | accepted | Fix addition |  |" in text
    assert "| c2 | `calc.py` | rejected | Rename | keep old API |" in text

    meta = Session.load_meta(s.dir)
    assert meta["status"] == "ended"
    assert meta["started_at"] == "2026-12-02 18:45:00"

    reloaded = Session.load(s.id)
    assert reloaded.status == "ended"


def test_cli_end_writes_summary_while_eof_leaves_active(tmp_path: Path, workspace: Path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", sessions_dir)

    # 1. Explicit /end marks ended and writes summary.md
    rec1 = Console(record=True, width=200)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec1))
    monkeypatch.setattr(TerminalUI, "prompt", lambda self: "/end")
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(workspace), "--title", "explicit end"])
    main_mod.main()

    dirs = sorted(p for p in sessions_dir.iterdir() if p.is_dir())
    assert len(dirs) == 1
    d1 = dirs[0]
    assert (d1 / "summary.md").exists()
    assert Session.load_meta(d1)["status"] == "ended"
    assert "Summary written to" in rec1.export_text()

    # 2. EOFError leaves session active without writing summary.md
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions_eof")
    rec2 = Console(record=True, width=200)
    monkeypatch.setattr(main_mod, "TerminalUI", lambda: TerminalUI(rec2))

    def fake_run_turn(session, user_text, ui=None):
        session.spent_usd += 0.01
        session.save()
        return "ok"

    prompts = iter(["Hello"])

    def prompt_then_eof(self):
        try:
            return next(prompts)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr(TerminalUI, "prompt", prompt_then_eof)
    monkeypatch.setattr(main_mod, "run_turn", fake_run_turn)
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(workspace), "--title", "eof close"])
    main_mod.main()

    eof_dirs = [p for p in (tmp_path / "sessions_eof").iterdir() if p.is_dir()]
    assert len(eof_dirs) == 1
    d2 = eof_dirs[0]
    assert not (d2 / "summary.md").exists()
    assert Session.load_meta(d2)["status"] == "active"


def test_build_summary_empty_and_table_escaping(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_escape", workspace=workspace, title="escape")
    assert "No changes proposed." in s.build_summary()

    s.changes["c1"] = Change(
        "c1",
        "a|b.py",
        "old",
        "new",
        "line1\nline2 | piped",
        status="rejected",
        note="bad | idea\nfix",
    )
    summary = s.build_summary()
    assert "| c1 | `a\\|b.py` | rejected | line1 line2 \\| piped | bad \\| idea fix |" in summary


def test_legacy_audit_counts_without_turn_event(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(
        id="s_20261202_170000",
        workspace=workspace,
        title="legacy",
        messages=[
            types.Content(role="user", parts=[types.Part.from_text(text="turn 1")]),
            types.Content(role="model", parts=[types.Part.from_text(text="ans 1")]),
            types.Content(role="user", parts=[types.Part.from_text(text="turn 2")]),
            types.Content(role="model", parts=[types.Part.from_text(text="ans 2")]),
        ],
    )
    (s.dir / "audit.jsonl").write_text(
        "\n".join([
            json.dumps({"t": 1.0, "event": "model"}),
            json.dumps({"t": 2.0, "event": "tool", "name": "read_file"}),
            "not valid json",
            json.dumps({"t": 3.0, "event": "model"}),
            json.dumps({"t": 4.0, "event": "tool", "name": "search"}),
            json.dumps({"t": 5.0, "event": "model"}),
        ]) + "\n",
        encoding="utf-8",
    )
    counts = s.audit_counts()
    assert counts == {"turns": 2, "model_calls": 3, "tool_calls": 2}
