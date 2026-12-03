"""Tests for compact_old_results and turn-start history compaction."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from google.genai import types
from rich.console import Console
import opspilot.loop as loop_mod
import opspilot.session as session_mod
from opspilot.loop import compact_old_results
from opspilot.session import Session
from opspilot.ui import TerminalUI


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


def _tool_resp_msg(name: str, payload: dict) -> types.Content:
    return types.Content(
        role="user",
        parts=[types.Part(function_response=types.FunctionResponse(id=name, name=name, response=payload))],
    )


def test_compact_old_results_preserves_recent_short_errors_and_model_parts():
    sig = b"\x00\x01\xff\xfe"
    big_old = "A" * 600
    short_old = "short"
    err_old = "E" * 600
    big_recent = "B" * 600

    messages = [
        types.Content(role="user", parts=[types.Part.from_text(text="turn 1")]),
        types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(id="1", name="read_file", args={"path": "a.py"}),
                    thought_signature=sig,
                )
            ],
        ),
        _tool_resp_msg("old_big", {"result": big_old}),
        _tool_resp_msg("old_short", {"result": short_old}),
        _tool_resp_msg("old_error", {"error": err_old}),
        types.Content(role="model", parts=[types.Part(text="X" * 700, thought_signature=sig)]),
        # Last 4 messages (keep_last=4)
        types.Content(role="user", parts=[types.Part.from_text(text="turn 2")]),
        types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id="2", name="read_file", args={"path": "b.py"}))],
        ),
        _tool_resp_msg("recent_big", {"result": big_recent}),
        types.Content(role="model", parts=[types.Part.from_text(text="Done")]),
    ]

    compact_old_results(messages, keep_last=4, min_chars=500)

    # Old big result was replaced
    assert messages[2].parts[0].function_response.response == {
        "result": "[old output removed to save tokens; re-read if needed]"
    }
    # Old short result and old error were untouched
    assert messages[3].parts[0].function_response.response == {"result": short_old}
    assert messages[4].parts[0].function_response.response == {"error": err_old}
    # Model parts (including thought_signature and long text) were untouched
    assert messages[1].parts[0].thought_signature == sig
    assert messages[5].parts[0].text == "X" * 700
    assert messages[5].parts[0].thought_signature == sig
    # Recent message within keep_last was untouched
    assert messages[8].parts[0].function_response.response == {"result": big_recent}


def test_run_turn_compacts_at_start_but_not_mid_turn(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    large_content = "\n".join(f"line {i} " + ("x" * 20) for i in range(40))
    (ws / "big.py").write_text(large_content, encoding="utf-8")

    # Seed history with 6+ messages where index 1 is an old large function_response
    old_big = "OLD_" + ("z" * 700)
    s = Session(
        id="s_compact",
        workspace=ws,
        title="compact",
        messages=[
            types.Content(role="user", parts=[types.Part.from_text(text="t1")]),
            _tool_resp_msg("old_read", {"result": old_big}),
            types.Content(role="model", parts=[types.Part.from_text(text="a1")]),
            types.Content(role="user", parts=[types.Part.from_text(text="t2")]),
            types.Content(role="model", parts=[types.Part.from_text(text="a2")]),
            types.Content(role="user", parts=[types.Part.from_text(text="t3")]),
            types.Content(role="model", parts=[types.Part.from_text(text="a3")]),
            types.Content(role="user", parts=[types.Part.from_text(text="t4")]),
            types.Content(role="model", parts=[types.Part.from_text(text="a4")]),
        ],
    )

    seen_calls: list[tuple[str, str]] = []
    step = {"n": 0}

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            step["n"] += 1
            old_val = contents[1].parts[0].function_response.response["result"]
            if step["n"] == 1:
                seen_calls.append(("step1", old_val))
                fc = types.FunctionCall(id="new_1", name="read_file", args={"path": "big.py"})
                yield _chunk(parts=[types.Part(function_call=fc)])
                yield _chunk(finish_reason="STOP")
            else:
                new_val = contents[-1].parts[0].function_response.response["result"]
                seen_calls.append(("step2", new_val))
                yield _chunk(parts=[types.Part.from_text(text="### Summary\n\nRead big.py.")])
                yield _chunk(finish_reason="STOP")

    ui = TerminalUI(Console(quiet=True))
    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        loop_mod.run_turn(s, "Read big.py", ui=ui)

    # At start of turn (before step 1), old_read was compacted
    assert seen_calls[0] == ("step1", "[old output removed to save tokens; re-read if needed]")
    # Mid-turn (step 2), the newly read large output was NOT compacted
    assert seen_calls[1][0] == "step2"
    assert "line 0" in seen_calls[1][1]
    assert len(seen_calls[1][1]) > 500
