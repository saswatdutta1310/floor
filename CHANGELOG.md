# Changelog

All notable changes to floor are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed

- The README quickstart `floor.toml` now validates: `kind` on providers,
  `[policy] allow_write`, and `[project] check` are accepted, a missing
  `ladder` defaults to all providers in file order, and `floor run`
  falls back to the configured check command when `--check` is omitted.
- `floor card <run_id> --receipt` works as documented (alias of `--md`).
- The README points at the real ledger path, `.floor/events.db`.
- Provider failures (timeout, connect, auth) print a clean typed error
  and still render the proof card instead of a raw traceback.

### Added

- CI workflow running ruff and pytest on Python 3.12 and 3.13, and a
  committed `uv.lock` for reproducible installs.
- `floor run --json` emits one machine-readable summary object (status,
  verdict, check command and exit code, touched files, tests status,
  privacy, cost, chain integrity) for scripting and CI gates.
- JavaScript test-surface detection (`*.test.*`/`*.spec.*` files,
  `__tests__/`, jest/vitest/karma configs, test-relevant package.json
  sections) so the tamper guard holds beyond Python.
- Configurable `[policy] max_turns` and `run_timeout_s`; long tool
  results are clipped before entering the model context.

## [0.1.0]

- Initial release: local-first agent loop with five confined tools,
  snapshot and undo, tamper guard over the test surface, a two-rung
  privacy ladder with fail-closed approvals, a hash-chained SQLite
  ledger, the proof card and PR receipt, a TUI, and the Bhasha coach.
