"""Read-only Textual TUI viewer driven by the event reducer."""
from __future__ import annotations

import difflib
import os
import sqlite3
from pathlib import Path

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Resize
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Static

from floor import snapshot
from floor.card import TaskState, plain_lines, reduce, reduce_until, render_card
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


def _coach_text(events: list[Event], s: TaskState) -> str:
    coach_ev = next((e for e in reversed(events) if e.kind == "coach"), None)
    if coach_ev is None or not isinstance(coach_ev.data, dict):
        tid = s.task_id or "<task>"
        files = f"\n\nFiles: {escape(', '.join(s.files_touched))}" if s.files_touched else ""
        return (
            "[bold]Coach[/]\nNo explanation recorded.\n\n"
            f"Run with --explain or:\nfloor card {escape(tid)} --explain{files}"
        )
    d = coach_ev.data
    lines = [f"[bold]Coach[/] [{escape(str(d.get('badge', 'unverified')))}]", "", escape(str(d.get("text", "")))]  # noqa: E501
    qs, note = d.get("questions") or [], str(d.get("q_note", ""))
    if note or qs:
        lines.extend(["", "[bold]3-question check (unverified)[/]", escape(note)])
        for i, item in enumerate(qs, 1):
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                lines.append(f"{i}. Q: {escape(str(item[0]))}\n   A: {escape(str(item[1]))}")
    return "\n".join(lines)


class UndoModal(ModalScreen[bool]):
    """Confirm modal before restoring a task snapshot."""

    BINDINGS = [("y", "confirm", "Yes"), ("n", "cancel", "No"), ("escape", "cancel", "Cancel")]

    def __init__(self, task_id: str) -> None:
        super().__init__()
        self.task_id = task_id

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Static(f"Undo task {self.task_id}?")
            with Horizontal():
                yield Button("Undo", id="yes", variant="error")
                yield Button("Cancel", id="no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)


class FloorApp(App[None]):
    """Single-screen read-only TUI for floor."""

    CSS = """
    #main { height: 1fr; }
    #left { width: 28; border: solid $primary; padding: 1; }
    #center { width: 1fr; border: solid $primary; padding: 1; }
    #coach { width: 28; border: solid $accent; padding: 1; display: none; }
    #bottom { height: 11; border: solid $primary; padding: 0 1; }
    #too-small { display: none; content-align: center middle; height: 1fr; }
    UndoModal { align: center middle; }
    #modal-box { width: 44; height: 9; border: solid $warning; background: $surface; padding: 1; }
    """
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("c", "toggle_coach", "Coach"),
        ("u", "undo", "Undo"),
        ("[", "scrub_back", "Back"),
        ("]", "scrub_fwd", "Forward"),
    ]

    def __init__(self, db_path: Path, root: Path, task_id: str | None = None) -> None:
        super().__init__()
        self.db_path, self.root, self.task_id = db_path, root, task_id
        self._follow_latest = task_id is None
        self.events: list[Event] = []
        self.state: TaskState = reduce([])
        self.scrub_seq: int | None = None
        self.chain_ok: bool = True

    def compose(self) -> ComposeResult:
        yield Static("terminal too small (need 80x24)", id="too-small")
        with Vertical(id="workspace"):
            with Horizontal(id="main"):
                yield Static(id="left")
                with VerticalScroll(id="center"):
                    yield Static(id="center-body")
                yield Static(id="coach")
            yield Static(id="bottom")
        yield Footer()

    def on_mount(self) -> None:
        self._poll()
        self.set_interval(0.25, self._poll)

    def on_resize(self, event: Resize) -> None:
        small = event.size.width < 80 or event.size.height < 24
        self.query_one("#too-small").styles.display = "block" if small else "none"
        self.query_one("#workspace").styles.display = "none" if small else "block"

    def _poll(self) -> None:
        if not self.db_path.is_file():
            return
        conn: sqlite3.Connection | None = None
        try:
            conn = connect(self.db_path)
            tid = (t[0].task_id if (t := list_tasks(conn)) else None) if self._follow_latest else self.task_id  # noqa: E501
            if tid is None:
                return
            evs = list(iter_events(conn, tid))
            if tid != self.task_id or len(evs) != len(self.events):
                self.task_id, self.events = tid, evs
                self.chain_ok = verify_chain(conn, tid).ok
                self._apply_state()
        except sqlite3.OperationalError:
            return
        finally:
            if conn is not None:
                conn.close()

    def _apply_state(self) -> None:
        if self.scrub_seq is None:
            self.state = reduce(self.events, self.chain_ok)
        else:
            self.state = reduce_until(self.events, self.scrub_seq, self.chain_ok)
        self._refresh_view()

    def _refresh_view(self) -> None:
        shown = [e for e in self.events if self.scrub_seq is None or e.seq <= self.scrub_seq]
        self.query_one("#left", Static).update(_left_text(self.state))
        self.query_one("#center-body", Static).update(_center_text(shown, self.state))
        self.query_one("#coach", Static).update(_coach_text(shown, self.state))
        self.query_one("#bottom", Static).update(escape(render_card(self.state)))

    def action_scrub_back(self) -> None:
        if not self.events:
            return
        last = self.events[-1].seq
        self.scrub_seq = max(0, (last if self.scrub_seq is None else self.scrub_seq) - 1)
        self._apply_state()

    def action_scrub_fwd(self) -> None:
        if self.scrub_seq is None or not self.events:
            return
        nxt = self.scrub_seq + 1
        self.scrub_seq = None if nxt >= self.events[-1].seq else nxt
        self._apply_state()

    def action_toggle_coach(self) -> None:
        coach = self.query_one("#coach")
        coach.styles.display = "none" if coach.styles.display == "block" else "block"

    def action_undo(self) -> None:
        if self.state.status == "RUNNING" or not self.task_id:
            return
        self.push_screen(UndoModal(self.task_id), self._do_undo)

    def _do_undo(self, confirmed: bool | None) -> None:
        if not confirmed or not self.task_id or not self.db_path.is_file():
            return
        conn = connect(self.db_path)
        try:
            snapshot.undo(conn, self.root, self.task_id)
        finally:
            conn.close()
        self._poll()


def run_tui(
    db_path: Path, root: Path, task_id: str | None = None, plain: bool = False
) -> None:
    """Launch the Textual TUI, or print plain output when --plain or NO_COLOR is set."""
    if plain or os.environ.get("NO_COLOR"):
        if not db_path.is_file():
            print("No events database found.")
            return
        conn = connect(db_path)
        try:
            tid = task_id or (t[0].task_id if (t := list_tasks(conn)) else None)
            if tid is None:
                print("No tasks recorded.")
                return
            evs = list(iter_events(conn, tid))
            st = reduce(evs, verify_chain(conn, tid).ok)
        finally:
            conn.close()
        if evs:
            print(plain_lines(evs))
        print(render_card(st))
        return
    FloorApp(db_path, root, task_id).run()
