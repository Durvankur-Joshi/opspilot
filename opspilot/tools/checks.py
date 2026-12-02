"""Allowlisted check runner inside the session workspace."""

import shlex
import subprocess
from ..config import ALLOWED_CHECKS, ALLOWED_GIT
from .files import ToolError, clip


def run_check(session, command: str) -> str:
    """Run an allowlisted command without a shell inside the workspace."""
    argv = shlex.split(command)
    if not argv or argv[0] not in ALLOWED_CHECKS:
        raise ToolError(f"Only these programs are allowed: {sorted(ALLOWED_CHECKS)}")
    if argv[0] == "git" and (len(argv) < 2 or argv[1] not in ALLOWED_GIT):
        raise ToolError(f"Only git {sorted(ALLOWED_GIT)} is allowed.")
    r = subprocess.run(
        argv,
        cwd=session.workspace,
        capture_output=True,
        text=True,
        timeout=300,
        shell=False,
    )
    return clip(f"exit={r.returncode}\n--- stdout ---\n{r.stdout}\n--- stderr ---\n{r.stderr}")
