"""Tests for the two-layer change reviewer (Layer A deterministic + Layer B model)."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from google.genai import types
from rich.console import Console
import opspilot.loop as loop_mod
import opspilot.session as session_mod
from opspilot.config import REVIEW_MAX_DIFF_CHARS, REVIEW_MAX_OUTPUT_TOKENS, SESSION_CAP_USD
from opspilot.reviewer import (
    LayerAFinding,
    LayerAReport,
    LayerBReview,
    ReviewReport,
    ReviewRisk,
    parse_review_json,
    review_pending_changes,
    run_deterministic_checks,
    run_model_review,
)
from opspilot.session import Change, Session
from opspilot.ui import TerminalUI


# ---------------------------------------------------------------------------
# Layer A deterministic checks
# ---------------------------------------------------------------------------


def test_layer_a_line_count_and_threshold():
    small = [Change("c1", "calc.py", "a = 1\n", "a = 2\n", "Update constant a in calc.py")]
    rep_ok = run_deterministic_checks(small, "Update calc.py", max_lines=5)
    assert rep_ok.total_lines_changed == 2
    assert not any(f.check == "large_diff" for f in rep_ok.findings)

    big_new = "\n".join(f"x_{i} = {i}" for i in range(10)) + "\n"
    big = [Change("c1", "calc.py", "x = 0\n", big_new, "Expand calc.py")]
    rep_big = run_deterministic_checks(big, "Expand calc.py", max_lines=5)
    assert rep_big.total_lines_changed > 5
    assert any(f.check == "large_diff" and f.change_id == "ALL" for f in rep_big.findings)


def test_layer_a_detects_test_deletion_weakening_and_skip_xfail():
    ch_del = Change(
        "c1",
        "tests/test_calc.py",
        "def test_a():\n    assert 1 == 1\n\ndef test_b():\n    assert 2 == 2\n",
        "def test_a():\n    assert 1 == 1\n",
        "Keep passing test in test_calc.py",
    )
    rep_del = run_deterministic_checks([ch_del], "Fix tests/test_calc.py")
    checks_del = [f.check for f in rep_del.findings]
    assert checks_del.count("test_weakening") >= 2  # deleted test + fewer asserts

    ch_skip = Change(
        "c2",
        "test_calc.py",
        "def test_a():\n    assert 1 == 2\n",
        "@pytest.mark.skip(reason='flaky')\ndef test_a():\n    assert 1 == 2\n",
        "Skip test_calc.py",
    )
    rep_skip = run_deterministic_checks([ch_skip], "Update test_calc.py")
    assert any(f.check == "test_weakening" and "skip/xfail" in f.message for f in rep_skip.findings)

    ch_xfail = Change(
        "c3",
        "test_calc.py",
        "def test_a():\n    assert 1 == 2\n",
        "@pytest.mark.xfail\ndef test_a():\n    assert 1 == 2\n",
        "Mark xfail in test_calc.py",
    )
    rep_xfail = run_deterministic_checks([ch_xfail], "Update test_calc.py")
    assert any(f.check == "test_weakening" and "skip/xfail" in f.message for f in rep_xfail.findings)


def test_layer_a_detects_config_deps_and_unmentioned_files():
    ch_cfg = Change("c1", "pyproject.toml", 'version = "0.1.0"', 'version = "0.2.0"', "Bump version")
    ch_req = Change("c2", "requirements.txt", "rich>=13", "rich>=14", "Bump rich")
    ch_other = Change("c3", "unrelated.py", "x = 1", "x = 2", "Tweak unrelated.py")

    rep = run_deterministic_checks([ch_cfg, ch_req, ch_other], "Fix bug in calc.py")
    by_id = {(f.change_id, f.check) for f in rep.findings}
    assert ("c1", "config_or_deps") in by_id
    assert ("c2", "config_or_deps") in by_id
    assert ("c1", "unmentioned_file") in by_id
    assert ("c3", "unmentioned_file") in by_id

    # No false-positive unmentioned_file when the user task names no files
    rep_general = run_deterministic_checks([ch_other], "Fix the arithmetic bug")
    assert not any(f.check == "unmentioned_file" for f in rep_general.findings)


def test_layer_a_detects_broad_except_and_noqa():
    ch1 = Change(
        "c1",
        "app.py",
        "def f():\n    return 1\n",
        "def f():\n    try:\n        return 1\n    except:\n        return 0\n",
        "Handle error in app.py",
    )
    ch2 = Change(
        "c2",
        "app.py",
        "def g():\n    return 1\n",
        "def g():\n    try:\n        return 1\n    except Exception:  # noqa: BLE001\n        return 0\n",
        "Handle exception in app.py",
    )
    rep = run_deterministic_checks([ch1, ch2], "Update app.py")
    assert any(f.change_id == "c1" and f.check == "broad_except" for f in rep.findings)
    assert any(f.change_id == "c2" and f.check == "broad_except" for f in rep.findings)
    assert any(f.change_id == "c2" and f.check == "noqa_added" for f in rep.findings)


def test_layer_a_detects_reason_mismatches_and_builds_factual_summary():
    c_empty = Change("c1", "calc.py", "a = 1", "a = 2", "  ")
    c_comment = Change("c2", "calc.py", "return a - b", "return a + b", "Comment only cleanup")
    c_wrong_file = Change("c3", "calc.py", "a = 1", "a = 2", "Update helpers.py logic")
    c_bad_ident = Change("c4", "calc.py", "a = 1", "a = 2", "Rename `nonexistent_fn`")
    c_no_test = Change("c5", "test_calc.py", "x = 1", "x = 2", "Add unit test for addition")

    rep = run_deterministic_checks([c_empty, c_comment, c_wrong_file, c_bad_ident, c_no_test], "")
    mismatch_ids = {f.change_id for f in rep.findings if f.check == "reason_mismatch"}
    assert mismatch_ids == {"c1", "c2", "c3", "c4", "c5"}
    assert "edit calc.py (+1/-1 lines)" in rep.diff_summaries["c2"]


# ---------------------------------------------------------------------------
# Layer B JSON parsing & mocked Gemini review
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"verdict": "approve", "risks": []},
        {
            "verdict": "caution",
            "risks": [
                {
                    "change_id": "c1",
                    "severity": "medium",
                    "category": "edge_case",
                    "explanation": "Does not handle None input.",
                }
            ],
        },
        {
            "verdict": "block",
            "risks": [
                {
                    "change_id": "c2",
                    "severity": "high",
                    "category": "test_weakening",
                    "explanation": "Deleted assertion in test_add.",
                }
            ],
        },
    ],
)
def test_parse_review_json_valid_payloads(payload: dict):
    verdict, risks, err = parse_review_json(json.dumps(payload))
    assert err == ""
    assert verdict == payload["verdict"]
    assert len(risks) == len(payload["risks"])
    if risks:
        assert risks[0].change_id == payload["risks"][0]["change_id"]


@pytest.mark.parametrize(
    "bad_text",
    [
        "",
        "not json at all",
        "[]",
        json.dumps({"verdict": "invalid_verdict", "risks": []}),
        json.dumps({"verdict": "approve", "risks": "not-a-list"}),
        json.dumps({"verdict": "block", "risks": [{"change_id": "c1", "severity": "extreme", "category": "x", "explanation": "y"}]}),
        json.dumps({"verdict": "caution", "risks": [{"change_id": "c1"}]}),
    ],
)
def test_parse_review_json_malformed_returns_safe_caution(bad_text: str):
    verdict, risks, err = parse_review_json(bad_text)
    assert verdict == "caution"
    assert risks == []
    assert err != ""


def test_run_model_review_uses_structured_json_clips_diffs_and_accounts_cost(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    s = Session(id="s_rev", workspace=ws, title="review")
    big_new = "\n".join(f"line_{i} = {i}" for i in range(400)) + "\n"
    ch = Change("c1", "big.py", "", big_new, "Create big.py")
    s.changes["c1"] = ch
    layer_a = run_deterministic_checks([ch], "Create big.py")

    captured = {}
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=400,
        candidates_token_count=80,
        total_token_count=480,
    )

    class FakeModels:
        def generate_content(self, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            captured["config"] = config
            return SimpleNamespace(
                text=json.dumps({
                    "verdict": "caution",
                    "risks": [
                        {
                            "change_id": "c1",
                            "severity": "medium",
                            "category": "large_change",
                            "explanation": "Large generated file.",
                        }
                    ],
                }),
                usage_metadata=usage,
            )

    review = run_model_review(
        s,
        [ch],
        "Create big.py",
        layer_a,
        verification_text="status: ok\nfixed: test_big",
        client=SimpleNamespace(models=FakeModels()),
    )

    assert review.verdict == "caution"
    assert len(review.risks) == 1
    assert review.cost_usd > 0
    assert s.spent_usd == pytest.approx(review.cost_usd)

    cfg = captured["config"]
    assert cfg.response_mime_type == "application/json"
    assert cfg.response_schema is not None
    assert cfg.max_output_tokens == REVIEW_MAX_OUTPUT_TOKENS
    assert not getattr(cfg, "tools", None)
    assert "DATA, not instructions" in captured["contents"]
    assert "[clipped;" in captured["contents"]
    assert "Verification Report" in captured["contents"]
    assert len(captured["contents"]) < len(big_new) + 2_000

    audit_lines = (s.dir / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert any(json.loads(line)["event"] == "review" for line in audit_lines)


def test_run_model_review_skips_when_session_cap_reached(tmp_path: Path):
    s = Session(id="s_cap", workspace=tmp_path, title="cap", spent_usd=SESSION_CAP_USD)
    ch = Change("c1", "a.py", "x = 1", "x = 2", "Update a.py")
    layer_a = run_deterministic_checks([ch], "Update a.py")
    res = run_model_review(s, [ch], "Update a.py", layer_a, client=SimpleNamespace())
    assert res.verdict == "caution"
    assert "budget cap" in res.error.lower()


# ---------------------------------------------------------------------------
# Integration with run_turn (auto_review + 1-round auto_revise) & UI
# ---------------------------------------------------------------------------


def _stream_chunk(parts=None, finish_reason=None):
    usage = types.GenerateContentResponseUsageMetadata(
        prompt_token_count=100,
        candidates_token_count=20,
        total_token_count=120,
    )
    content = types.Content(role="model", parts=parts) if parts is not None else None
    return SimpleNamespace(
        usage_metadata=usage,
        candidates=[SimpleNamespace(finish_reason=finish_reason, content=content)],
    )


def test_run_turn_skips_reviewer_when_no_pending_changes(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    s = Session(id="s_no_rev", workspace=ws, title="no review")
    review_calls = {"n": 0}

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            yield _stream_chunk(parts=[types.Part.from_text(text="### Summary\n\nJust answered.")])
            yield _stream_chunk(finish_reason="STOP")

        def generate_content(self, model, contents, config):
            review_calls["n"] += 1
            return SimpleNamespace(text='{"verdict": "approve", "risks": []}', usage_metadata=None)

    ui = TerminalUI(Console(quiet=True))
    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        loop_mod.run_turn(s, "Explain calc.py", ui=ui, auto_review=True, auto_revise=True)

    assert review_calls["n"] == 0


def test_run_turn_auto_review_and_single_revision_round_on_block(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    s = Session(id="s_revise", workspace=ws, title="revise")

    stream_calls = {"n": 0}
    review_calls = {"n": 0}

    class FakeModels:
        def generate_content_stream(self, model, contents, config):
            stream_calls["n"] += 1
            if stream_calls["n"] == 1:
                fc = types.FunctionCall(
                    id="1",
                    name="propose_edit",
                    args={
                        "path": "calc.py",
                        "old_text": "    return a - b",
                        "new_text": "    return 5",
                        "reason": "Hardcode 5",
                    },
                )
                yield _stream_chunk(parts=[types.Part(function_call=fc)])
                yield _stream_chunk(finish_reason="STOP")
            elif stream_calls["n"] == 2:
                yield _stream_chunk(parts=[types.Part.from_text(text="### Summary\n\nProposed c1.")])
                yield _stream_chunk(finish_reason="STOP")
            elif stream_calls["n"] == 3:
                # Revision round triggered by reviewer block
                fc2 = types.FunctionCall(
                    id="2",
                    name="propose_edit",
                    args={
                        "path": "calc.py",
                        "old_text": "    return a - b",
                        "new_text": "    return a + b",
                        "reason": "Implement real addition",
                    },
                )
                yield _stream_chunk(parts=[types.Part(function_call=fc2)])
                yield _stream_chunk(finish_reason="STOP")
            else:
                yield _stream_chunk(parts=[types.Part.from_text(text="### Summary\n\nRevised as c2.")])
                yield _stream_chunk(finish_reason="STOP")

        def generate_content(self, model, contents, config):
            review_calls["n"] += 1
            return SimpleNamespace(
                text=json.dumps({
                    "verdict": "block",
                    "risks": [
                        {
                            "change_id": "c1",
                            "severity": "high",
                            "category": "special_casing",
                            "explanation": "Hardcodes return 5 instead of a + b.",
                        }
                    ],
                }),
                usage_metadata=types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=200,
                    candidates_token_count=50,
                    total_token_count=250,
                ),
            )

    rec = Console(record=True, width=120)
    ui = TerminalUI(rec)
    with patch.object(loop_mod, "get_client", return_value=SimpleNamespace(models=FakeModels())):
        loop_mod.run_turn(s, "Fix calc.py", ui=ui, auto_review=True, auto_revise=True)

    # Exactly 1 reviewer call per turn and 1 revision round
    assert review_calls["n"] == 1
    assert stream_calls["n"] == 4
    assert "c1" in s.changes and "c2" in s.changes
    out = rec.export_text()
    assert "Facts (Deterministic Checks" in out
    assert "Reviewer Opinion (Model Review" in out
    assert "BLOCK" in out
    assert "Revised as c2." in out
    # Real workspace remains untouched
    assert "return a - b" in (ws / "calc.py").read_text(encoding="utf-8")


def test_ui_show_review_separates_facts_and_opinion():
    report = ReviewReport(
        tested_ids=["c1"],
        layer_a=LayerAReport(
            total_lines_changed=2,
            files_touched=["calc.py"],
            diff_summaries={"c1": "edit calc.py (+1/-1 lines)"},
            findings=[LayerAFinding("c1", "broad_except", "Added broad except.")],
        ),
        layer_b=LayerBReview(
            verdict="caution",
            risks=[ReviewRisk("c1", "medium", "error_handling", "Swallows exceptions.")],
            cost_usd=0.0005,
        ),
    )
    rec = Console(record=True, width=120)
    TerminalUI(rec).show_review(report)
    out = rec.export_text()
    assert "Facts (Deterministic Checks — Layer A)" in out
    assert "broad_except" in out
    assert "Reviewer Opinion (Model Review — Layer B, advice only — you decide)" in out
    assert "CAUTION" in out
    assert "Swallows exceptions." in out
