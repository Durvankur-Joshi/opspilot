"""Session, Change, and audit logging models."""

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from .config import SESSIONS_DIR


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
