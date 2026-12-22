"""Typer CLI entrypoint for floor."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from floor import __version__, coach, policy, snapshot
from floor.agent import run_task
from floor.card import jsonl, plain_lines, reduce, render_card, render_md, summary
from floor.config import STARTER_TOML, ConfigError, doctor, load_config
from floor.db import connect, iter_events, list_tasks, verify_chain
from floor.providers import ChatClient, Ladder, ProviderError
from floor.tui import run_tui

app = typer.Typer(add_completion=False, no_args_is_help=True)
_DB = Path(".floor/events.db")


def _version_cb(value: bool) -> None:
    if value: typer.echo(f"floor {__version__}"); raise typer.Exit()  # noqa: E701,E702
@app.callback()
def _main(_: Annotated[bool, typer.Option("--version", callback=_version_cb, is_eager=True)] = False) -> None: pass  # noqa: E501,E701
def _resolve(conn: object, prefix: str) -> str:
    tasks = [t.task_id for t in list_tasks(conn)]  # type: ignore[arg-type]
    if prefix in tasks: return prefix  # noqa: E701
    m = [t for t in tasks if t.startswith(prefix)]
    if len(m) == 1: return m[0]  # noqa: E701
    typer.echo(f"Ambiguous task prefix {prefix!r}: {', '.join(m)}" if m else f"Unknown task: {prefix}", err=True)  # noqa: E501
    raise typer.Exit(2)
def _detect_check(root: Path) -> str | None:
    if any((root / f).is_file() for f in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini")):
        return "pytest -q"
    if (pkg := root / "package.json").is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict) and isinstance(data.get("scripts"), dict) and data["scripts"].get("test"):  # noqa: E501
            return "npm test"
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    return None


@app.command("init")
def init_cmd(
    root: Annotated[Path, typer.Option("--root")] = Path("."),
    probe: Annotated[bool, typer.Option("--probe")] = False,
) -> None:
    """Create a starter floor.toml with detected stack check command."""
    cfg_path = root / "floor.toml"
    if cfg_path.exists():
        typer.echo(f"{cfg_path} already exists", err=True)
        raise typer.Exit(2)
    check = _detect_check(root)
    content = STARTER_TOML + (f'\n[verify]\ncheck = "{check}"\n' if check else "")
    cfg_path.write_text(content, encoding="utf-8")
    typer.echo(f"wrote {cfg_path}" + (f" (check={check!r})" if check else ""))
    if probe:
        try:
            resp = httpx.get("http://localhost:11434/v1/models", timeout=2.0)
            resp.raise_for_status()
            models = [m.get("id") for m in resp.json().get("data", []) if isinstance(m, dict)]
            typer.echo(f"probe: {len(models)} model(s) at http://localhost:11434/v1")
        except (httpx.HTTPError, ValueError) as exc:
            typer.echo(f"probe: unreachable ({exc})", err=True)


@app.command("doctor")
def doctor_cmd(root: Annotated[Path, typer.Option("--root")] = Path(".")) -> None:
    """Check environment, config, and secret readiness."""
    table = Table("Check", "Status", "Detail")
    for c in (checks := doctor(root)): table.add_row(c.name, c.status, escape(c.detail))  # noqa: E701,E501
    Console().print(table)
    if any(c.status == "fail" for c in checks): raise typer.Exit(1)  # noqa: E701
@app.command("verify-log")
def verify_log_cmd(task: str, db: Annotated[Path, typer.Option("--db")] = _DB) -> None:
    """Verify hash chain integrity for a task."""
    conn = connect(db)
    try: res = verify_chain(conn, _resolve(conn, task))  # noqa: E701
    finally: conn.close()  # noqa: E701
    typer.echo(f"ok count={res.count} head={res.head}" if res.ok else f"bad seq={res.bad_seq} reason={res.reason}")  # noqa: E501
    if not res.ok: raise typer.Exit(1)  # noqa: E701
@app.command("run")
def run_cmd(
    text: str, check: Annotated[str | None, typer.Option("--check")] = None,
    allow_test_edits: Annotated[bool, typer.Option("--allow-test-edits")] = False,
    plain: Annotated[bool, typer.Option("--plain")] = False,
    as_jsonl: Annotated[bool, typer.Option("--jsonl")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
    lang: Annotated[str | None, typer.Option("--lang")] = None,
    root: Annotated[Path, typer.Option("--root")] = Path("."),
) -> None:
    """Run an agent task with snapshot, verification, and proof card."""
    try: cfg = load_config(root)  # noqa: E701
    except ConfigError as exc: typer.echo(str(exc), err=True); raise typer.Exit(2) from None  # noqa: E701,E702
    check = check or cfg.verify.check or cfg.project.check
    if not check: typer.echo("no check command: pass --check or set [verify] check in floor.toml", err=True); raise typer.Exit(2)  # noqa: E501,E701,E702
    db_path = root / _DB
    conn, stop, seen = connect(db_path), threading.Event(), {"seq": -1}
    before = {t.task_id for t in list_tasks(conn)}
    def _stream() -> None:
        rc = connect(db_path)
        try:
            while not stop.is_set():
                for t in list_tasks(rc):
                    if t.task_id not in before:
                        for ev in iter_events(rc, t.task_id):
                            if ev.seq > seen["seq"]: typer.echo(jsonl([ev])); seen["seq"] = ev.seq  # noqa: E701,E702,E501
                time.sleep(0.05)
        finally: rc.close()  # noqa: E701
    if th := (threading.Thread(target=_stream, daemon=True) if as_jsonl else None): th.start()  # noqa: E701,E501
    st = None
    try: v = run_task(conn, root, text, check, cfg, allow_test_edits=allow_test_edits, approve=policy.approve)  # noqa: E701,E501
    except KeyboardInterrupt: raise typer.Exit(3) from None  # noqa: E701
    except snapshot.SnapshotError as exc: typer.echo(str(exc), err=True); raise typer.Exit(1) from None  # noqa: E701,E702,E501
    except ProviderError as exc: typer.echo(f"provider error ({exc.kind}): {exc}", err=True); raise typer.Exit(1) from None  # noqa: E501,E701,E702
    finally:
        if th: stop.set(); th.join(timeout=1.0)  # noqa: E701,E702
        if new_ids := [t.task_id for t in list_tasks(conn) if t.task_id not in before]:
            tid = new_ids[0]
            evs, coach_res = list(iter_events(conn, tid)), None
            if explain and not as_jsonl:
                coach_res = coach.explain(coach.diff_from_events(evs), lang or cfg.language.explain, ChatClient(Ladder(cfg).current()), conn=conn, task_id=tid, approve=policy.approve)  # noqa: E501
                evs = list(iter_events(conn, tid))
            st = reduce(evs, verify_chain(conn, tid).ok)
            if as_jsonl:
                for ev in evs:
                    if ev.seq > seen["seq"]: typer.echo(jsonl([ev]))  # noqa: E701
            elif as_json:
                typer.echo(json.dumps(summary(st), separators=(",", ":")))
            else:
                typer.echo(render_card(st))
                if coach_res is not None: typer.echo(coach.format_coach(coach_res))  # noqa: E701
        conn.close()
    if not v.passed:
        raise typer.Exit(3 if (st and (st.reason == "ESCALATION_DECLINED" or st.status == "ABORTED")) else 1)  # noqa: E501
@app.command("undo")
def undo_cmd(task: str, root: Annotated[Path, typer.Option("--root")] = Path("."), db: Annotated[Path, typer.Option("--db")] = _DB) -> None:  # noqa: E501
    """Restore workspace snapshot for a task."""
    conn = connect(db)
    try: ev = snapshot.undo(conn, root, tid := _resolve(conn, task)); typer.echo(f"{tid}: already undone" if ev is None else f"Restored {tid}")  # noqa: E501,E701,E702
    except snapshot.SnapshotError as exc: typer.echo(str(exc), err=True); raise typer.Exit(1) from None  # noqa: E701,E702,E501
    finally: conn.close()  # noqa: E701
@app.command("history")
def history_cmd(db: Annotated[Path, typer.Option("--db")] = _DB) -> None:
    """List recorded tasks."""
    conn = connect(db)
    try:
        for t in list_tasks(conn): st = reduce(iter_events(conn, t.task_id)); typer.echo(f"{t.task_id}  {st.status:<8}  {st.check_cmd or ''}  {st.goal}")  # noqa: E501,E701,E702
    finally: conn.close()  # noqa: E701
@app.command("replay")
def replay_cmd(task: str, plain: Annotated[bool, typer.Option("--plain")] = False, db: Annotated[Path, typer.Option("--db")] = _DB) -> None:  # noqa: E501
    """Replay recorded events for a task."""
    conn = connect(db)
    try: out = plain_lines(iter_events(conn, _resolve(conn, task)))  # noqa: E701
    finally: conn.close()  # noqa: E701
    typer.echo(out) if plain else Console().print(escape(out), highlight=False)  # noqa: E701
@app.command("card")
def card_cmd(
    task: str, md: Annotated[bool, typer.Option("--md", "--receipt")] = False,
    plain: Annotated[bool, typer.Option("--plain")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
    lang: Annotated[str | None, typer.Option("--lang")] = None,
    root: Annotated[Path, typer.Option("--root")] = Path("."),
    db: Annotated[Path, typer.Option("--db")] = _DB,
) -> None:
    """Print the proof card or markdown receipt for a task."""
    cfg = None
    if explain:
        cfg_root = db.parent.parent if (root == Path(".") and not (root / "floor.toml").is_file() and (db.parent.parent / "floor.toml").is_file()) else root  # noqa: E501
        try: cfg = load_config(cfg_root)  # noqa: E701
        except ConfigError as exc: typer.echo(str(exc), err=True); raise typer.Exit(2) from None  # noqa: E701,E702
    conn, coach_res = connect(db), None
    try:
        tid = _resolve(conn, task)
        evs = list(iter_events(conn, tid))
        if explain and cfg is not None:
            coach_res = coach.explain(coach.diff_from_events(evs), lang or cfg.language.explain, ChatClient(Ladder(cfg).current()), conn=conn, task_id=tid, approve=policy.approve)  # noqa: E501
            evs = list(iter_events(conn, tid))
        st = reduce(evs, verify_chain(conn, tid).ok)
    finally: conn.close()  # noqa: E701
    out = render_md(st) if md else render_card(st)
    if coach_res is not None: out = f"{out}\n{coach.format_coach(coach_res)}"  # noqa: E701
    typer.echo(out) if (plain or md) else Console().print(escape(out), highlight=False)  # noqa: E701
@app.command("ui")
def ui_cmd(task: str | None = typer.Argument(None), plain: Annotated[bool, typer.Option("--plain")] = False, root: Annotated[Path, typer.Option("--root")] = Path("."), db: Annotated[Path | None, typer.Option("--db")] = None) -> None:  # noqa: E501
    """Open the read-only live TUI (or --plain fallback)."""
    db_path = db or (root / _DB)
    conn = connect(db_path) if task is not None else None
    try: tid = _resolve(conn, task) if (conn and task is not None) else None  # noqa: E701
    finally: conn.close() if conn else None  # noqa: E701
    run_tui(db_path, root, tid, plain=plain)
