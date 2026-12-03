"""Tests for 429 rate-limit retry handling in opspilot.loop."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from google.genai import errors, types
from rich.console import Console
import opspilot.loop as loop_mod
import opspilot.session as session_mod
from opspilot.session import Session
from opspilot.ui import TerminalUI


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Create a tiny workspace for retry tests."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return ws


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


def test_retry_wait_parses_delay_or_defaults():
    e_dec = errors.ClientError(429, {"error": {"message": "Quota exceeded. Please retry in 12.5s."}})
    e_int = errors.ClientError(429, {"error": {"message": "RETRY IN 7s"}})
    e_missing = errors.ClientError(429, {"error": {"message": "Resource exhausted"}})

    assert loop_mod._retry_wait(e_dec) == pytest.approx(13.5)
    assert loop_mod._retry_wait(e_int) == pytest.approx(8.0)
    assert loop_mod._retry_wait(e_missing) == pytest.approx(20.0)


def test_run_turn_retries_on_429_then_succeeds(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_retry_ok", workspace=workspace, title="retry test")
    rec = Console(record=True, width=120)
    ui = TerminalUI(rec)

    attempts = {"n": 0}
    sleeps: list[float] = []

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise errors.ClientError(429, {"error": {"message": "Quota exceeded. Please retry in 12.5s."}})
            yield _chunk(parts=[types.Part.from_text(text="### Summary\n\nRecovered after retry.")])
            yield _chunk(finish_reason="STOP")

    with (
        patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())),
        patch.object(loop_mod.time, "sleep", side_effect=sleeps.append),
    ):
        ret = loop_mod.run_turn(s, "Hello", ui=ui)

    assert attempts["n"] == 2
    assert sleeps == [pytest.approx(13.5)]
    assert "turn done:" in ret

    out = rec.export_text()
    assert "Rate limited. Waiting 14s then retrying..." in out
    assert "Recovered after retry." in out

    loaded = Session.load_messages(s.dir)
    assert loaded == s.messages
    assert [m.role for m in loaded] == ["user", "model"]
    assert loaded[1].parts[0].text == "### Summary\n\nRecovered after retry."


def test_run_turn_does_not_retry_non_429_client_error(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_non_429", workspace=workspace, title="non 429")
    ui = TerminalUI(Console(quiet=True))

    attempts = {"n": 0}
    sleeps: list[float] = []

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            attempts["n"] += 1
            raise errors.ClientError(400, {"error": {"message": "Invalid argument"}})
            yield  # pragma: no cover

    with (
        patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())),
        patch.object(loop_mod.time, "sleep", side_effect=sleeps.append),
    ):
        with pytest.raises(errors.ClientError) as exc:
            loop_mod.run_turn(s, "Hello", ui=ui)

    assert exc.value.code == 400
    assert attempts["n"] == 1
    assert sleeps == []


def test_run_turn_reraises_after_exhausting_max_retries(tmp_path: Path, workspace: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    s = Session(id="s_exhaust", workspace=workspace, title="exhaust")
    ui = TerminalUI(Console(quiet=True))

    attempts = {"n": 0}
    sleeps: list[float] = []

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            attempts["n"] += 1
            raise errors.ClientError(429, {"error": {"message": "Rate limited"}})
            yield  # pragma: no cover

    with (
        patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())),
        patch.object(loop_mod.time, "sleep", side_effect=sleeps.append),
    ):
        with pytest.raises(errors.ClientError) as exc:
            loop_mod.run_turn(s, "Hello", ui=ui)

    assert exc.value.code == 429
    assert attempts["n"] == loop_mod.MAX_RETRIES + 1
    assert sleeps == [20.0] * loop_mod.MAX_RETRIES
