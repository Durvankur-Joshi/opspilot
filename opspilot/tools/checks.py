"""Allowlisted check runner inside the session workspace."""

from pathlib import PurePosixPath
import shlex
import subprocess
from ..config import ALLOWED_CHECKS, ALLOWED_GIT
from .files import ToolError, clip, is_blocked_parts

_DISALLOWED_RUFF_FLAGS = {"--fix", "--fix-only", "--unsafe-fixes", "--add-noqa", "-o"}
_DISALLOWED_RUFF_PREFIXES = ("--fix=", "--output-file")


def _arg_hits_blocked_path(arg: str) -> bool:
    """Return True if a git argument or rev:path target references a blocked path."""
    candidates = [arg]
    if ":" in arg:
        candidates.append(arg.rsplit(":", 1)[-1])
    for candidate in candidates:
        parts = tuple(p for p in PurePosixPath(candidate).parts if p not in ("/", "."))
        if is_blocked_parts(parts):
            return True
    return False


def run_check(session, command: str) -> str:
    """Run an allowlisted command without a shell inside the workspace."""
    argv = shlex.split(command)
    if not argv or argv[0] not in ALLOWED_CHECKS:
        raise ToolError(f"Only these programs are allowed: {sorted(ALLOWED_CHECKS)}")
    if argv[0] == "ruff":
        if len(argv) < 2 or argv[1] != "check":
            raise ToolError("Only 'ruff check' is allowed.")
        for arg in argv[2:]:
            if arg in _DISALLOWED_RUFF_FLAGS or arg.startswith(_DISALLOWED_RUFF_PREFIXES):
                raise ToolError(f"Disallowed ruff flag: {arg}")
    if argv[0] == "git":
        if len(argv) < 2 or argv[1] not in ALLOWED_GIT:
            raise ToolError(f"Only git {sorted(ALLOWED_GIT)} is allowed.")
        for arg in argv[2:]:
            if arg == "--output" or arg.startswith("--output="):
                raise ToolError(f"Disallowed git flag: {arg}")
            if argv[1] in {"show", "diff", "log"} and not arg.startswith("-") and _arg_hits_blocked_path(arg):
                raise ToolError(f"Blocked path in git {argv[1]}: {arg}")
    r = subprocess.run(
        argv,
        cwd=session.workspace,
        capture_output=True,
        text=True,
        timeout=300,
        shell=False,
    )
    return clip(f"exit={r.returncode}\n--- stdout ---\n{r.stdout}\n--- stderr ---\n{r.stderr}")
