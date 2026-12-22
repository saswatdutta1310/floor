# floor

A local-first coding agent that runs tasks against a repo, verifies changes with a configured check command, records every tool and model call in a hash-chained SQLite log, and prints a Run Card and PR receipt.

## 60-second quickstart

```bash
pip install .
floor doctor
```

Create a starter `floor.toml` in your repo root:

```toml
[project]
check = "pytest -q"

[policy]
allow_write = ["src/", "tests/"]

[[providers]]
name = "local"
kind = "openai-compat"
base_url = "http://127.0.0.1:11434/v1"
model = "qwen2.5-coder:7b"
local = true
```

Run a task:

```bash
floor run "fix the off-by-one bug in paginate"
floor run --explain --lang hi "fix the off-by-one bug in paginate"
floor card <run_id>
```

For scripts and CI gates, `floor run --json "..."` prints one machine-readable summary object (status, check command and exit code, files touched, tests status, privacy, cost, chain integrity); exit codes are unchanged.

## Sample card and PR receipt

```text
╭─ Run Card ──────────────────────────╮
│ run_id   1a2b3c4d                   │
│ status   passed                     │
│ check    pytest -q (exit 0)         │
│ diff     1 file, +2 -1              │
│ cost     $0.0000 (local)            │
│ privacy  local-only                 │
╰─────────────────────────────────────╯
```

PR receipt (`floor card <run_id> --receipt`):

```markdown
### floor receipt (`1a2b3c4d`)
- Task: fix the off-by-one bug in paginate
- Check: `pytest -q` passed (exit 0)
- Diff: 1 file changed (+2, -1)
- Privacy: local-only
- Cost: $0.0000
```

## Safety model

- **Path policy**: writes are restricted to paths matching `allow_write`; `.git`, `.floor`, virtualenvs, and secret files are excluded.
- **Approval**: non-local providers and sensitive actions require explicit interactive `approve()` before data leaves the machine, and the privacy tag is recorded on the card.
- **Hash-chained log**: every `model_call`, tool call, and check result is appended to `.floor/events.db` with a SHA-256 chain.
- **Snapshots & undo**: pre-run file state is snapshotted so `floor undo <run_id>` can restore modified files.

## Limits

- Log is tamper-evident, not tamper-proof (a user with write access to `.floor/events.db` can rewrite the whole chain).
- Not a sandbox: the configured check command runs repo code directly on your machine.
- Undo excludes `.git`, `.floor`, virtualenvs, and secrets.
- Windows approval fails closed (non-TTY or unsupported approval prompts deny by default).
- Bhasha translation is structure-checked only (backticked tokens, paths, and numbers are verified; language fluency is unverified).
- Rust inline unit tests live in source files and are not in the test surface.
