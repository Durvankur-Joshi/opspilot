"""Staged change proposals and user-driven apply/reject helpers."""

import difflib
from ..session import Change
from .files import ToolError, safe_path


def propose_edit(session, path: str, old_text: str, new_text: str, reason: str) -> str:
    """Queue a single-occurrence text replacement for user review."""
    if not old_text:
        raise ToolError("old_text cannot be empty; use propose_new_file for new files.")
    current = safe_path(session, path).read_text(encoding="utf-8")
    count = current.count(old_text)
    if count != 1:
        raise ToolError(
            f"old_text must match exactly once in {path}; it matched {count} times. "
            "Include more surrounding lines."
        )
    cid = f"c{len(session.changes) + 1}"
    session.changes[cid] = Change(cid, path, old_text, new_text, reason)
    return f"Queued as {cid} (NOT applied yet; the user will review it)."


def propose_new_file(session, path: str, content: str, reason: str) -> str:
    """Queue creating a new file for user review."""
    if safe_path(session, path).exists():
        raise ToolError(f"{path} already exists; use propose_edit.")
    cid = f"c{len(session.changes) + 1}"
    session.changes[cid] = Change(cid, path, "", content, reason)
    return f"Queued as {cid} (new file, NOT created yet)."


def apply_change(session, cid: str) -> str:
    """Apply a pending proposed change after verifying it is not stale."""
    if cid not in session.changes:
        return f"unknown change id: {cid}"
    ch = session.changes[cid]
    if ch.status != "pending":
        return f"{cid} skipped: status is {ch.status}"
    try:
        p = safe_path(session, ch.path)
        if ch.old_text == "":
            if p.exists():
                ch.status, ch.note = "failed", "file now exists"
                return f"{cid} failed: file already exists"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(ch.new_text, encoding="utf-8")
        else:
            cur = p.read_text(encoding="utf-8")
            if cur.count(ch.old_text) != 1:
                ch.status, ch.note = "failed", "stale: file changed since proposal"
                return f"{cid} failed: stale (file changed since it was proposed)"
            p.write_text(cur.replace(ch.old_text, ch.new_text, 1), encoding="utf-8")
    except (OSError, ToolError) as e:
        err = f"{type(e).__name__}: {e}"
        ch.status, ch.note = "failed", err
        return f"{cid} failed: {err}"
    ch.status = "accepted"
    return f"{cid} applied"


def reject_change(session, cid: str, reason: str = "") -> str:
    """Mark a pending proposed change as rejected with an optional reason."""
    if cid not in session.changes:
        return f"unknown change id: {cid}"
    ch = session.changes[cid]
    if ch.status != "pending":
        return f"{cid} skipped: status is {ch.status}"
    ch.status = "rejected"
    ch.note = reason or "no reason given"
    return f"{cid} rejected"


def diff_of(ch: Change) -> str:
    """Return a unified diff string for a Change."""
    return "".join(
        difflib.unified_diff(
            ch.old_text.splitlines(True),
            ch.new_text.splitlines(True),
            fromfile=f"a/{ch.path}",
            tofile=f"b/{ch.path}",
        )
    )
