"""CLI entry point for the OpsPilot agent."""

import argparse
import time
from pathlib import Path
from rich.console import Console
from rich.syntax import Syntax
from .loop import run_turn
from .session import Session
from .tools import apply_change, diff_of, reject_change

con = Console()


def main() -> None:
    """Run the interactive OpsPilot CLI session."""
    parser = argparse.ArgumentParser(prog="opspilot", description="OpsPilot agent CLI")
    parser.add_argument("action", nargs="?", choices=["start"], default="start")
    parser.add_argument("--workspace", required=True, help="Path to target workspace")
    parser.add_argument("--title", default="", help="Optional session title")
    ns = parser.parse_args()

    ws = Path(ns.workspace).resolve()
    if not ws.is_dir():
        con.print(f"[red]workspace not found or not a folder: {ws}[/]")
        raise SystemExit(1)
    s = Session(id=time.strftime("s_%Y%m%d_%H%M%S"), workspace=ws, title=ns.title)
    con.print(f"session {s.id} on {ws}")

    while True:
        try:
            line = con.input("[bold cyan]you> [/]").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not line:
            continue
        cmd, *args = line.split()
        if cmd == "/end":
            break
        elif cmd == "/changes":
            for c in s.changes.values():
                con.print(f"[bold]{c.id}[/] {c.status} {c.path}: {c.reason}")
                if c.status == "pending":
                    con.print(Syntax(diff_of(c), "diff"))
        elif cmd == "/accept":
            ids = (
                [c.id for c in s.changes.values() if c.status == "pending"]
                if args == ["all"]
                else args
            )
            for cid in ids:
                msg = apply_change(s, cid)
                con.print(msg)
                s.pending_notes.append(f"[review] {msg}")
        elif cmd == "/reject":
            if not args:
                con.print("usage: /reject <id> [reason]")
                continue
            cid, reason = args[0], " ".join(args[1:]) or "no reason given"
            msg = reject_change(s, cid, reason)
            con.print(msg)
            s.pending_notes.append(f"[review] {msg}: {reason}")
        elif cmd == "/cost":
            con.print(f"session spend: ${s.spent_usd:.2f}")
        else:
            con.print(run_turn(s, line))


if __name__ == "__main__":
    main()
