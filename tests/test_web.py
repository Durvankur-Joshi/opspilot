"""FastAPI TestClient tests for OpsPilot's local Web UI backend."""

import json
from pathlib import Path
import threading
import pytest
from fastapi.testclient import TestClient
import opspilot.loop as loop_mod
import opspilot.session as session_mod
from opspilot.session import Session
from opspilot.tools import propose_edit
from opspilot.web import create_app


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """Create a tiny fixture workspace with one failing test and one passing test."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "calc.py").write_text(
        "def add(a, b):\n    return a - b\n\ndef mul(a, b):\n    return a * b\n",
        encoding="utf-8",
    )
    (ws / "test_calc.py").write_text(
        "from calc import add, mul\n\n"
        "def test_add():\n    assert add(2, 3) == 5\n\n"
        "def test_mul():\n    assert mul(2, 3) == 6\n",
        encoding="utf-8",
    )
    return ws


@pytest.fixture()
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(session_mod, "SESSIONS_DIR", tmp_path / "sessions")
    return TestClient(create_app())


def _parse_sse(body: str) -> list[dict]:
    events = []
    for block in body.strip().split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[6:]))
    return events


def test_index_serves_html(client: TestClient):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "OpsPilot" in resp.text


def test_create_and_list_sessions(client: TestClient, workspace: Path, tmp_path: Path):
    bad = client.post("/sessions", json={"workspace": str(tmp_path / "missing"), "title": "bad"})
    assert bad.status_code == 400

    r1 = client.post("/sessions", json={"workspace": str(workspace), "title": "First"})
    assert r1.status_code == 201
    sid1 = r1.json()["session"]["id"]

    r2 = client.post("/sessions", json={"workspace": str(workspace), "title": "Second"})
    assert r2.status_code == 201
    sid2 = r2.json()["session"]["id"]
    assert sid1 != sid2

    listed = client.get("/sessions")
    assert listed.status_code == 200
    ids = [s["id"] for s in listed.json()["sessions"]]
    assert set(ids) == {sid1, sid2}


def test_messages_sse_stream_and_cost(client: TestClient, workspace: Path, monkeypatch):
    sid = client.post("/sessions", json={"workspace": str(workspace), "title": "sse"}).json()["session"]["id"]

    def fake_run_turn(session, user_text, ui=None, auto_review=False, auto_revise=False):
        ui.start_turn()
        with ui.thinking("Thinking..."):
            pass
        ui.tool_call("read_file", {"path": "calc.py"}, {"result": "1\tdef add(a, b):"})
        propose_edit(session, "calc.py", "    return a - b", "    return a + b", "Fix add")
        ui.tool_call("propose_edit", {"path": "calc.py", "reason": "Fix add"}, {"result": "Queued as c1"})
        stream = ui.response_stream()
        stream.append("### Summary\n\n")
        stream.append("Proposed c1.")
        stream.finish()
        session.spent_usd += 0.0123
        session.audit("turn", user_chars=len(user_text))
        session.save()
        ui.turn_footer(0.0123, session.spent_usd, ["c1"])
        return "turn done"

    monkeypatch.setattr(loop_mod, "run_turn", fake_run_turn)

    with client.stream("POST", f"/sessions/{sid}/messages", json={"message": "Fix add"}) as resp:
        assert resp.status_code == 200
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    types_seen = [e["type"] for e in events]
    assert "turn_start" in types_seen
    assert "tool_call" in types_seen
    assert "text_delta" in types_seen
    assert "text_done" in types_seen
    assert "turn_footer" in types_seen

    cost = client.get(f"/sessions/{sid}/cost").json()
    assert cost["turn_cost"] == pytest.approx(0.0123)
    assert cost["session_cost"] == pytest.approx(0.0123)

    audit = client.get(f"/sessions/{sid}/audit").json()
    assert any(ev["event"] == "turn" for ev in audit["events"])


def test_concurrent_message_returns_409_conflict(client: TestClient, workspace: Path, monkeypatch):
    sid = client.post("/sessions", json={"workspace": str(workspace), "title": "lock"}).json()["session"]["id"]

    started = threading.Event()
    release = threading.Event()

    def blocking_run_turn(session, user_text, ui=None, auto_review=False, auto_revise=False):
        ui.start_turn()
        started.set()
        release.wait(timeout=5)
        ui.turn_footer(0.0, session.spent_usd, [])
        return "done"

    monkeypatch.setattr(loop_mod, "run_turn", blocking_run_turn)

    errors = []

    def run_first():
        with client.stream("POST", f"/sessions/{sid}/messages", json={"message": "First"}) as resp:
            if resp.status_code != 200:
                errors.append(resp.status_code)
            _ = "".join(resp.iter_text())

    t = threading.Thread(target=run_first, daemon=True)
    t.start()
    assert started.wait(timeout=3)

    second = client.post(f"/sessions/{sid}/messages", json={"message": "Second"})
    assert second.status_code == 409

    release.set()
    t.join(timeout=3)
    assert errors == []


def test_verify_accept_and_reject_update_queue_and_saved_state(
    client: TestClient, workspace: Path, monkeypatch
):
    sid = client.post("/sessions", json={"workspace": str(workspace), "title": "changes"}).json()["session"]["id"]

    def fake_run_turn(session, user_text, ui=None, auto_review=False, auto_revise=False):
        propose_edit(session, "calc.py", "    return a - b", "    return a + b", "Fix addition")
        propose_edit(session, "calc.py", "    return a * b", "    return a + b", "Bad mul change")
        session.save()
        ui.turn_footer(0.0, session.spent_usd, ["c1", "c2"])
        return "ok"

    monkeypatch.setattr(loop_mod, "run_turn", fake_run_turn)
    with client.stream("POST", f"/sessions/{sid}/messages", json={"message": "Propose"}) as resp:
        _ = "".join(resp.iter_text())

    # Before verify: Not verified
    ch0 = client.get(f"/sessions/{sid}/changes").json()["changes"]
    assert [c["id"] for c in ch0] == ["c1", "c2"]
    assert all(c["verification_badge"] == "Not verified" for c in ch0)

    # Verify with c1 + c2 -> c2 causes Newly broken; c1 alone passes
    ver = client.post(f"/sessions/{sid}/changes/verify", json={}).json()
    by_id = {c["id"]: c for c in ver["changes"]}
    assert by_id["c2"]["verification_badge"] == "Newly broken"
    # Real workspace untouched before accept
    assert "return a - b" in (workspace / "calc.py").read_text(encoding="utf-8")

    # Reject c2 with reason, then verify c1 alone -> Fixed!
    rej = client.post(
        f"/sessions/{sid}/changes/reject",
        json={"id": "c2", "reason": "breaks mul"},
    )
    assert rej.status_code == 200
    assert rej.json()["result"] == "c2 rejected"

    ver2 = client.post(f"/sessions/{sid}/changes/verify", json={}).json()
    by_id2 = {c["id"]: c for c in ver2["changes"]}
    assert by_id2["c1"]["verification_badge"] == "Fixed"

    # Accept c1 -> applies to disk and persists to changes.json + meta.json
    acc = client.post(f"/sessions/{sid}/changes/accept", json={"ids": ["c1"]})
    assert acc.status_code == 200
    assert acc.json()["results"] == ["c1 applied"]
    assert "return a + b" in (workspace / "calc.py").read_text(encoding="utf-8")

    reloaded = Session.load(sid)
    assert reloaded.changes["c1"].status == "accepted"
    assert reloaded.changes["c2"].status == "rejected"
    assert reloaded.changes["c2"].note == "breaks mul"
    assert reloaded.pending_notes == [
        "[review] c2 rejected: breaks mul",
        "[review] c1 applied",
    ]
