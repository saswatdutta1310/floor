"""Read-only Textual TUI viewer driven by the event reducer."""
from __future__ import annotations

import difflib
from pathlib import Path

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.widgets import Footer, Static

from floor.card import TaskState, reduce, render_card
from floor.db import Event, connect, iter_events, list_tasks, verify_chain

_PHASES = ("SNAP", "EDIT", "CHECK", "RETRY", "ESCALATE", "PROOF")


def _left_text(s: TaskState) -> str:
    strip = "\n".join(f"[bold reverse] {p} [/]" if p == s.phase else f"  {p}" for p in _PHASES)
    return (
        f"{strip}\n\n"
        f"task: {s.task_id or 'none'}\n"
        f"status: {s.status}\n"
        f"attempts: {len(s.attempts)}\n"
        f"tests: {s.tests_status}\n"
        f"blast: {len(s.files_touched)}/{s.max_files} files, {s.lines_touched}/{s.max_lines} lines"
    )


def _center_text(events: list[Event], s: TaskState) -> str:
    lines: list[str] = []
    for ev in events:
        d = ev.data if isinstance(ev.data, dict) else {}
        if ev.kind == "tool_call" and d.get("name") == "edit":
            a = d.get("args") or {}
            p, old, new = str(a.get("path", "")), str(a.get("old", "")), str(a.get("new", ""))
            diff = difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{p}", f"b/{p}")  # noqa: E501
            lines.extend(escape(ln.rstrip("\n")) for ln in diff)
        elif ev.kind == "policy_block":
            lines.append(f"[bold red]━━ POLICY BLOCK: {escape(str(d.get('reason', '')))} ━━[/]")
        elif ev.kind == "check_result" and (d.get("exit_code") != 0 or d.get("timed_out")):
            lines.append(f"[bold red]━━ CHECK FAILED (exit {d.get('exit_code')}) ━━[/]")
        elif ev.kind == "approval" and d.get("approved") is None:
            lines.append(f"[bold yellow]━━ PENDING APPROVAL: {escape(str(d.get('kind', '')))} ━━[/]")  # noqa: E501
    if s.files_touched or s.lines_touched:
        if len(s.files_touched) >= 0.8 * s.max_files or s.lines_touched >= 0.8 * s.max_lines:
            lines.append(f"[bold yellow]━━ NEAR CAP: {len(s.files_touched)}/{s.max_files} files, {s.lines_touched}/{s.max_lines} lines ━━[/]")  # noqa: E501
    return "\n".join(lines) or "[dim]No edits or barriers yet.[/]"


class FloorApp(App[None]):
    """Single-screen read-only TUI for floor."""

    CSS = """
    #main { height: 1fr; }
    #left { width: 28; border: solid $primary; padding: 1; }
    #center { width: 1fr; border: solid $primary; padding: 1; }
    #coach { width: 28; border: solid $accent; padding: 1; display: none; }
    #bottom { height: 11; border: solid $primary; padding: 0 1; }
    #too-small { display: none; content-align: center middle; height: 1fr; }
    """
    BINDINGS = [("q", "quit", "Quit"), ("c", "toggle_coach", "Coach")]

    def __init__(self, db_path: Path, root: Path, task_id: str | None = None) -> None:
        super().__init__()
        self.db_path, self.root, self.task_id = db_path, root, task_id
        self.events: list[Event] = []
        self.state: TaskState = reduce([])

    def compose(self) -> ComposeResult:
        yield Static("terminal too small (need 80x24)", id="too-small")
        with Vertical(id="workspace"):
            with Horizontal(id="main"):
                yield Static(id="left")
                with VerticalScroll(id="center"):
                    yield Static(id="center-body")
                yield Static("Coach (coming in Task 6)", id="coach")
            yield Static(id="bottom")
        yield Footer()

    def on_mount(self) -> None:
        self._load_events()
        self._refresh_view()

    def on_resize(self, event: Resize) -> None:
        small = event.size.width < 80 or event.size.height < 24
        self.query_one("#too-small").styles.display = "block" if small else "none"
        self.query_one("#workspace").styles.display = "none" if small else "block"

    def _load_events(self) -> None:
        if not self.db_path.is_file():
            self.events, self.state = [], reduce([])
            return
        conn = connect(self.db_path)
        try:
            tid = self.task_id or (t[0].task_id if (t := list_tasks(conn)) else None)
            if tid is None:
                self.events, self.state = [], reduce([])
                return
            self.task_id = tid
            self.events = list(iter_events(conn, tid))
            self.state = reduce(self.events, verify_chain(conn, tid).ok)
        finally:
            conn.close()

    def _refresh_view(self) -> None:
        self.query_one("#left", Static).update(_left_text(self.state))
        self.query_one("#center-body", Static).update(_center_text(self.events, self.state))
        self.query_one("#bottom", Static).update(escape(render_card(self.state)))

    def action_toggle_coach(self) -> None:
        coach = self.query_one("#coach")
        coach.styles.display = "none" if coach.styles.display == "block" else "block"
