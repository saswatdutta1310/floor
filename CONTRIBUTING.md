# Contributing

Thanks for considering a contribution to floor.

## Setup

floor uses [uv](https://docs.astral.sh/uv/) and Python 3.12+.

    uv sync --locked --extra dev

## Checks

Run both before opening a pull request; CI enforces them on every push:

    uv run ruff check .
    uv run pytest -q

## Commits

Use Conventional Commits (`feat:`, `fix:`, `docs:`, `ci:`, `chore:`,
`test:`) with an imperative subject line. Keep commits focused: one
logical change per commit, tests included with the change they cover.

## Security-sensitive changes

If you touch `policy.py`, `tools.py`, or `verify.py`, add tests that
prove the guarantee still holds (path jail, secret denial and redaction,
tamper guard, fail-closed approvals). Do not weaken the fail-closed
defaults; if a change must relax a guarantee, say so explicitly in the
commit message and pull request.

## Reporting bugs

Open an issue with the command you ran, the actual output and exit code,
your `floor.toml` (with keys redacted), and the proof card or
`floor run --json` summary.
