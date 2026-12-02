"""Tests for atomic Session message persistence and turn-boundary saving."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from google.genai import types
from rich.console import Console
import opspilot.loop as loop_mod
import opspilot.session as session_mod
from opspilot.session import Session
from opspilot.ui import TerminalUI


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Create a tiny workspace for loop tests."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return ws


@pytest.fixture()
def quiet_ui() -> TerminalUI:
    return TerminalUI(Console(quiet=True))


def _usage() -> types.GenerateContentResponseUsageMetadata:
    return types.GenerateContentResponseUsageMetadata(
        prompt_token_count=100,
        candidates_token_count=20,
        total_token_count=120,
    )


def _chunk(parts=None, finish_reason=None):
    content = types.Content(role="model", parts=parts) if parts is not None else None
    return SimpleNamespace(
        usage_metadata=_usage(),
        candidates=[SimpleNamespace(finish_reason=finish_reason, content=content)],
    )


def _ends_with_unanswered_call(messages: list[types.Content]) -> bool:
    return bool(messages and messages[-1].role == "model" and any(p.function_call for p in messages[-1].parts))


def test_messages_round_trip_with_binary_thought_signature(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    sig = b"\x00\x01\xff\xfe\x80sig"
    s = Session(id="s_roundtrip", workspace=workspace, title="rt")
    s.messages = [
        types.Content(role="user", parts=[types.Part.from_text(text="Check calc.py")]),
        types.Content(
            role="model",
            parts=[
                types.Part(text="thinking...", thought=True),
                types.Part(
                    function_call=types.FunctionCall(id="call_1", name="read_file", args={"path": "calc.py"}),
                    thought_signature=sig,
                ),
            ],
        ),
        types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id="call_1",
                        name="read_file",
                        response={"result": "1\tdef add(a, b):"},
                    )
                )
            ],
        ),
        types.Content(role="model", parts=[types.Part(text="### Summary\n\nLooks good.", thought_signature=sig)]),
    ]

    saved_path = s.save_messages()
    assert saved_path == s.dir / "messages.json"
    assert not list(s.dir.glob("*.tmp"))

    loaded = Session.load_messages(s.dir)
    assert loaded == s.messages
    assert isinstance(loaded[1].parts[1].thought_signature, bytes)
    assert loaded[1].parts[1].thought_signature == sig
    assert isinstance(loaded[3].parts[0].thought_signature, bytes)
    assert loaded[3].parts[0].thought_signature == sig


def test_atomic_save_preserves_previous_file_on_replace_failure(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_atomic", workspace=workspace, title="atomic")
    s.messages = [types.Content(role="user", parts=[types.Part.from_text(text="first")])]
    path = s.save_messages()
    original_bytes = path.read_bytes()

    s.messages.append(types.Content(role="model", parts=[types.Part.from_text(text="second")]))
    with patch.object(os, "replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            s.save_messages()

    assert path.read_bytes() == original_bytes
    assert not list(s.dir.glob("*.tmp"))


def test_run_turn_saves_after_multi_step_turn(tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_normal", workspace=workspace, title="normal")
    sig = b"\x00\xab\xcd"
    step = {"n": 0}

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            step["n"] += 1
            if step["n"] == 1:
                fc = types.FunctionCall(id="c1", name="read_file", args={"path": "calc.py"})
                yield _chunk(parts=[types.Part(function_call=fc, thought_signature=sig)])
                yield _chunk(finish_reason="STOP")
            else:
                yield _chunk(parts=[types.Part(text="### Summary\n\nDefines `add`.", thought_signature=sig)])
                yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        loop_mod.run_turn(s, "Inspect calc.py", ui=quiet_ui)

    assert (s.dir / "messages.json").exists()
    loaded = Session.load_messages(s.dir)
    assert loaded == s.messages
    assert not _ends_with_unanswered_call(loaded)


def test_mid_turn_crash_does_not_overwrite_saved_messages(tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_crash", workspace=workspace, title="crash")
    s.messages = [
        types.Content(role="user", parts=[types.Part.from_text(text="hi")]),
        types.Content(role="model", parts=[types.Part.from_text(text="hello")]),
    ]
    path = s.save_messages()
    before_text = path.read_text(encoding="utf-8")

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            fc = types.FunctionCall(id="c1", name="read_file", args={"path": "calc.py"})
            yield _chunk(parts=[types.Part(function_call=fc)])
            yield _chunk(finish_reason="STOP")

    with (
        patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())),
        patch.object(loop_mod, "run_tool", side_effect=RuntimeError("boom mid-turn")),
    ):
        with pytest.raises(RuntimeError, match="boom mid-turn"):
            loop_mod.run_turn(s, "Read calc.py", ui=quiet_ui)

    assert path.read_text(encoding="utf-8") == before_text
    loaded = Session.load_messages(s.dir)
    assert len(loaded) == 2
    assert not _ends_with_unanswered_call(loaded)


def test_early_stop_budget_exceeded_saves_messages(tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_budget", workspace=workspace, title="budget", spent_usd=loop_mod.SESSION_CAP_USD)

    ret = loop_mod.run_turn(s, "Do work", ui=quiet_ui)
    assert "budget_exceeded" in ret
    loaded = Session.load_messages(s.dir)
    assert loaded == s.messages
    assert not _ends_with_unanswered_call(loaded)


def test_early_stop_max_tokens_strips_dangling_function_call_and_saves(
    tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch
):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_maxtok", workspace=workspace, title="maxtok")

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            fc = types.FunctionCall(id="c1", name="read_file", args={"path": "calc.py"})
            yield _chunk(parts=[types.Part.from_text(text="Partial answer"), types.Part(function_call=fc)])
            yield _chunk(finish_reason="MAX_TOKENS")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        ret = loop_mod.run_turn(s, "Read calc.py", ui=quiet_ui)

    assert "max_tokens" in ret
    loaded = Session.load_messages(s.dir)
    assert loaded == s.messages
    assert not _ends_with_unanswered_call(loaded)
    assert loaded[-1].role == "model"
    assert [p.text for p in loaded[-1].parts] == ["Partial answer"]


def test_early_stop_tool_call_limit_saves_messages(tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(loop_mod, "MAX_TOOL_CALLS_PER_TURN", 1)
    s = Session(id="s_limit", workspace=workspace, title="limit")

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            fc = types.FunctionCall(id="c1", name="read_file", args={"path": "calc.py"})
            yield _chunk(parts=[types.Part(function_call=fc)])
            yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        ret = loop_mod.run_turn(s, "Read calc.py", ui=quiet_ui)

    assert "tool_call_limit" in ret
    loaded = Session.load_messages(s.dir)
    assert loaded == s.messages
    assert not _ends_with_unanswered_call(loaded)
    assert loaded[-1].role == "user"
    assert loaded[-1].parts[0].function_response.name == "read_file"


def test_load_into_new_session_and_continue_turn(tmp_path: Path, workspace: Path, quiet_ui: TerminalUI, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    orig = Session(id="s_resume", workspace=workspace, title="resume")
    sig = b"\x01\x02\xfe\xff"

    class Turn1Models:
        def generate_content_stream(self, model, contents, config):
            yield _chunk(parts=[types.Part(text="Turn 1 reply", thought_signature=sig)])
            yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=Turn1Models())):
        loop_mod.run_turn(orig, "First question", ui=quiet_ui)

    loaded = Session(
        id=orig.id,
        workspace=orig.workspace,
        title=orig.title,
        messages=Session.load_messages(orig.dir),
    )
    assert loaded.messages == orig.messages

    seen_contents = []

    class Turn2Models:
        def generate_content_stream(self, model, contents, config):
            seen_contents.append(list(contents))
            yield _chunk(parts=[types.Part(text="Turn 2 reply")])
            yield _chunk(finish_reason="STOP")

    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=Turn2Models())):
        loop_mod.run_turn(loaded, "Follow-up question", ui=quiet_ui)

    assert len(seen_contents) == 1
    sent = seen_contents[0]
    assert len(sent) == 3
    assert sent[:2] == orig.messages
    assert sent[2].role == "user"
    assert sent[2].parts[0].text == "Follow-up question"
    assert Session.load_messages(loaded.dir) == loaded.messages
