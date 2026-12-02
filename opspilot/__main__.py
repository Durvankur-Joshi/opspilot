"""CLI entry point for the OpsPilot agent."""

import argparse
import time
from pathlib import Path
from .loop import run_turn
from .session import Session
from .tools import apply_change, reject_change
from .ui import TerminalUI


def main() -> None:
    """Run the interactive OpsPilot CLI session."""
    parser = argparse.ArgumentParser(prog="opspilot", description="OpsPilot agent CLI")
    parser.add_argument("action", nargs="?", choices=["start"], default="start")
    parser.add_argument("--workspace", required=True, help="Path to target workspace")
    parser.add_argument("--title", default="", help="Optional session title")
    ns = parser.parse_args()

    ui = TerminalUI()
    ws = Path(ns.workspace).resolve()
    if not ws.is_dir():
        ui.show_error(f"workspace not found or not a folder: {ws}")
        raise SystemExit(1)

    s = Session(id=time.strftime("s_%Y%m%d_%H%M%S"), workspace=ws, title=ns.title)
    ui.banner(s)

    while True:
        try:
            line = ui.prompt()
        except (KeyboardInterrupt, EOFError):
            ui.show_info("Session ended.")
            break
        if not line:
            continue
        cmd, *args = line.split()
        if cmd == "/end":
            ui.show_info("Session ended.")
            break
        elif cmd == "/help":
            ui.show_help()
        elif cmd == "/changes":
            ui.show_changes(s.changes)
        elif cmd == "/accept":
            if not args:
                ui.show_error("usage: /accept <ids...|all>")
                continue
            ids = (
                [c.id for c in s.changes.values() if c.status == "pending"]
                if args == ["all"]
                else args
            )
            if not ids:
                ui.show_info("No pending changes to accept.")
                continue
            for cid in ids:
                msg = apply_change(s, cid)
                ui.show_review_result(msg)
                s.pending_notes.append(f"[review] {msg}")
        elif cmd == "/reject":
            if not args:
                ui.show_error("usage: /reject <id> [reason]")
                continue
            cid, reason = args[0], " ".join(args[1:]) or "no reason given"
            msg = reject_change(s, cid, reason)
            ui.show_review_result(msg)
            s.pending_notes.append(f"[review] {msg}: {reason}")
        elif cmd == "/cost":
            ui.show_cost(s)
        else:
            run_turn(s, line, ui=ui)


if __name__ == "__main__":
    main()
