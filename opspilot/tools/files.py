"""Path safety jail and read-only workspace tools."""

import re
from pathlib import Path
from ..config import (
    BLOCKED_DIRS,
    BLOCKED_NAMES,
    BLOCKED_PREFIXES,
    BLOCKED_SUFFIXES,
    DEFAULT_READ_LIMIT,
    MAX_TOOL_RESULT_CHARS,
)


class ToolError(Exception):
    """Raised when a tool call is invalid or blocked by guardrails."""


def is_blocked_parts(parts: tuple[str, ...]) -> bool:
    """Return True if path parts touch a blocked directory or sensitive file."""
    if not parts:
        return False
    if any(part in BLOCKED_DIRS for part in parts):
        return True
    raw_name = parts[-1]
    name = raw_name.lower()
    suffix = Path(raw_name).suffix.lower()
    if raw_name in BLOCKED_NAMES or suffix in BLOCKED_SUFFIXES:
        return True
    if name.startswith(BLOCKED_PREFIXES):
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    return False


def is_blocked(root: Path, p: Path) -> bool:
    """Return True if p touches a blocked directory or sensitive file inside root."""
    return is_blocked_parts(p.relative_to(root).parts)


def safe_path(session, rel: str) -> Path:
    """Resolve rel inside the session workspace and reject blocked or escaping paths."""
    root = session.workspace.resolve()
    p = (root / rel).resolve()
    if not p.is_relative_to(root):
        raise ToolError(f"Path is outside the workspace: {rel}")
    if is_blocked(root, p):
        raise ToolError(f"Path is blocked: {rel}")
    return p


def clip(text: str) -> str:
    """Truncate overly long tool outputs with an explicit truncation notice."""
    if len(text) <= MAX_TOOL_RESULT_CHARS:
        return text
    return text[:MAX_TOOL_RESULT_CHARS] + (
        f"\n[truncated: {len(text):,} chars total. Use read_file with offset/limit for more.]"
    )


def list_files(session, path: str = ".", pattern: str = "*") -> str:
    """List files under a workspace directory matching a glob pattern."""
    root = session.workspace.resolve()
    base = safe_path(session, path)
    hits = [
        str(p.relative_to(root))
        for p in base.rglob(pattern)
        if p.is_file() and not is_blocked(root, p)
    ]
    return clip("\n".join(sorted(hits)[:2000]) or "(no files)")


def read_file(session, path: str, offset: int = 1, limit: int = DEFAULT_READ_LIMIT) -> str:
    """Read a text file with 1-based line numbers using offset and limit."""
    if offset < 1 or limit < 1:
        raise ToolError("offset and limit must be >= 1")
    lines = safe_path(session, path).read_text(encoding="utf-8", errors="replace").splitlines()
    chunk = lines[offset - 1: offset - 1 + limit]
    if not chunk:
        return f"{path} (0 lines returned; total lines: {len(lines)})"
    body = "\n".join(f"{i}\t{line}" for i, line in enumerate(chunk, start=offset))
    return clip(f"{path} (lines {offset}-{offset + len(chunk) - 1} of {len(lines)})\n{body}")


def search(session, regex: str, path: str = ".", glob: str = "*") -> str:
    """Regex search across workspace files, returning file:line: text matches."""
    root = session.workspace.resolve()
    rx, out = re.compile(regex), []
    for p in safe_path(session, path).rglob(glob):
        if not p.is_file() or is_blocked(root, p):
            continue
        try:
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if rx.search(line):
                    out.append(f"{p.relative_to(root)}:{n}: {line.strip()}")
        except (UnicodeDecodeError, OSError):
            continue
        if len(out) >= 300:
            break
    return clip("\n".join(out) or "(no matches)")
