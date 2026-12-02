"""Tests for changes.json and meta.json persistence across turns and reviews."""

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
    """Create a tiny workspace for session state tests."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    return ws


@pytest.fixture()
def quiet_ui() -> TerminalUI:
    return TerminalUI(Console(quiet=True))


def _usage(prompt_tokens: int = 1000, output_tokens: int = 200) -> types.GenerateContentResponseUsageMetadata:
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt_tokens,
        candidates_token_count=output_tokens,
        total_token_count=prompt_tokens + output_tokens,
    )


def _chunk(parts=None, finish_reason=None):
    content = types.Content(role="model", parts=parts) if parts is not None else None
    return SimpleNamespace(
        usage_metadata=_usage(),
        candidates=[SimpleNamespace(finish_reason=finish_reason, content=content)],
    )


def test_changes_and_meta_round_trip(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(
        id="s_state_rt",
        workspace=workspace,
        title="state roundtrip",
        messages=[types.Content(role="user", parts=[types.Part.from_text(text="hi")])],
        changes={
            "c1": Change("c1", "calc.py", "a - b", "a + b", "Fix add", status="pending"),
            "c2": Change("c2", "a.py", "", "x = 1\n", "New file", status="accepted"),
            "c3": Change("c3", "b.py", "old", "new", "Cleanup", status="rejected", note="keep old"),
        },
        spent_usd=0.1234,
        pending_notes=["[review] c2 applied", "[review] c3 rejected: keep old"],
    )

    s.save()
    assert (s.dir / "changes.json").exists()
    assert (s.dir / "meta.json").exists()
    assert (s.dir / "messages.json").exists()
    assert not list(s.dir.glob("*.tmp"))

    loaded = Session.load(s.id)
    assert loaded.id == s.id
    assert loaded.workspace == s.workspace
    assert loaded.title == s.title
    assert loaded.spent_usd == pytest.approx(0.1234)
    assert loaded.pending_notes == ["[review] c2 applied", "[review] c3 rejected: keep old"]
    assert loaded.changes == s.changes
    assert loaded.messages == s.messages


def test_propose_accept_quit_resume_shows_accepted(tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    orig = Session(id="s_accept_resume", workspace=workspace, title="accept test")
    step = {"n": 0}

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            step["n"] += 1
            if step["n"] == 1:
                fc = types.FunctionCall(
                    id="call_1",
                    name="propose_edit",
                    args={
                        "path": "calc.py",
                        "old_text": "    return a - b",
                        "new_text": "    return a + b",
                        "reason": "Fix addition",
                    },
                )
                yield _chunk(parts=[types.Part(function_call=fc)])
                yield _chunk(finish_reason="STOP")
            else:
                yield _chunk(parts=[types.Part(text="### Summary\n\nProposed c1.")])
                yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        loop_mod.run_turn(orig, "Fix calc.py", ui=quiet_ui)

    assert orig.spent_usd > 0
    assert (orig.dir / "changes.json").exists()
    assert (orig.dir / "meta.json").exists()

    msg = apply_change(orig, "c1")
    assert msg == "c1 applied"
    orig.pending_notes.append(f"[review] {msg}")
    orig.save_state()

    resumed = Session.load(orig.id)
    assert resumed.changes["c1"].status == "accepted"
    assert resumed.spent_usd == pytest.approx(orig.spent_usd)
    assert "[review] c1 applied" in resumed.pending_notes
    assert "return a + b" in (workspace / "calc.py").read_text(encoding="utf-8")

    rec = Console(record=True, width=100)
    TerminalUI(rec).show_changes(resumed.changes)
    rendered = rec.export_text()
    assert "accepted c1 calc.py: Fix addition" in rendered


def test_reject_quit_resume_delivers_pending_note_next_turn(
    tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch
):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    orig = Session(id="s_reject_resume", workspace=workspace, title="reject test")
    orig.changes["c1"] = Change(
        "c1",
        "calc.py",
        "def add(a, b):\n    return a - b",
        "def sum_nums(a, b):\n    return a + b",
        "Rename and fix",
    )
    orig.spent_usd = 0.01
    orig.save()

    msg = reject_change(orig, "c1", "keep old signature")
    assert msg == "c1 rejected"
    orig.pending_notes.append(f"[review] {msg}: keep old signature")
    orig.save_state()

    resumed = Session.load(orig.id)
    assert resumed.changes["c1"].status == "rejected"
    assert resumed.changes["c1"].note == "keep old signature"
    assert resumed.pending_notes == ["[review] c1 rejected: keep old signature"]

    seen_contents = []

    class NextTurnModels:
        def generate_content_stream(self, model, contents, config):
            seen_contents.append(list(contents))
            yield _chunk(parts=[types.Part(text="### Summary\n\nUnderstood.")])
            yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=NextTurnModels())):
        loop_mod.run_turn(resumed, "Try again without renaming", ui=quiet_ui)

    assert len(seen_contents) == 1
    first_user_texts = [p.text for p in seen_contents[0][0].parts if p.text]
    assert "[review] c1 rejected: keep old signature" in first_user_texts
    assert "Try again without renaming" in first_user_texts

    reloaded_meta = Session.load_meta(resumed.dir)
    assert reloaded_meta["pending_notes"] == []
    assert reloaded_meta["spent_usd"] > 0.01


def test_cli_accept_and_reject_persist_immediately(tmp_path: Path, workspace: Path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", sessions_dir)

    prompts = iter([
        "Propose fixes",
        "/accept c1",
        "/reject c2 not needed",
        "/end",
    ])

    def fake_run_turn(session, user_text, ui=None):
        session.changes["c1"] = Change("c1", "calc.py", "    return a - b", "    return a + b", "Fix add")
        session.changes["c2"] = Change("c2", "calc.py", "def add(a, b):", "def add(a: int, b: int):", "Add types")
        session.spent_usd += 0.005
        session.save()
        return "turn done"

    monkeypatch.setattr(TerminalUI, "prompt", lambda self: next(prompts))
    monkeypatch.setattr(main_mod, "run_turn", fake_run_turn)
    monkeypatch.setattr(sys, "argv", ["opspilot", "start", "--workspace", str(workspace), "--title", "cli test"])

    main_mod.main()

    session_dirs = [p for p in sessions_dir.iterdir() if p.is_dir()]
    assert len(session_dirs) == 1
    loaded = Session.load(session_dirs[0].name)
    assert loaded.changes["c1"].status == "accepted"
    assert loaded.changes["c2"].status == "rejected"
    assert loaded.changes["c2"].note == "not needed"
    assert loaded.spent_usd == pytest.approx(0.005)
    assert loaded.pending_notes == [
        "[review] c1 applied",
        "[review] c2 rejected: not needed",
    ]
