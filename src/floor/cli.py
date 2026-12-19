"""Typer CLI entrypoint for floor."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from floor import __version__
from floor.config import doctor
from floor.db import connect, verify_chain

app = typer.Typer(add_completion=False, no_args_is_help=True)


def _version_cb(value: bool) -> None:
    if value:
        typer.echo(f"floor {__version__}")
        raise typer.Exit()


@app.callback()
def _main(
    _: Annotated[bool, typer.Option("--version", callback=_version_cb, is_eager=True)] = False,
) -> None:
    pass


@app.command("doctor")
def doctor_cmd(root: Annotated[Path, typer.Option("--root")] = Path(".")) -> None:
    """Check environment, config, and secret readiness."""
    checks = doctor(root)
    table = Table("Check", "Status", "Detail")
    for c in checks:
        table.add_row(c.name, c.status, escape(c.detail))
    Console().print(table)
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(1)


@app.command("verify-log")
def verify_log_cmd(
    task: str,
    db: Annotated[Path, typer.Option("--db")] = Path(".floor/events.db"),
) -> None:
    """Verify hash chain integrity for a task."""
    conn = connect(db)
    res = verify_chain(conn, task)
    conn.close()
    typer.echo(
        f"ok count={res.count} head={res.head}"
        if res.ok
        else f"bad seq={res.bad_seq} reason={res.reason}"
    )
    if not res.ok:
        raise typer.Exit(1)
