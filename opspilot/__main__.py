"""CLI entry point for the OpsPilot agent."""

import argparse
import getpass
import inspect
import json
import os
import time
from pathlib import Path
from . import __version__, config
from .loop import run_turn
from .reviewer import format_revision_feedback, review_pending_changes
from .session import Session, list_sessions
from .tools import ToolError, apply_change, reject_change, run_verification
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


def _call_run_turn(
    session: Session,
    user_text: str,
    ui: TerminalUI,
    auto_review: bool,
    auto_revise: bool,
) -> str:
    """Invoke run_turn, staying compatible with 3-arg test mocks."""
    params = inspect.signature(run_turn).parameters
    if "auto_review" in params:
        return run_turn(
            session,
            user_text,
            ui=ui,
            auto_review=auto_review,
            auto_revise=auto_revise,
        )
    return run_turn(session, user_text, ui=ui)


def cmd_init() -> None:
    """Prompt for a Gemini API key and save it to ~/.opspilot/.env with 0600 permissions."""
    key = getpass.getpass("Paste your Gemini API key (hidden): ").strip()
    if not key:
        raise SystemExit("No key entered.")
    config.HOME.mkdir(parents=True, exist_ok=True)
    config.ENV_FILE.write_text(f"GEMINI_API_KEY={key}\n", encoding="utf-8")
    try:
        os.chmod(config.ENV_FILE, 0o600)
    except OSError:
        pass
    print(f"Saved to {config.ENV_FILE}")


def main() -> None:
    """Run the interactive OpsPilot CLI session."""
    config.load_env()
    parser = argparse.ArgumentParser(prog="opspilot", description="OpsPilot agent CLI")
    parser.add_argument(
        "action",
        nargs="?",
        choices=["start", "resume", "sessions", "web", "init"],
        default="start",
    )
    parser.add_argument("session_id", nargs="?", default=None, help="Session ID to resume")
    parser.add_argument(
        "--workspace",
        default=None,
        help="Path to target workspace (defaults to current folder)",
    )
    parser.add_argument("--title", default="", help="Optional session title")
    parser.add_argument("--port", type=int, default=8000, help="Port for local Web UI (web action)")
    parser.add_argument(
        "--auto-revise",
        action="store_true",
        help="Send caution/block review verdicts back to the executor for one revision round",
    )
    parser.add_argument("--version", action="version", version=f"opspilot {__version__}")
    ns = parser.parse_args()

    ui = TerminalUI()
    if ns.action == "init":
        if ns.session_id is not None:
            parser.error(f"unexpected argument for 'init': {ns.session_id}")
        if ns.workspace is not None:
            parser.error("--workspace is not used with 'init'")
        cmd_init()
        return
    elif ns.action == "web":
        if ns.session_id is not None:
            parser.error(f"unexpected argument for 'web': {ns.session_id}")
        if ns.workspace is not None:
            parser.error("--workspace is not used with 'web'; select or create workspaces in the browser")
        from .web import run_server

        ui.show_info(f"Starting OpsPilot Web UI at http://127.0.0.1:{ns.port}")
        run_server(port=ns.port)
        return
    elif ns.action == "sessions":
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
        ws = Path(ns.workspace or ".").resolve()
        if not ws.is_dir():
            ui.show_error(f"workspace not found or not a folder: {ws}")
            raise SystemExit(1)
        s = Session(id=time.strftime("s_%Y%m%d_%H%M%S"), workspace=ws, title=ns.title)
        ui.banner(s)

    last_user_task = ""
    last_verify_text = ""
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
        elif cmd == "/verify":
            if len(args) > 1:
                ui.show_error("usage: /verify [test_path]")
                continue
            test_path = args[0] if args else ""
            try:
                with ui.thinking("Verifying pending changes in temp copy..."):
                    report = run_verification(s, test_path=test_path)
            except ToolError as e:
                ui.show_error(str(e))
                continue
            ui.show_verification(report)
            last_verify_text = report.format_text()
        elif cmd == "/review":
            if len(args) > 1 or (args and args[0] != "revise"):
                ui.show_error("usage: /review [revise]")
                continue
            with ui.thinking("Reviewing pending changes..."):
                report = review_pending_changes(
                    s,
                    last_user_task or s.title or "",
                    verification_text=last_verify_text,
                )
            ui.show_review(report)
            if report.tested_ids:
                s.save_state()
            if (
                args == ["revise"]
                and report.layer_b is not None
                and report.layer_b.verdict in ("caution", "block")
            ):
                ui.show_info("Sending reviewer concerns to executor for 1 revision round...")
                try:
                    _call_run_turn(
                        s,
                        format_revision_feedback(report),
                        ui=ui,
                        auto_review=False,
                        auto_revise=False,
                    )
                except KeyboardInterrupt:
                    s = _reload_after_error(s, ui)
                    ui.show_info("Revision interrupted; restored last saved state.")
                except Exception as e:
                    s = _reload_after_error(s, ui)
                    ui.show_error(f"Revision failed ({type(e).__name__}: {e}). Restored last saved state.")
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
            last_user_task = line
            try:
                _call_run_turn(
                    s,
                    line,
                    ui=ui,
                    auto_review=True,
                    auto_revise=ns.auto_revise,
                )
            except KeyboardInterrupt:
                s = _reload_after_error(s, ui)
                ui.show_info("Turn interrupted; restored last saved state.")
            except Exception as e:
                s = _reload_after_error(s, ui)
                ui.show_error(f"Turn failed ({type(e).__name__}: {e}). Restored last saved state.")


if __name__ == "__main__":
    main()
