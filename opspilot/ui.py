"""Rich terminal UI for OpsPilot CLI output and streaming responses."""

import re
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from .config import MODEL, SESSION_CAP_USD, TURN_CAP_USD
from .tools.changes import diff_of

_STATUS_STYLES = {
    "pending": "yellow",
    "accepted": "green",
    "rejected": "red",
    "failed": "bold red",
}


def _fmt_usd(amount: float) -> str:
    """Format a USD spend amount concisely."""
    if amount <= 0:
        return "$0.00"
    if amount < 0.01:
        return f"${amount:.4f}"
    return f"${amount:.2f}"


def _truncate(text: str, limit: int = 80) -> str:
    """Collapse whitespace and truncate text cleanly."""
    clean = " ".join(str(text).splitlines()).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def _format_tool_args(name: str, args: dict) -> str:
    """Format tool arguments into a concise single-line summary."""
    if name == "list_files":
        path = args.get("path", ".")
        pattern = args.get("pattern")
        return f"{path} ({pattern})" if pattern else str(path)
    if name == "read_file":
        path = str(args.get("path", ""))
        offset = args.get("offset")
        limit = args.get("limit")
        if offset is not None or limit is not None:
            start = offset if offset is not None else 1
            end = f"{start + limit - 1}" if limit is not None else ""
            return f"{path} ({start}..{end})"
        return path
    if name == "search":
        parts = [f"/{args.get('regex', '')}/"]
        if args.get("path"):
            parts.append(f"in {args['path']}")
        if args.get("glob"):
            parts.append(f"({args['glob']})")
        return _truncate(" ".join(parts), 80)
    if name in ("propose_edit", "propose_new_file"):
        path = args.get("path", "")
        reason = args.get("reason", "")
        summary = f"{path} — {reason}" if reason else str(path)
        return _truncate(summary, 80)
    if name == "run_check":
        return _truncate(str(args.get("command", "")), 80)
    if name == "verify_changes":
        tp = args.get("test_path")
        return _truncate(str(tp), 80) if tp else "all pending changes"
    pairs = ", ".join(f"{k}={v}" for k, v in args.items())
    return _truncate(pairs, 80)


def _format_tool_badge(name: str, payload: dict) -> str:
    """Build a Rich-markup status badge from a tool response payload."""
    if "error" in payload:
        first_line = str(payload["error"]).splitlines()[0] if payload["error"] else "error"
        return f"[red]✗ {escape(_truncate(first_line, 90))}[/]"
    result = str(payload.get("result", ""))
    if name in ("propose_edit", "propose_new_file"):
        m = re.search(r"\b(c\d+)\b", result)
        return f"[green]✓ queued {escape(m.group(1))}[/]" if m else "[green]✓[/]"
    if name == "run_check":
        m = re.match(r"exit=(-?\d+)", result)
        if m:
            code = int(m.group(1))
            if code == 0:
                return "[green]✓ exit 0[/]"
            return f"[yellow]! exit {code}[/]"
    if name == "verify_changes":
        if result.startswith("status: regressions") or result.startswith("status: timeout"):
            return f"[red]! {escape(result.splitlines()[0].split(': ', 1)[-1])}[/]"
        if result.startswith("status: could_not_verify") or result.startswith("status: no_changes"):
            return f"[yellow]! {escape(result.splitlines()[0].split(': ', 1)[-1])}[/]"
        if result.startswith("status: ok"):
            return "[green]✓ verified[/]"
    return "[green]✓[/]"


class _ResponseStream:
    """Incrementally renders streamed Markdown inside a live-updating Rich panel."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._buffer = ""
        self._live: Live | None = None

    def _make_panel(self, text: str) -> Panel:
        return Panel(
            Markdown(text),
            title="[bold green]OpsPilot[/]",
            title_align="left",
            border_style="green",
            padding=(1, 2),
        )

    def append(self, chunk: str) -> None:
        """Append a text chunk and update the transient live Markdown panel."""
        if not chunk:
            return
        self._buffer += chunk
        if self._live is None:
            self._live = Live(
                self._make_panel(self._buffer),
                console=self._console,
                refresh_per_second=12,
                transient=True,
            )
            self._live.start()
        else:
            self._live.update(self._make_panel(self._buffer))

    def finish(self) -> None:
        """Stop the transient live view and print the final formatted panel once."""
        if self._live is not None:
            self._live.stop()
            self._live = None
        final_text = self._buffer.strip()
        if final_text:
            self._console.print()
            self._console.print(self._make_panel(final_text))


class TerminalUI:
    """Rich-backed terminal presenter for OpsPilot sessions and turns."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()
        self._tools_header_shown = False

    def banner(self, session, resumed: bool = False) -> None:
        """Display the session metadata and command summary banner."""
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold dim")
        grid.add_column()
        grid.add_row("Session", escape(session.id))
        grid.add_row("Workspace", escape(str(session.workspace)))
        if session.title:
            grid.add_row("Title", escape(session.title))
        grid.add_row("Model", escape(MODEL))
        if resumed:
            pending_count = sum(1 for c in session.changes.values() if c.status == "pending")
            status_suffix = " · ended" if getattr(session, "status", "active") == "ended" else ""
            grid.add_row(
                "Restored",
                f"{len(session.messages)} messages · {len(session.changes)} changes "
                f"({pending_count} pending) · {_fmt_usd(session.spent_usd)} spent{status_suffix}",
            )
        grid.add_row(
            "Commands",
            "[cyan]/changes[/]  [cyan]/verify[/]  [cyan]/review[/]  [cyan]/accept[/]  [cyan]/reject[/]  "
            "[cyan]/cost[/]  [cyan]/sessions[/]  [cyan]/resume[/]  [cyan]/help[/]  [cyan]/end[/]",
        )
        title = "[bold cyan]OpsPilot[/] [dim](resumed)[/]" if resumed else "[bold cyan]OpsPilot[/]"
        self.console.print(
            Panel(grid, title=title, title_align="left", border_style="cyan")
        )

    def prompt(self) -> str:
        """Prompt for user input."""
        return self.console.input("\n[bold cyan]you>[/] ").strip()

    def show_error(self, message: str) -> None:
        """Print an error message."""
        self.console.print(f"[red]{escape(message)}[/]")

    def show_info(self, message: str) -> None:
        """Print an informational message."""
        self.console.print(f"[dim]{escape(message)}[/]")

    def show_help(self) -> None:
        """Display available CLI commands."""
        table = Table(show_header=False, box=None, padding=(0, 2))
        table.add_column(style="bold cyan")
        table.add_column()
        table.add_row("/changes", "List proposed changes and view pending diffs")
        table.add_row(escape("/verify [test_path]"), "Test pending changes against baseline pytest in a temp copy")
        table.add_row(escape("/review [revise]"), "Run Layer A + Layer B review on pending changes (or revise once)")
        table.add_row(escape("/accept <ids...|all>"), "Apply pending proposed changes")
        table.add_row(escape("/reject <id> [reason]"), "Reject a pending change with an optional reason")
        table.add_row("/cost", "Show session spend and caps")
        table.add_row("/sessions", "List saved sessions (newest first)")
        table.add_row(escape("/resume <id>"), "Load and switch to a saved session")
        table.add_row("/help", "Show this command reference")
        table.add_row("/end", "End the session and write summary.md")
        self.console.print(
            Panel(table, title="[bold cyan]Commands[/]", title_align="left", border_style="cyan")
        )

    def show_cost(self, session) -> None:
        """Display current session spend against configured caps."""
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="bold dim")
        grid.add_column()
        grid.add_row("Session Spend", f"{_fmt_usd(session.spent_usd)} / {_fmt_usd(SESSION_CAP_USD)}")
        grid.add_row("Turn Cap", _fmt_usd(TURN_CAP_USD))
        self.console.print(
            Panel(grid, title="[bold blue]Cost[/]", title_align="left", border_style="blue")
        )

    def show_sessions(self, sessions: list[dict], current_id: str | None = None) -> None:
        """Render saved sessions in a table sorted newest first."""
        if not sessions:
            self.console.print("[dim]No saved sessions found.[/]")
            return
        table = Table(show_header=True, header_style="bold dim", box=None, padding=(0, 2))
        table.add_column("ID", style="bold")
        table.add_column("Title")
        table.add_column("Workspace", style="cyan")
        table.add_column("Spend", justify="right")
        table.add_column("Status")
        for item in sessions:
            sid = item.get("id", "")
            sid_label = f"{escape(sid)} [dim](current)[/]" if current_id and sid == current_id else escape(sid)
            title = escape(item.get("title") or "(untitled)")
            workspace = escape(item.get("workspace") or "")
            spend = _fmt_usd(float(item.get("spent_usd", 0.0)))
            status = item.get("status", "active")
            status_style = "green" if status == "active" else "dim"
            table.add_row(
                sid_label,
                title,
                workspace,
                spend,
                f"[{status_style}]{escape(status)}[/]",
            )
        self.console.print(
            Panel(table, title="[bold cyan]Sessions[/]", title_align="left", border_style="cyan")
        )

    def show_changes(self, changes: dict) -> None:
        """Render the list of proposed changes and unified diffs for pending items."""
        if not changes:
            self.console.print("[dim]No proposed changes in this session yet.[/]")
            return
        self.console.print()
        self.console.print(Rule("[bold]Proposed Changes[/]", align="left", style="cyan"))
        for c in changes.values():
            style = _STATUS_STYLES.get(c.status, "white")
            note_part = f" [dim]({escape(c.note)})[/]" if c.note else ""
            self.console.print(
                f"  [{style}]{escape(c.status)}[/] [bold]{escape(c.id)}[/] "
                f"[cyan]{escape(c.path)}[/]: {escape(c.reason)}{note_part}"
            )
            if c.status == "pending":
                diff_text = diff_of(c) or "(empty diff)"
                self.console.print(
                    Panel(
                        Syntax(diff_text, "diff", theme="monokai", word_wrap=True),
                        title=f"[yellow]{escape(c.id)}[/] [dim]{escape(c.path)}[/]",
                        title_align="left",
                        border_style="yellow",
                    )
                )

    def show_review_result(self, msg: str) -> None:
        """Render the outcome of an /accept or /reject action."""
        if msg.endswith(" applied"):
            self.console.print(f"[green]✓ {escape(msg)}[/]")
        elif msg.endswith(" rejected"):
            self.console.print(f"[yellow]✗ {escape(msg)}[/]")
        else:
            self.console.print(f"[red]! {escape(msg)}[/]")

    def start_turn(self) -> None:
        """Reset per-turn display state."""
        self._tools_header_shown = False

    def thinking(self, message: str = "Thinking..."):
        """Return a Rich status spinner context manager."""
        return self.console.status(f"[dim]{escape(message)}[/]", spinner="dots")

    def tool_call(self, name: str, args: dict, payload: dict) -> None:
        """Print one concisely formatted tool activity line."""
        if not self._tools_header_shown:
            self.console.print()
            self.console.print(Rule("[dim]Tool Activity[/]", align="left", style="dim"))
            self._tools_header_shown = True
        summary = _format_tool_args(name, args)
        badge = _format_tool_badge(name, payload)
        self.console.print(f"  [bold magenta]{escape(name)}[/] {escape(summary)}  {badge}")

    def response_stream(self) -> _ResponseStream:
        """Create a live Markdown response stream renderer."""
        return _ResponseStream(self.console)

    def turn_footer(
        self,
        turn_cost: float,
        session_cost: float,
        pending_ids: list[str],
        stopped_reason: str | None = None,
    ) -> None:
        """Print turn completion metadata or a stopped-turn warning panel."""
        if stopped_reason:
            grid = Table.grid(padding=(0, 2))
            grid.add_column(style="bold dim")
            grid.add_column()
            grid.add_row("Reason", escape(stopped_reason))
            grid.add_row("Turn Cost", _fmt_usd(turn_cost))
            grid.add_row("Session Spend", _fmt_usd(session_cost))
            grid.add_row("Pending Kept", escape(", ".join(pending_ids)) if pending_ids else "none")
            self.console.print(
                Panel(
                    grid,
                    title="[bold yellow]Turn Stopped[/]",
                    title_align="left",
                    border_style="yellow",
                )
            )
            return

        footer = f"[dim]Turn: {_fmt_usd(turn_cost)}  •  Session: {_fmt_usd(session_cost)}[/]"
        if pending_ids:
            ids_str = ", ".join(pending_ids)
            count = len(pending_ids)
            footer += (
                f"  [yellow]•  {count} pending ({escape(ids_str)}) "
                "— run /changes or /accept all[/]"
            )
        self.console.print(footer)

    def show_verification(self, report) -> None:
        """Render a structured verification report panel."""
        border_map = {
            "ok": "green",
            "regressions": "red",
            "timeout": "red",
            "could_not_verify": "yellow",
            "no_changes": "dim",
        }
        border = border_map.get(report.status, "cyan")
        title_map = {
            "ok": "[bold green]Verification Passed[/]",
            "regressions": "[bold red]Verification Failed (Regressions)[/]",
            "timeout": "[bold red]Verification Timed Out[/]",
            "could_not_verify": "[bold yellow]Could Not Verify[/]",
            "no_changes": "[bold dim]Nothing to Verify[/]",
        }
        title = title_map.get(report.status, "[bold cyan]Verification[/]")

        parts: list[str] = [escape(report.message)]
        if report.tested_ids:
            parts.append(f"[dim]Pending changes tested:[/] {escape(', '.join(report.tested_ids))}")
        if report.apply_failures:
            parts.append("\n[bold red]Apply failures in temp copy:[/]")
            for cid, err in report.apply_failures.items():
                parts.append(f"  [red]• {escape(cid)}: {escape(err)}[/]")

        has_counts = any(
            [
                report.fixed,
                report.newly_broken,
                report.still_failing,
                report.unchanged,
                report.new_passed,
                report.new_failed,
            ]
        )
        if has_counts:
            parts.append("")
            parts.append(
                f"  [green]Fixed:[/] {len(report.fixed)}   "
                f"[red]Newly broken:[/] {len(report.newly_broken)}   "
                f"[yellow]Still failing:[/] {len(report.still_failing)}   "
                f"[dim]Unchanged:[/] {len(report.unchanged)}"
            )
            if report.new_passed or report.new_failed:
                parts.append(
                    f"  [green]New passed:[/] {len(report.new_passed)}   "
                    f"[red]New failed:[/] {len(report.new_failed)}"
                )

        for label, style, items in (
            ("Fixed", "green", report.fixed),
            ("Newly broken", "red", report.newly_broken),
            ("Still failing", "yellow", report.still_failing),
            ("New passed", "green", report.new_passed),
            ("New failed", "red", report.new_failed),
        ):
            if items:
                parts.append(f"\n[bold {style}]{label}:[/]")
                for tid in items[:20]:
                    parts.append(f"  [{style}]•[/] {escape(tid)}")
                if len(items) > 20:
                    parts.append(f"  [dim]... and {len(items) - 20} more[/]")

        if report.culprits:
            parts.append("\n[bold red]Isolated culprit changes:[/]")
            for cid, broken in report.culprits.items():
                parts.append(f"  [red]• {escape(cid)}[/]: {escape(', '.join(broken))}")
        if report.isolation_truncated:
            parts.append("\n[dim]Only the first 5 pending changes were isolated individually.[/]")

        self.console.print(
            Panel(
                "\n".join(parts),
                title=title,
                title_align="left",
                border_style=border,
            )
        )

    def show_review(self, report) -> None:
        """Render Layer A deterministic facts separately from Layer B reviewer opinion."""
        if not report.tested_ids:
            self.console.print("[dim]No pending changes to review.[/]")
            return

        la = report.layer_a
        fact_lines = [
            f"[bold]Facts (Deterministic Checks — Layer A)[/]",
            f"  Lines changed: {la.total_lines_changed}   Files: {escape(', '.join(la.files_touched))}",
        ]
        for cid, summary in la.diff_summaries.items():
            fact_lines.append(f"  [dim]{escape(cid)}:[/] {escape(summary)}")
        if la.findings:
            for f in la.findings:
                fact_lines.append(
                    f"  [yellow]! [{escape(f.change_id)}] ({escape(f.check)})[/] {escape(f.message)}"
                )
        else:
            fact_lines.append("  [green]✓ No deterministic rule flags[/]")

        opinion_lines = ["", "[bold]Reviewer Opinion (Model Review — Layer B, advice only — you decide)[/]"]
        border = "cyan"
        lb = report.layer_b
        if lb is None:
            opinion_lines.append("  [dim]Model review was not run.[/]")
        else:
            verdict_styles = {"approve": "green", "caution": "yellow", "block": "red"}
            vstyle = verdict_styles.get(lb.verdict, "yellow")
            border = vstyle
            opinion_lines.append(
                f"  Verdict: [bold {vstyle}]{escape(lb.verdict.upper())}[/]  "
                f"[dim](review cost {_fmt_usd(lb.cost_usd)})[/]"
            )
            if lb.error:
                opinion_lines.append(f"  [yellow]! {escape(lb.error)}[/]")
            if lb.risks:
                sev_styles = {"high": "red", "medium": "yellow", "low": "dim"}
                for r in lb.risks:
                    sstyle = sev_styles.get(r.severity, "white")
                    opinion_lines.append(
                        f"  [{sstyle}]• [{escape(r.severity)}] [{escape(r.change_id)}] "
                        f"({escape(r.category)})[/] {escape(r.explanation)}"
                    )
            elif not lb.error:
                opinion_lines.append("  [green]✓ No risks flagged by model reviewer.[/]")

        self.console.print(
            Panel(
                "\n".join(fact_lines + opinion_lines),
                title="[bold cyan]Change Review[/]",
                title_align="left",
                border_style=border,
            )
        )
