"""Core Gemini agent loop for the OpsPilot harness."""

import json
import os
import re
import subprocess
import time
from pathlib import Path
from google import genai
from google.genai import errors, types
import jsonschema
from .budget import cost_of
from .config import (
    MAX_OUTPUT_TOKENS,
    MAX_TOOL_CALLS_PER_TURN,
    MODEL,
    SESSION_CAP_USD,
    THINKING_LEVEL,
    TURN_CAP_USD,
    load_env,
)
from .reviewer import format_revision_feedback, review_pending_changes
from .tools import DISPATCH, GEMINI_TOOLS, SCHEMA_BY_NAME, ToolError
from .ui import TerminalUI

SYSTEM = Path(__file__).with_name("prompts").joinpath("system.md").read_text(encoding="utf-8")

_STOP_FINISH_REASONS = {
    "MAX_TOKENS",
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
    "MODEL_ARMOR",
    "MALFORMED_FUNCTION_CALL",
    "UNEXPECTED_TOOL_CALL",
    "TOO_MANY_TOOL_CALLS",
    "MISSING_THOUGHT_SIGNATURE",
    "MALFORMED_RESPONSE",
}

_client = None


MAX_RETRIES = 4


def _retry_wait(e) -> float:
    """Extract server-suggested retry delay from a 429 error, or default to 20s."""
    m = re.search(r"retry in ([\d.]+)s", str(e), re.IGNORECASE)
    return float(m.group(1)) + 1.0 if m else 20.0


def get_client() -> genai.Client:
    """Create the Gemini API client on first use (reads GEMINI_API_KEY / GOOGLE_API_KEY)."""
    global _client
    if _client is None:
        load_env()
        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            raise RuntimeError("No API key found. Run opspilot init.")
        _client = genai.Client()
    return _client


def _add_user_parts(session, parts: list[types.Part]) -> None:
    """Append user parts; merge into the last Content if it is already a user turn."""
    if session.messages and session.messages[-1].role == "user":
        session.messages[-1].parts.extend(parts)
    else:
        session.messages.append(types.Content(role="user", parts=parts))


def _append_model_part(parts: list[types.Part], part: types.Part) -> None:
    """Accumulate stream parts while preserving thought_signature and function_call parts."""
    is_plain_text = (
        part.text is not None
        and not part.thought
        and not part.thought_signature
        and not part.function_call
    )
    if (
        is_plain_text
        and parts
        and parts[-1].text is not None
        and not parts[-1].thought
        and not parts[-1].thought_signature
        and not parts[-1].function_call
    ):
        parts[-1] = types.Part.from_text(text=parts[-1].text + part.text)
    else:
        parts.append(part)


def run_tool(session, fc) -> types.Part:
    """Run one tool call, always returning a FunctionResponse Part (errors included)."""
    is_error = False
    try:
        args = fc.args if isinstance(fc.args, dict) else json.loads(fc.args or "{}")
        jsonschema.validate(args, SCHEMA_BY_NAME[fc.name])
        output = DISPATCH[fc.name](session, **args)
        payload = {"result": output}
    except (
        ToolError,
        jsonschema.ValidationError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        OSError,
        subprocess.TimeoutExpired,
        re.error,
    ) as e:
        is_error = True
        output = f"{type(e).__name__}: {e}"
        payload = {"error": output}

    session.audit("tool", name=fc.name, input=fc.args, is_error=is_error, chars=len(output))
    return types.Part(
        function_response=types.FunctionResponse(
            id=getattr(fc, "id", None),
            name=fc.name,
            response=payload,
        )
    )


def _parse_args(raw_args) -> dict:
    """Safely extract tool call arguments as a dict for UI display."""
    if isinstance(raw_args, dict):
        return raw_args
    try:
        parsed = json.loads(raw_args or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def compact_old_results(messages, keep_last: int = 6, min_chars: int = 500) -> None:
    """Replace large tool outputs in older turns to reduce repeated token usage."""
    old = messages[:-keep_last] if keep_last > 0 else messages
    for m in old:
        if m.role == "model":
            continue
        for p in m.parts or []:
            fr = p.function_response
            if (
                fr
                and isinstance(fr.response, dict)
                and len(str(fr.response.get("result", ""))) > min_chars
            ):
                fr.response = {"result": "[old output removed to save tokens; re-read if needed]"}


def run_turn(
    session,
    user_text: str,
    ui: TerminalUI | None = None,
    auto_review: bool = False,
    auto_revise: bool = False,
) -> str:
    """One turn: loop until Gemini stops calling tools, or a guardrail stops it."""
    ui = ui or TerminalUI()
    ui.start_turn()
    compact_old_results(session.messages)

    parts = [types.Part.from_text(text=n) for n in session.pending_notes]
    parts.append(types.Part.from_text(text=user_text))
    session.pending_notes.clear()
    _add_user_parts(session, parts)

    turn_cost, tool_calls = 0.0, 0
    reviewed = False
    revised = False
    last_verify_text = ""
    session.audit("turn", user_chars=len(user_text))
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM,
        tools=GEMINI_TOOLS,
        max_output_tokens=MAX_OUTPUT_TOKENS,
        thinking_config=types.ThinkingConfig(thinking_level=THINKING_LEVEL),
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    while True:
        if turn_cost >= TURN_CAP_USD or session.spent_usd >= SESSION_CAP_USD:
            return _stop(session, "budget_exceeded", turn_cost, ui)

        for attempt in range(MAX_RETRIES + 1):
            model_parts: list[types.Part] = []
            finish_reason = None
            usage_metadata = None

            try:
                status = ui.thinking("Thinking...")
                status.start()
                thinking_active = True
                stream = ui.response_stream()
                try:
                    for chunk in get_client().models.generate_content_stream(
                        model=MODEL,
                        contents=session.messages,
                        config=config,
                    ):
                        if chunk.usage_metadata:
                            usage_metadata = chunk.usage_metadata
                        if chunk.candidates:
                            cand = chunk.candidates[0]
                            if cand.finish_reason:
                                finish_reason = cand.finish_reason
                            if cand.content and cand.content.parts:
                                for part in cand.content.parts:
                                    if part.text and not part.thought:
                                        if thinking_active:
                                            status.stop()
                                            thinking_active = False
                                        stream.append(part.text)
                                    _append_model_part(model_parts, part)
                finally:
                    if thinking_active:
                        status.stop()
                    stream.finish()
                break
            except errors.ClientError as e:
                if getattr(e, "code", None) != 429 or attempt == MAX_RETRIES:
                    raise
                wait = _retry_wait(e)
                ui.show_info(f"Rate limited. Waiting {wait:.0f}s then retrying...")
                time.sleep(wait)

        cost = cost_of(usage_metadata)
        turn_cost += cost
        session.spent_usd += cost
        finish_name = getattr(finish_reason, "name", str(finish_reason or "STOP"))
        session.audit(
            "model",
            stop=finish_name,
            cost=cost,
            usage=usage_metadata.model_dump(mode="json", exclude_none=True) if usage_metadata else None,
        )

        if finish_name in _STOP_FINISH_REASONS:
            safe_parts = [p for p in model_parts if not p.function_call]
            if safe_parts:
                session.messages.append(types.Content(role="model", parts=safe_parts))
            return _stop(session, finish_name.lower(), turn_cost, ui)

        # Append the FULL model Content (including thought_signature parts) unchanged.
        if model_parts:
            session.messages.append(types.Content(role="model", parts=model_parts))

        calls = [p.function_call for p in model_parts if p.function_call]
        if not calls:
            pending = [c.id for c in session.changes.values() if c.status == "pending"]
            if auto_review and not reviewed and pending:
                reviewed = True
                with ui.thinking("Reviewing pending changes..."):
                    report = review_pending_changes(
                        session,
                        user_text,
                        verification_text=last_verify_text,
                        client=get_client(),
                    )
                if report.layer_b is not None:
                    turn_cost += report.layer_b.cost_usd
                ui.show_review(report)
                if (
                    auto_revise
                    and not revised
                    and report.layer_b is not None
                    and report.layer_b.verdict in ("caution", "block")
                ):
                    revised = True
                    ui.show_info(
                        f"Reviewer verdict '{report.layer_b.verdict}': sending concerns back "
                        "to executor for 1 revision round..."
                    )
                    _add_user_parts(
                        session,
                        [types.Part.from_text(text=format_revision_feedback(report))],
                    )
                    continue

            session.save()
            pending = [c.id for c in session.changes.values() if c.status == "pending"]
            ui.turn_footer(turn_cost, session.spent_usd, pending)
            return f"turn done: ${turn_cost:.4f}, session ${session.spent_usd:.4f}"

        # Run ALL calls, return ALL FunctionResponse parts in ONE user Content.
        tool_calls += len(calls)
        results = []
        for fc in calls:
            with ui.thinking(f"Running {fc.name}..."):
                res = run_tool(session, fc)
            results.append(res)
            payload = res.function_response.response
            if fc.name == "verify_changes" and isinstance(payload, dict) and "result" in payload:
                last_verify_text = str(payload["result"])
            ui.tool_call(fc.name, _parse_args(fc.args), payload)
        session.messages.append(types.Content(role="user", parts=results))

        if tool_calls >= MAX_TOOL_CALLS_PER_TURN:
            return _stop(session, "tool_call_limit", turn_cost, ui)


def _stop(session, reason: str, turn_cost: float, ui: TerminalUI | None = None) -> str:
    pending = [c.id for c in session.changes.values() if c.status == "pending"]
    session.pending_notes.append(
        f"[harness] The previous turn was stopped ({reason}). Proposals kept: {pending}. "
        "Continue from where you left off if asked."
    )
    session.save()
    if ui is not None:
        ui.turn_footer(turn_cost, session.spent_usd, pending, stopped_reason=reason)
    return (
        f"turn stopped: {reason}. ${turn_cost:.4f} this turn. "
        f"Pending changes kept: {pending or 'none'}"
    )
