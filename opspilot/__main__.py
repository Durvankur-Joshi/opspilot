"""CLI entry point for the OpsPilot agent."""

import argparse
import json
import time
from pathlib import Path
from dotenv import load_dotenv
from .loop import run_turn
from .session import Session, list_sessions
from .tools import apply_change, reject_change
from .ui import TerminalUI


def _load_for_cli(session_id: str, ui: TerminalUI) -> Session | None:
    """Load a saved session and verify its workspace directory still exists."""
    try:
        loaded = Session.load(session_id)
    except (FileNotFoundError, KeyError, ValueError, json.JSONDecodeError) as e:
        ui.show_error(f"Could not load session '{session_id}': {e}")
        return None
    if not loaded.workspace.is_dir():
        ui.show_error(f"Workspace folder no longer exists: {loaded.workspace}")
        return None
    return loaded


def _reload_after_error(session: Session, ui: TerminalUI) -> Session:
    """Restore the last cleanly saved session state after a failed or interrupted turn."""
    try:
        return Session.load(session.id)
    except FileNotFoundError:
        return Session(
            id=session.id,
            workspace=session.workspace,
            title=session.title,
            status=session.status,
            started_at=session.started_at,
        )
    except (KeyError, ValueError, json.JSONDecodeError, OSError) as e:
        ui.show_error(f"Could not reload saved state for '{session.id}': {e}")
        return session


def main() -> None:
    """Run the interactive OpsPilot CLI session."""
    load_dotenv(Path.cwd() / ".env")
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    parser = argparse.ArgumentParser(prog="opspilot", description="OpsPilot agent CLI")
    parser.add_argument("action", nargs="?", choices=["start", "resume", "sessions"], default="start")
    parser.add_argument("session_id", nargs="?", default=None, help="Session ID to resume")
    parser.add_argument("--workspace", default=None, help="Path to target workspace (required for start)")
    parser.add_argument("--title", default="", help="Optional session title")
    ns = parser.parse_args()

    ui = TerminalUI()
    if ns.action == "sessions":
        if ns.session_id is not None:
            parser.error(f"unexpected argument for 'sessions': {ns.session_id}")
        if ns.workspace is not None:
            parser.error("--workspace is not used with 'sessions'")
        ui.show_sessions(list_sessions())
        return
    elif ns.action == "resume":
        if not ns.session_id:
            parser.error("session_id is required for 'resume'")
        if ns.workspace is not None:
            parser.error("--workspace is not used with 'resume'; workspace is loaded from meta.json")
        s = _load_for_cli(ns.session_id, ui)
        if s is None:
            raise SystemExit(1)
        ui.banner(s, resumed=True)
    else:
        if ns.session_id is not None:
            parser.error(f"unexpected argument for 'start': {ns.session_id}")
        if not ns.workspace:
            parser.error("--workspace is required for 'start'")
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
            summary_path = s.end()
            ui.show_info(f"Session ended. Summary written to {summary_path}")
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
            s.save_state()
        elif cmd == "/reject":
            if not args:
                ui.show_error("usage: /reject <id> [reason]")
                continue
            cid, reason = args[0], " ".join(args[1:]) or "no reason given"
            msg = reject_change(s, cid, reason)
            ui.show_review_result(msg)
            s.pending_notes.append(f"[review] {msg}: {reason}")
            s.save_state()
        elif cmd == "/cost":
            ui.show_cost(s)
        elif cmd == "/sessions":
            ui.show_sessions(list_sessions(), current_id=s.id)
        elif cmd == "/resume":
            if len(args) != 1:
                ui.show_error("usage: /resume <session_id>")
                continue
            loaded = _load_for_cli(args[0], ui)
            if loaded is not None:
                s = loaded
                ui.banner(s, resumed=True)
        else:
            try:
                run_turn(s, line, ui=ui)
            except KeyboardInterrupt:
                s = _reload_after_error(s, ui)
                ui.show_info("Turn interrupted; restored last saved state.")
            except Exception as e:
                s = _reload_after_error(s, ui)
                ui.show_error(f"Turn failed ({type(e).__name__}: {e}). Restored last saved state.")


if __name__ == "__main__":
    main()
