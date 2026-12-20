"""Opt-in diff explanation, 3-question check, and Bhasha translation."""
from __future__ import annotations

import difflib
import json
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from floor import db, policy
from floor.providers import ChatClient, Completion, Ladder

_BACKTICK_RE = re.compile(r"`([^`]+)`")
_PATH_RE = re.compile(r"(?:[\w.-]+/)+[\w.-]+|\b[\w-]+\.[A-Za-z]{1,5}\b")
_NUM_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_ID_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{1,}\b")
_STOP = frozenset({"if", "in", "is", "it", "to", "of", "on", "or", "an", "as", "at", "by", "do", "for", "no", "not", "so", "up", "we", "def", "return"})  # noqa: E501
_BADGE_OK = "structure-checked · fluency unverified"
_BADGE_FAIL = "structure check failed: showing English"
_SYS_EN = "Explain this diff clearly in English. Keep identifiers, paths, and numbers in backticks."  # noqa: E501
_SYS_Q = 'Return JSON {"questions":[{"q":"...","a":"..."}]} with 3 questions referencing diff identifiers/paths.'  # noqa: E501


@dataclass(frozen=True)
class CoachResult:
    """Result of explaining a diff."""

    text: str; lang: str; badge: str; questions: tuple[tuple[str, str], ...] = ()  # noqa: E702
    q_note: str = ""; declined: bool = False  # noqa: E702


def normalize_digits(text: str) -> str:
    """Normalize non-ASCII decimal digits (Devanagari, Bengali) to ASCII."""
    return "".join(str(unicodedata.digit(c)) if not c.isascii() and unicodedata.category(c) == "Nd" else c for c in text)  # noqa: E501


def extract_tokens(english: str) -> set[str]:
    """Extract backticked tokens, path-like tokens, and numbers from English text."""
    norm = normalize_digits(english)
    return {t for t in (*_BACKTICK_RE.findall(norm), *_PATH_RE.findall(norm), *_NUM_RE.findall(norm)) if t}  # noqa: E501


def check_structure(english: str, translation: str) -> bool:
    """Verify every required token from English appears in the translation."""
    norm_tr = normalize_digits(translation)
    return all(tok in norm_tr for tok in extract_tokens(english))


def extract_diff_refs(diff: str) -> set[str]:
    """Extract file paths and identifiers from a unified diff."""
    refs: set[str] = set()
    for ln in diff.splitlines():
        if ln.startswith(("--- a/", "+++ b/")):
            p = ln[6:].strip()
            if p and p != "/dev/null": refs.update((p, Path(p).name))  # noqa: E701
        elif ln.startswith(("+", "-", " ", "@@")):
            refs.update(w for w in _ID_RE.findall(ln) if w not in _STOP)
    return refs


def parse_questions(raw: str, diff: str) -> tuple[tuple[tuple[str, str], ...], str]:
    """Parse 3-question JSON and drop any question not referencing a diff identifier/path."""
    s = raw.strip()
    if s.startswith("```"):
        s = "\n".join(s.splitlines()[1:-1]).strip() if len(s.splitlines()) >= 3 else s
    try:
        obj = json.loads(s)
        items = obj["questions"] if isinstance(obj, dict) else obj
        if not isinstance(items, list): return (), "Showing 0/3 valid questions (unverified)."  # noqa: E701
    except (ValueError, KeyError, TypeError):
        return (), "Showing 0/3 valid questions (unverified)."
    refs = extract_diff_refs(diff)
    valid: list[tuple[str, str]] = []
    for it in items:
        if isinstance(it, dict):
            q, a = str(it.get("q") or it.get("question") or "").strip(), str(it.get("a") or it.get("answer") or "").strip()  # noqa: E501
            if q and any(r in q for r in refs): valid.append((q, a))  # noqa: E701
        if len(valid) == 3: break  # noqa: E701
    note = f"Showing {len(valid)}/3 valid questions (unverified)." if len(valid) < 3 else "3/3 questions (unverified)."  # noqa: E501
    return tuple(valid), note


def diff_from_events(events: Iterable[db.Event]) -> str:
    """Reconstruct a unified diff from recorded edit/write tool_call events."""
    chunks: list[str] = []
    for ev in events:
        d = ev.data if isinstance(ev.data, dict) else {}
        if ev.kind == "tool_call" and d.get("name") in ("edit", "write"):
            a = d.get("args") or {}
            p = str(a.get("path", ""))
            old = str(a.get("old", "")) if d.get("name") == "edit" else ""
            new = str(a.get("new", a.get("content", "")))
            chunks.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{p}", f"b/{p}"))  # noqa: E501
    return "".join(chunks)


def _call_model(client: ChatClient, msgs: list[dict[str, Any]], conn: Any, task_id: str | None) -> Completion:  # noqa: E501
    comp = client.complete(msgs)
    if conn is not None and task_id is not None:
        db.append(conn, task_id, "model_call", {
            "model": comp.model, "tokens_in": comp.tokens_in, "tokens_out": comp.tokens_out,
            "latency_ms": comp.latency_ms, "privacy": Ladder.privacy_tag(client.provider),
            "cost": Ladder.cost(client.provider, comp), "role": "coach",
        })
    return comp


def explain(
    diff: str, lang: str = "en", client: ChatClient | None = None, *,
    conn: Any = None, task_id: str | None = None, approve: Callable[[str], bool] = policy.approve,
) -> CoachResult:
    """Explain a diff using the provided ChatClient (first ladder rung)."""
    if client is None: raise ValueError("client is required")  # noqa: E701
    if not client.provider.local:
        ok = approve(f"Send diff to {client.provider.name} ({client.provider.model})? [{Ladder.privacy_tag(client.provider)}]")  # noqa: E501
        if conn is not None and task_id is not None:
            db.append(conn, task_id, "approval", {"kind": "explain", "approved": ok})
        if not ok: return CoachResult("Explanation declined.", lang, "declined", declined=True)  # noqa: E701
    eng = _call_model(client, [{"role": "system", "content": _SYS_EN}, {"role": "user", "content": diff or "(empty diff)"}], conn, task_id).text.strip()  # noqa: E501
    q_raw = _call_model(client, [{"role": "system", "content": _SYS_Q}, {"role": "user", "content": diff or "(empty diff)"}], conn, task_id).text  # noqa: E501
    qs, q_note = parse_questions(q_raw, diff)
    return CoachResult(eng, "en", "english · unverified", qs, q_note)


def format_coach(res: CoachResult) -> str:
    """Format a CoachResult for terminal display."""
    lines = [f"Coach [{res.badge}]:", res.text]
    if res.q_note or res.questions:
        lines.append(f"Three-question check (unverified): {res.q_note}".strip())
        for i, (q, a) in enumerate(res.questions, 1):
            lines.append(f"  {i}. Q: {q}\n     A: {a}")
    return "\n".join(lines)
