# Security Policy

## Model

floor is a local-first coding agent with a policy layer, not a sandbox.
Writes are jailed to the repo, secret files are denied, secrets in edits
and command output are redacted, commands are classified against an
allow list, and sensitive actions require interactive approval that
fails closed. The check command and the run tool still execute repo code
directly on your machine — treat any repo floor runs against as trusted
code unless you wrap the run in an OS sandbox (bubblewrap, firejail, or
a container).

## Tamper model

The event ledger is tamper-evident, not tamper-proof: `floor verify-log`
detects edits to the hash chain, but a user with write access to
`.floor/events.db` can rewrite it entirely.

## Reporting

Report vulnerabilities privately via GitHub's "Report a vulnerability"
security advisory on this repository. Include a minimal reproduction.
Please do not open a public issue for security problems.
