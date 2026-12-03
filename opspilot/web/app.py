"""FastAPI backend and queue-backed WebUI adapter for OpsPilot."""

import inspect
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field
import uvicorn
from ..config import SESSION_CAP_USD, TURN_CAP_USD, load_env
from .. import loop as loop_mod
from ..reviewer import ReviewReport, review_pending_changes
from ..session import Session, list_sessions
from ..tools import ToolError, apply_change, diff_of, reject_change, run_verification
from ..tools.verify import VerificationReport
from ..ui import _format_tool_args

_INDEX_HTML = Path(__file__).parent / "index.html"


def _serialize_review(report: ReviewReport | None) -> dict[str, Any] | None:
    if report is None:
        return None
    la = report.layer_a
    lb = report.layer_b
    return {
        "tested_ids": list(report.tested_ids),
        "layer_a": {
            "total_lines_changed": la.total_lines_changed,
            "files_touched": list(la.files_touched),
            "diff_summaries": dict(la.diff_summaries),
            "findings": [
                {"change_id": f.change_id, "check": f.check, "message": f.message}
                for f in la.findings
            ],
        },
        "layer_b": (
            {
                "verdict": lb.verdict,
                "cost_usd": lb.cost_usd,
                "error": lb.error,
                "risks": [
                    {
                        "change_id": r.change_id,
                        "severity": r.severity,
                        "category": r.category,
                        "explanation": r.explanation,
                    }
                    for r in lb.risks
                ],
            }
            if lb is not None
            else None
        ),
    }


def _serialize_verification(report: VerificationReport | None) -> dict[str, Any] | None:
    if report is None:
        return None
    return {
        "status": report.status,
        "message": report.message,
        "tested_ids": list(report.tested_ids),
        "apply_failures": dict(report.apply_failures),
        "fixed": list(report.fixed),
        "newly_broken": list(report.newly_broken),
        "still_failing": list(report.still_failing),
        "unchanged": list(report.unchanged),
        "new_passed": list(report.new_passed),
        "new_failed": list(report.new_failed),
        "culprits": {k: list(v) for k, v in report.culprits.items()},
        "isolation_truncated": report.isolation_truncated,
    }


class _WebThinking:
    def __init__(self, q: queue.Queue, message: str) -> None:
        self._q = q
        self._message = message

    def start(self) -> None:
        self._q.put({"type": "status", "message": self._message})

    def stop(self) -> None:
        return None

    def __enter__(self) -> "_WebThinking":
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()


class _WebResponseStream:
    def __init__(self, q: queue.Queue) -> None:
        self._q = q
        self._parts: list[str] = []

    def append(self, chunk: str) -> None:
        if not chunk:
            return
        self._parts.append(chunk)
        self._q.put({"type": "text_delta", "text": chunk})

    def finish(self) -> None:
        text = "".join(self._parts).strip()
        if text:
            self._q.put({"type": "text_done", "text": text})


class WebUI:
    """Queue-backed UI adapter compatible with opspilot.loop.run_turn."""

    def __init__(
        self,
        event_queue: queue.Queue,
        on_review=None,
        on_turn_footer=None,
    ) -> None:
        self._q = event_queue
        self._on_review = on_review
        self._on_turn_footer = on_turn_footer

    def start_turn(self) -> None:
        self._q.put({"type": "turn_start"})

    def thinking(self, message: str = "Thinking...") -> _WebThinking:
        return _WebThinking(self._q, message)

    def response_stream(self) -> _WebResponseStream:
        return _WebResponseStream(self._q)

    def tool_call(self, name: str, args: dict, payload: dict) -> None:
        is_error = "error" in payload
        detail = str(payload.get("error") if is_error else payload.get("result", ""))
        self._q.put(
            {
                "type": "tool_call",
                "name": name,
                "summary": _format_tool_args(name, args),
                "is_error": is_error,
                "detail": detail[:500],
            }
        )

    def show_info(self, message: str) -> None:
        self._q.put({"type": "info", "message": message})

    def show_error(self, message: str) -> None:
        self._q.put({"type": "error", "message": message})

    def show_review(self, report: ReviewReport) -> None:
        if self._on_review is not None:
            self._on_review(report)
        self._q.put({"type": "review", "report": _serialize_review(report)})

    def turn_footer(
        self,
        turn_cost: float,
        session_cost: float,
        pending_ids: list[str],
        stopped_reason: str | None = None,
    ) -> None:
        if self._on_turn_footer is not None:
            self._on_turn_footer(turn_cost, session_cost)
        self._q.put(
            {
                "type": "turn_footer",
                "turn_cost": turn_cost,
                "session_cost": session_cost,
                "pending_ids": list(pending_ids),
                "stopped_reason": stopped_reason,
            }
        )


class CreateSessionReq(BaseModel):
    workspace: str
    title: str = ""


class MessageReq(BaseModel):
    message: str = Field(..., min_length=1)
    auto_review: bool = True
    auto_revise: bool = False


class AcceptReq(BaseModel):
    ids: list[str] = Field(default_factory=list)
    all: bool = False


class RejectReq(BaseModel):
    id: str
    reason: str = ""


class VerifyReq(BaseModel):
    test_path: str = ""


def _verification_badge(cid: str, status: str, verify_report: VerificationReport | None) -> str:
    if status != "pending":
        return "Not verified" if verify_report is None else "Tested"
    if verify_report is None or cid not in verify_report.tested_ids:
        return "Not verified"
    if verify_report.status in ("could_not_verify", "timeout"):
        return "Could not verify"
    if cid in verify_report.apply_failures or cid in verify_report.culprits:
        return "Newly broken"
    has_regressions = bool(verify_report.newly_broken or verify_report.new_failed)
    if has_regressions and (len(verify_report.tested_ids) == 1 or not verify_report.culprits):
        return "Newly broken"
    if verify_report.fixed:
        return "Fixed"
    if verify_report.still_failing:
        return "Still failing"
    return "Unchanged"


def _serialize_changes(
    session: Session,
    verify_report: VerificationReport | None,
    review_report: ReviewReport | None,
) -> dict[str, Any]:
    findings_by_id: dict[str, list[dict[str, str]]] = {}
    risks_by_id: dict[str, list[dict[str, str]]] = {}
    if review_report is not None:
        for f in review_report.layer_a.findings:
            findings_by_id.setdefault(f.change_id, []).append(
                {"change_id": f.change_id, "check": f.check, "message": f.message}
            )
        if review_report.layer_b is not None:
            for r in review_report.layer_b.risks:
                risks_by_id.setdefault(r.change_id, []).append(
                    {
                        "change_id": r.change_id,
                        "severity": r.severity,
                        "category": r.category,
                        "explanation": r.explanation,
                    }
                )

    items = []
    for c in session.changes.values():
        diff_text = diff_of(c)
        if c.old_text == "" and not diff_text:
            diff_text = "\n".join(f"+{line}" for line in c.new_text.splitlines())
        items.append(
            {
                "id": c.id,
                "path": c.path,
                "status": c.status,
                "reason": c.reason,
                "note": c.note,
                "diff": diff_text,
                "verification_badge": _verification_badge(c.id, c.status, verify_report),
                "layer_a_findings": findings_by_id.get(c.id, []) + findings_by_id.get("ALL", []),
                "review_risks": risks_by_id.get(c.id, []) + risks_by_id.get("ALL", []),
            }
        )
    return {
        "changes": items,
        "verification": _serialize_verification(verify_report),
        "review": _serialize_review(review_report),
    }


def _serialize_messages(session: Session) -> list[dict[str, Any]]:
    out = []
    for m in session.messages:
        texts = []
        tools = []
        for p in getattr(m, "parts", None) or []:
            if getattr(p, "text", None) and not getattr(p, "thought", False):
                texts.append(p.text)
            fc = getattr(p, "function_call", None)
            if fc is not None:
                tools.append(fc.name)
        if texts or tools:
            out.append({"role": m.role, "text": "\n".join(texts), "tools": tools})
    return out


def _call_run_turn(session: Session, user_text: str, ui: WebUI, auto_review: bool, auto_revise: bool) -> str:
    fn = loop_mod.run_turn
    params = inspect.signature(fn).parameters
    if "auto_review" in params:
        return fn(
            session,
            user_text,
            ui=ui,
            auto_review=auto_review,
            auto_revise=auto_revise,
        )
    return fn(session, user_text, ui=ui)


def create_app() -> FastAPI:
    """Create the FastAPI application with isolated per-session locks and state."""
    api = FastAPI(title="OpsPilot Web UI")
    state_lock = threading.Lock()
    sessions: dict[str, Session] = {}
    locks: dict[str, threading.Lock] = {}
    verifications: dict[str, VerificationReport] = {}
    reviews: dict[str, ReviewReport] = {}
    turn_costs: dict[str, float] = {}

    def get_lock(session_id: str) -> threading.Lock:
        with state_lock:
            if session_id not in locks:
                locks[session_id] = threading.Lock()
            return locks[session_id]

    def get_session(session_id: str) -> Session:
        with state_lock:
            if session_id in sessions:
                return sessions[session_id]
        try:
            loaded = Session.load(session_id)
        except (FileNotFoundError, KeyError, ValueError, json.JSONDecodeError):
            raise HTTPException(status_code=404, detail=f"Session not found: {session_id}")
        with state_lock:
            return sessions.setdefault(session_id, loaded)

    def acquire_busy_lock(session_id: str) -> threading.Lock:
        lock = get_lock(session_id)
        if not lock.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail="Session is busy running a turn or operation.",
            )
        return lock

    @api.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if not _INDEX_HTML.is_file():
            raise HTTPException(status_code=500, detail="index.html not found")
        return HTMLResponse(_INDEX_HTML.read_text(encoding="utf-8"))

    @api.get("/sessions")
    def api_list_sessions() -> dict[str, Any]:
        return {"sessions": list_sessions()}

    @api.post("/sessions", status_code=201)
    def api_create_session(req: CreateSessionReq) -> dict[str, Any]:
        ws = Path(req.workspace).expanduser().resolve()
        if not ws.is_dir():
            raise HTTPException(status_code=400, detail=f"Workspace folder not found: {ws}")
        sid = time.strftime("s_%Y%m%d_%H%M%S")
        with state_lock:
            if sid in sessions or (Session(id=sid, workspace=ws, title="").dir / "meta.json").exists():
                sid = f"{sid}_{int((time.monotonic() % 1000) * 1000):06d}"
            s = Session(id=sid, workspace=ws, title=req.title.strip())
            s.save_meta()
            sessions[sid] = s
            locks.setdefault(sid, threading.Lock())
        return {
            "session": {
                "id": s.id,
                "title": s.title,
                "workspace": str(s.workspace),
                "spent_usd": s.spent_usd,
                "status": s.status,
                "started_at": s.started_at,
            }
        }

    @api.get("/sessions/{session_id}")
    def api_get_session(session_id: str) -> dict[str, Any]:
        s = get_session(session_id)
        with state_lock:
            v_rep = verifications.get(session_id)
            r_rep = reviews.get(session_id)
            t_cost = turn_costs.get(session_id, 0.0)
        return {
            "session": {
                "id": s.id,
                "title": s.title,
                "workspace": str(s.workspace),
                "spent_usd": s.spent_usd,
                "status": s.status,
                "started_at": s.started_at,
                "turn_cost": t_cost,
                "turn_cap_usd": TURN_CAP_USD,
                "session_cap_usd": SESSION_CAP_USD,
            },
            "messages": _serialize_messages(s),
            **_serialize_changes(s, v_rep, r_rep),
        }

    @api.post("/sessions/{session_id}/messages")
    def api_post_message(session_id: str, req: MessageReq) -> StreamingResponse:
        s = get_session(session_id)
        if not s.workspace.is_dir():
            raise HTTPException(
                status_code=400,
                detail=f"Workspace folder no longer exists: {s.workspace}",
            )
        lock = acquire_busy_lock(session_id)
        q: queue.Queue = queue.Queue()

        def on_review(rep: ReviewReport) -> None:
            with state_lock:
                reviews[session_id] = rep

        def on_turn_footer(turn_cost: float, _session_cost: float) -> None:
            with state_lock:
                turn_costs[session_id] = turn_cost

        ui = WebUI(q, on_review=on_review, on_turn_footer=on_turn_footer)

        def worker() -> None:
            try:
                _call_run_turn(
                    s,
                    req.message,
                    ui=ui,
                    auto_review=req.auto_review,
                    auto_revise=req.auto_revise,
                )
            except Exception as e:
                ui.show_error(f"Turn failed ({type(e).__name__}: {e}). Restored last saved state.")
                try:
                    restored = Session.load(session_id)
                except FileNotFoundError:
                    restored = Session(
                        id=s.id,
                        workspace=s.workspace,
                        title=s.title,
                        status=s.status,
                        started_at=s.started_at,
                    )
                with state_lock:
                    sessions[session_id] = restored
            finally:
                lock.release()
                q.put(None)

        try:
            t = threading.Thread(target=worker, daemon=True)
            t.start()
        except Exception:
            lock.release()
            raise

        def event_stream():
            while True:
                item = q.get()
                if item is None:
                    break
                yield f"data: {json.dumps(item, default=str)}\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    @api.get("/sessions/{session_id}/changes")
    def api_get_changes(session_id: str) -> dict[str, Any]:
        s = get_session(session_id)
        with state_lock:
            v_rep = verifications.get(session_id)
            r_rep = reviews.get(session_id)
        return _serialize_changes(s, v_rep, r_rep)

    def _handle_accept(session_id: str, req: AcceptReq) -> dict[str, Any]:
        s = get_session(session_id)
        lock = acquire_busy_lock(session_id)
        try:
            ids = [c.id for c in s.changes.values() if c.status == "pending"] if req.all else req.ids
            results = []
            for cid in ids:
                msg = apply_change(s, cid)
                results.append(msg)
                s.pending_notes.append(f"[review] {msg}")
            if ids:
                s.save_state()
            with state_lock:
                v_rep = verifications.get(session_id)
                r_rep = reviews.get(session_id)
            return {"results": results, **_serialize_changes(s, v_rep, r_rep)}
        finally:
            lock.release()

    @api.post("/sessions/{session_id}/changes/accept")
    @api.post("/sessions/{session_id}/accept")
    def api_accept_changes(session_id: str, req: AcceptReq) -> dict[str, Any]:
        return _handle_accept(session_id, req)

    def _handle_reject(session_id: str, req: RejectReq) -> dict[str, Any]:
        s = get_session(session_id)
        lock = acquire_busy_lock(session_id)
        try:
            reason = req.reason.strip() or "no reason given"
            msg = reject_change(s, req.id, reason)
            s.pending_notes.append(f"[review] {msg}: {reason}")
            s.save_state()
            with state_lock:
                v_rep = verifications.get(session_id)
                r_rep = reviews.get(session_id)
            return {"result": msg, **_serialize_changes(s, v_rep, r_rep)}
        finally:
            lock.release()

    @api.post("/sessions/{session_id}/changes/reject")
    @api.post("/sessions/{session_id}/reject")
    def api_reject_change(session_id: str, req: RejectReq) -> dict[str, Any]:
        return _handle_reject(session_id, req)

    def _handle_verify(session_id: str, req: VerifyReq | None = None) -> dict[str, Any]:
        s = get_session(session_id)
        lock = acquire_busy_lock(session_id)
        try:
            test_path = req.test_path if req else ""
            try:
                rep = run_verification(s, test_path=test_path)
            except ToolError as e:
                raise HTTPException(status_code=400, detail=str(e))
            with state_lock:
                verifications[session_id] = rep
                r_rep = reviews.get(session_id)
            return _serialize_changes(s, rep, r_rep)
        finally:
            lock.release()

    @api.post("/sessions/{session_id}/changes/verify")
    @api.post("/sessions/{session_id}/verify")
    def api_verify_changes(session_id: str, req: VerifyReq | None = None) -> dict[str, Any]:
        return _handle_verify(session_id, req)

    @api.post("/sessions/{session_id}/review")
    def api_review_changes(session_id: str) -> dict[str, Any]:
        s = get_session(session_id)
        lock = acquire_busy_lock(session_id)
        try:
            with state_lock:
                v_rep = verifications.get(session_id)
            v_text = v_rep.format_text() if v_rep else ""
            rep = review_pending_changes(s, s.title or "", verification_text=v_text)
            if rep.tested_ids:
                s.save_state()
            with state_lock:
                reviews[session_id] = rep
            return _serialize_changes(s, v_rep, rep)
        finally:
            lock.release()

    @api.get("/sessions/{session_id}/cost")
    def api_get_cost(session_id: str) -> dict[str, Any]:
        s = get_session(session_id)
        with state_lock:
            t_cost = turn_costs.get(session_id, 0.0)
        return {
            "turn_cost": t_cost,
            "turn_cap_usd": TURN_CAP_USD,
            "session_cost": s.spent_usd,
            "session_cap_usd": SESSION_CAP_USD,
        }

    @api.get("/sessions/{session_id}/audit")
    def api_get_audit(session_id: str) -> dict[str, Any]:
        s = get_session(session_id)
        audit_path = s.dir / "audit.jsonl"
        events: list[dict[str, Any]] = []
        if audit_path.is_file():
            for line in audit_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return {"events": events}

    @api.post("/sessions/{session_id}/end")
    def api_end_session(session_id: str) -> dict[str, Any]:
        s = get_session(session_id)
        lock = acquire_busy_lock(session_id)
        try:
            summary_path = s.end()
            return {"status": s.status, "summary_path": str(summary_path)}
        finally:
            lock.release()

    return api


app = create_app()


def run_server(port: int = 8000) -> None:
    """Start the local OpsPilot Web UI server bound strictly to 127.0.0.1."""
    load_env()
    uvicorn.run(app, host="127.0.0.1", port=port)
