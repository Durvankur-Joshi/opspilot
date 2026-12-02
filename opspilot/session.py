"""Session, Change, and audit logging models."""

import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from google.genai import types
from .config import SESSIONS_DIR


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text to path via a temporary file and atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _start_time_from_id(session_id: str) -> str:
    """Infer a formatted start timestamp from a standard s_YYYYMMDD_HHMMSS ID."""
    m = re.match(r"^s_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})$", session_id)
    if not m:
        return ""
    y, mo, d, h, mi, s = m.groups()
    return f"{y}-{mo}-{d} {h}:{mi}:{s}"


def _md_cell(text: str) -> str:
    """Sanitize a string for inclusion inside a Markdown table cell."""
    return " ".join(str(text).splitlines()).strip().replace("|", "\\|")


def _fmt_cost(amount: float) -> str:
    """Format a USD spend value for summary display."""
    if amount <= 0:
        return "$0.00"
    if amount < 0.01:
        return f"${amount:.4f}"
    return f"${amount:.2f}"


@dataclass
class Change:
    """A single proposed edit or new file queued for user review."""

    id: str
    path: str
    old_text: str          # "" for a new file
    new_text: str
    reason: str
    status: str = "pending"   # pending | accepted | rejected | failed
    note: str = ""


@dataclass
class Session:
    """Holds conversation history, pending proposals, spend, and audit logs."""

    id: str
    workspace: Path
    title: str
    messages: list = field(default_factory=list)   # APPEND-ONLY list[types.Content]
    changes: dict = field(default_factory=dict)    # id -> Change
    spent_usd: float = 0.0
    pending_notes: list = field(default_factory=list)  # review outcomes to tell the model next turn
    status: str = "active"     # active | ended
    started_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))

    @property
    def dir(self) -> Path:
        """Return and lazily create this session's storage directory."""
        d = SESSIONS_DIR / self.id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def audit(self, event: str, **data):
        """Append one JSONL audit entry to the session log."""
        with open(self.dir / "audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "event": event, **data}, default=str) + "\n")

    def save_messages(self) -> Path:
        """Atomically persist conversation messages as JSON."""
        path = self.dir / "messages.json"
        data = [m.model_dump_json(exclude_none=True) for m in self.messages]
        _atomic_write_text(path, json.dumps(data))
        return path

    @classmethod
    def load_messages(cls, session_dir: Path) -> list[types.Content]:
        """Load persisted conversation messages from a session directory."""
        raw = json.loads((Path(session_dir) / "messages.json").read_text(encoding="utf-8"))
        return [types.Content.model_validate_json(x) for x in raw]

    def save_changes(self) -> Path:
        """Atomically persist proposed changes as JSON."""
        path = self.dir / "changes.json"
        data = [asdict(c) for c in self.changes.values()]
        _atomic_write_text(path, json.dumps(data, indent=2))
        return path

    @classmethod
    def load_changes(cls, session_dir: Path) -> dict[str, Change]:
        """Load persisted changes from a session directory."""
        path = Path(session_dir) / "changes.json"
        if not path.exists():
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
        return {d["id"]: Change(**d) for d in raw}

    def save_meta(self) -> Path:
        """Atomically persist session metadata, spend, and pending review notes."""
        path = self.dir / "meta.json"
        data = {
            "id": self.id,
            "workspace": str(self.workspace),
            "title": self.title,
            "spent_usd": self.spent_usd,
            "pending_notes": list(self.pending_notes),
            "status": self.status,
            "started_at": self.started_at,
        }
        _atomic_write_text(path, json.dumps(data, indent=2))
        return path

    @classmethod
    def load_meta(cls, session_dir: Path) -> dict:
        """Load persisted session metadata from a session directory."""
        return json.loads((Path(session_dir) / "meta.json").read_text(encoding="utf-8"))

    def save_state(self) -> None:
        """Persist changes and metadata after user review actions."""
        self.save_changes()
        self.save_meta()

    def save(self) -> None:
        """Persist full session state (messages, changes, and metadata)."""
        self.save_messages()
        self.save_changes()
        self.save_meta()

    @classmethod
    def load(cls, session_id: str) -> "Session":
        """Load a complete Session from SESSIONS_DIR by session_id."""
        root = SESSIONS_DIR.resolve()
        d = (root / session_id).resolve()
        if not d.is_relative_to(root) or d == root or not (d / "meta.json").exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        meta = cls.load_meta(d)
        messages = cls.load_messages(d) if (d / "messages.json").exists() else []
        changes = cls.load_changes(d)
        return cls(
            id=meta["id"],
            workspace=Path(meta["workspace"]),
            title=meta.get("title", ""),
            messages=messages,
            changes=changes,
            spent_usd=float(meta.get("spent_usd", 0.0)),
            pending_notes=list(meta.get("pending_notes", [])),
            status=meta.get("status", "active"),
            started_at=meta.get("started_at") or _start_time_from_id(meta["id"]),
        )

    def audit_counts(self) -> dict[str, int]:
        """Count turns, model calls, and tool calls from audit.jsonl."""
        turns = model_calls = tool_calls = 0
        audit_path = self.dir / "audit.jsonl"
        if audit_path.exists():
            for line in audit_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line).get("event")
                except json.JSONDecodeError:
                    continue
                if ev == "turn":
                    turns += 1
                elif ev == "model":
                    model_calls += 1
                elif ev == "tool":
                    tool_calls += 1

        if turns == 0 and model_calls > 0:
            user_turns = sum(
                1
                for m in self.messages
                if m.role == "user" and any(p.text is not None for p in (m.parts or []))
            )
            turns = user_turns or model_calls

        return {"turns": turns, "model_calls": model_calls, "tool_calls": tool_calls}

    def build_summary(self) -> str:
        """Build a deterministic Markdown summary from recorded session state."""
        counts = self.audit_counts()
        lines = [
            "# OpsPilot Session Summary",
            "",
            f"- **Session:** `{self.id}`",
            f"- **Title:** {self.title or '(untitled)'}",
            f"- **Workspace:** `{self.workspace}`",
            f"- **Started:** {self.started_at or '(unknown)'}",
            f"- **Status:** {self.status}",
            f"- **Total Cost:** {_fmt_cost(self.spent_usd)}",
            "",
            "## Activity",
            "",
            f"- **Turns:** {counts['turns']}",
            f"- **Model calls:** {counts['model_calls']}",
            f"- **Tool calls:** {counts['tool_calls']}",
            "",
            "## Changes",
            "",
        ]
        if not self.changes:
            lines.append("No changes proposed.")
        else:
            lines.extend([
                "| ID | File | Status | Reason | Note |",
                "|---|---|---|---|---|",
            ])
            for c in self.changes.values():
                lines.append(
                    f"| {_md_cell(c.id)} | `{_md_cell(c.path)}` | {_md_cell(c.status)} | "
                    f"{_md_cell(c.reason)} | {_md_cell(c.note)} |"
                )
        lines.append("")
        return "\n".join(lines)

    def end(self) -> Path:
        """Mark the session ended, persist metadata/state, and write summary.md."""
        self.status = "ended"
        self.save()
        summary_path = self.dir / "summary.md"
        _atomic_write_text(summary_path, self.build_summary())
        return summary_path


def load_session(session_id: str) -> Session:
    """Load a persisted Session by ID."""
    return Session.load(session_id)


def list_sessions() -> list[dict]:
    """Scan SESSIONS_DIR and return saved session summaries sorted newest first."""
    if not SESSIONS_DIR.is_dir():
        return []
    entries: list[tuple[tuple[str, float, str], dict]] = []
    for d in SESSIONS_DIR.iterdir():
        if not d.is_dir():
            continue
        meta_path = d / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = Session.load_meta(d)
            if not isinstance(meta, dict):
                continue
            sid = str(meta.get("id") or d.name)
            started_at = str(meta.get("started_at") or _start_time_from_id(sid) or "")
            item = {
                "id": sid,
                "title": str(meta.get("title") or ""),
                "workspace": str(meta.get("workspace") or ""),
                "spent_usd": float(meta.get("spent_usd", 0.0)),
                "status": str(meta.get("status") or "active"),
                "started_at": started_at,
            }
            mtime = meta_path.stat().st_mtime
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            continue
        entries.append(((started_at, mtime, sid), item))
    entries.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in entries]
