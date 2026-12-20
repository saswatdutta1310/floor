"""Opt-in diff explanation, structure validation, and Bhasha translation."""
from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from floor import db, policy
from floor.providers import ChatClient, Completion, Ladder

_BACKTICK_RE = re.compile(r"`([^`]+)`")
_PATH_RE = re.compile(r"(?:[\w.-]+/)+[\w.-]+|\b[\w-]+\.[A-Za-z]{1,5}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_BADGE_OK = "structure-checked · fluency unverified"
_BADGE_FAIL = "structure check failed: showing English"
_SYS_EN = "Explain this diff clearly in English. Keep identifiers, paths, and numbers in backticks."  # noqa: E501


@dataclass(frozen=True)
class CoachResult:
    """Result of explaining a diff."""

    text: str
    lang: str
    badge: str
    questions: tuple[tuple[str, str], ...] = ()
    q_note: str = ""
    declined: bool = False


def normalize_digits(text: str) -> str:
    """Normalize non-ASCII decimal digits (e.g. Devanagari, Bengali) to ASCII."""
    return "".join(
        str(unicodedata.digit(ch))
        if not ch.isascii() and unicodedata.category(ch) == "Nd"
        else ch
        for ch in text
    )


def extract_tokens(english: str) -> set[str]:
    """Extract backticked tokens, path-like tokens, and numbers from English text."""
    norm = normalize_digits(english)
    tokens: set[str] = set(_BACKTICK_RE.findall(norm))
    tokens.update(_PATH_RE.findall(norm))
    tokens.update(_NUM_RE.findall(norm))
    return {t for t in tokens if t}


def check_structure(english: str, translation: str) -> bool:
    """Verify every required token from English appears in the translation."""
    norm_tr = normalize_digits(translation)
    return all(tok in norm_tr for tok in extract_tokens(english))


def diff_from_events(events: Iterable[db.Event]) -> str:
    """Reconstruct a unified diff string from recorded edit/write tool_call events."""
    chunks: list[str] = []
    for ev in events:
        d = ev.data if isinstance(ev.data, dict) else {}
        if ev.kind == "tool_call" and d.get("name") in ("edit", "write"):
            a = d.get("args") or {}
            p = str(a.get("path", ""))
            old = str(a.get("old", "")) if d.get("name") == "edit" else ""
            new = str(a.get("new", a.get("content", "")))
            chunks.extend(
                difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{p}", f"b/{p}")
            )
    return "".join(chunks)


def _call_model(
    client: ChatClient, messages: list[dict[str, Any]], conn: Any, task_id: str | None
) -> Completion:
    comp = client.complete(messages)
    if conn is not None and task_id is not None:
        db.append(conn, task_id, "model_call", {
            "model": comp.model, "tokens_in": comp.tokens_in, "tokens_out": comp.tokens_out,
            "latency_ms": comp.latency_ms, "privacy": Ladder.privacy_tag(client.provider),
            "cost": Ladder.cost(client.provider, comp), "role": "coach",
        })
    return comp


def explain(
    diff: str,
    lang: str = "en",
    client: ChatClient | None = None,
    *,
    conn: Any = None,
    task_id: str | None = None,
    approve: Callable[[str], bool] = policy.approve,
) -> CoachResult:
    """Explain a diff using the provided ChatClient (first ladder rung)."""
    if client is None:
        raise ValueError("client is required")
    if not client.provider.local:
        ok = approve(
            f"Send diff to {client.provider.name} ({client.provider.model})? "
            f"[{Ladder.privacy_tag(client.provider)}]"
        )
        if conn is not None and task_id is not None:
            db.append(conn, task_id, "approval", {"kind": "explain", "approved": ok})
        if not ok:
            return CoachResult("Explanation declined.", lang, "declined", declined=True)
    eng = _call_model(
        client,
        [
            {"role": "system", "content": _SYS_EN},
            {"role": "user", "content": diff or "(empty diff)"},
        ],
        conn,
        task_id,
    ).text.strip()
    return CoachResult(eng, "en", "english · unverified")


def format_coach(res: CoachResult) -> str:
    """Format a CoachResult for terminal display."""
    lines = [f"Coach [{res.badge}]:", res.text]
    if res.questions:
        lines.append("Three-question check (unverified):")
        if res.q_note:
            lines.append(res.q_note)
        for i, (q, a) in enumerate(res.questions, 1):
            lines.append(f"  {i}. Q: {q}\n     A: {a}")
    return "\n".join(lines)
