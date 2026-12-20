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

_BT_RE, _PATH_RE = re.compile(r"`([^`]+)`"), re.compile(r"(?:[\w.-]+/)+[\w.-]+|\b[\w-]+\.[A-Za-z]{1,5}\b")  # noqa: E501
_NUM_RE, _ID_RE = re.compile(r"\b\d+(?:\.\d+)?\b"), re.compile(r"\b[A-Za-z_][A-Za-z0-9_]{1,}\b")
_STOP = frozenset({"if", "in", "is", "it", "to", "of", "on", "or", "an", "as", "at", "by", "do", "for", "no", "not", "so", "up", "we", "def", "return"})  # noqa: E501
_BADGE_OK, _BADGE_FAIL = "structure-checked · fluency unverified", "structure check failed: showing English"  # noqa: E501
_SYS_EN = "Explain this diff clearly in English. Keep identifiers, paths, and numbers in backticks."  # noqa: E501
_SYS_Q = 'Return JSON {"questions":[{"q":"...","a":"..."}]} with 3 questions referencing diff identifiers/paths.'  # noqa: E501
_SYS_TR, _LANG_NAMES = "Translate to {lang}. Keep every backticked token, file path, and number intact.", {"hi": "Hindi", "bn": "Bengali"}  # noqa: E501

@dataclass(frozen=True)
class CoachResult:
    text: str; lang: str; badge: str; questions: tuple[tuple[str, str], ...] = ()  # noqa: E702
    q_note: str = ""; declined: bool = False  # noqa: E702
def normalize_digits(text: str) -> str:
    return "".join(str(unicodedata.digit(c)) if not c.isascii() and unicodedata.category(c) == "Nd" else c for c in text)  # noqa: E501
def extract_tokens(english: str) -> set[str]:
    n = normalize_digits(english)
    return {t for t in (*_BT_RE.findall(n), *_PATH_RE.findall(n), *_NUM_RE.findall(n)) if t}
def check_structure(english: str, translation: str) -> bool:
    if not translation.strip():
        return False
    tr = normalize_digits(translation)
    return all(tok in tr for tok in extract_tokens(english))
def extract_diff_refs(diff: str) -> set[str]:
    refs: set[str] = set()
    for ln in diff.splitlines():
        if ln.startswith(("--- a/", "+++ b/")):
            if (p := ln[6:].strip()) and p != "/dev/null": refs.update((p, Path(p).name))  # noqa: E701
        elif ln.startswith(("+", "-", " ", "@@")): refs.update(w for w in _ID_RE.findall(ln) if w not in _STOP)  # noqa: E501,E701
    return refs
def parse_questions(raw: str, diff: str) -> tuple[tuple[tuple[str, str], ...], str]:
    s = raw.strip()
    if s.startswith("```"): s = "\n".join(s.splitlines()[1:-1]).strip() if len(s.splitlines()) >= 3 else s  # noqa: E501,E701
    try:
        obj = json.loads(s)
        items = obj["questions"] if isinstance(obj, dict) else obj
        if not isinstance(items, list): return (), "Showing 0/3 valid questions (unverified)."  # noqa: E701
    except (ValueError, KeyError, TypeError): return (), "Showing 0/3 valid questions (unverified)."  # noqa: E701,E702
    refs, valid = extract_diff_refs(diff), []
    for it in items:
        if isinstance(it, dict):
            q, a = str(it.get("q") or it.get("question") or "").strip(), str(it.get("a") or it.get("answer") or "").strip()  # noqa: E501
            if q and any(r in q for r in refs): valid.append((q, a))  # noqa: E701
        if len(valid) == 3: break  # noqa: E701
    return tuple(valid), (f"Showing {len(valid)}/3 valid questions (unverified)." if len(valid) < 3 else "3/3 questions (unverified).")  # noqa: E501
def diff_from_events(events: Iterable[db.Event]) -> str:
    chunks: list[str] = []
    for ev in events:
        d = ev.data if isinstance(ev.data, dict) else {}
        if ev.kind == "tool_call" and d.get("name") in ("edit", "write"):
            a = d.get("args") or {}
            p, old = str(a.get("path", "")), str(a.get("old", "")) if d.get("name") == "edit" else ""  # noqa: E501
            new = str(a.get("new", a.get("content", "")))
            chunks.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{p}", f"b/{p}"))  # noqa: E501
    return "".join(chunks)
def _call(client: ChatClient, sys_p: str, usr_p: str, conn: Any, tid: str | None) -> Completion:
    comp = client.complete([{"role": "system", "content": sys_p}, {"role": "user", "content": usr_p}])  # noqa: E501
    if conn is not None and tid is not None:
        db.append(conn, tid, "model_call", {"model": comp.model, "tokens_in": comp.tokens_in, "tokens_out": comp.tokens_out, "latency_ms": comp.latency_ms, "privacy": Ladder.privacy_tag(client.provider), "cost": Ladder.cost(client.provider, comp), "role": "coach"})  # noqa: E501
    return comp

def explain(diff: str, lang: str = "en", client: ChatClient | None = None, *, conn: Any = None, task_id: str | None = None, approve: Callable[[str], bool] = policy.approve) -> CoachResult:  # noqa: E501
    """Explain a diff using the provided ChatClient (first ladder rung)."""
    if client is None: raise ValueError("client is required")  # noqa: E701
    if not client.provider.local:
        ok = approve(f"Send diff to {client.provider.name} ({client.provider.model})? [{Ladder.privacy_tag(client.provider)}]")  # noqa: E501
        if conn is not None and task_id is not None: db.append(conn, task_id, "approval", {"kind": "explain", "approved": ok})  # noqa: E501,E701
        if not ok: return CoachResult("Explanation declined.", lang, "declined", declined=True)  # noqa: E701
    eng = _call(client, _SYS_EN, diff or "(empty diff)", conn, task_id).text.strip()
    text, out_lang, badge = eng, "en", "english · unverified" if eng else "empty explanation"
    if lang != "en" and eng:
        sys_tr = _SYS_TR.format(lang=_LANG_NAMES.get(lang, lang))
        tr = _call(client, sys_tr, eng, conn, task_id).text.strip()
        if not tr or tr == eng or not check_structure(eng, tr):
            tr = _call(client, sys_tr + " Keep all backticked tokens, paths, numbers.", eng, conn, task_id).text.strip()  # noqa: E501
        if tr and tr != eng and check_structure(eng, tr):
            text, out_lang, badge = tr, lang, _BADGE_OK
        elif tr == eng:
            badge = "not translated: showing English"
        else:
            badge = _BADGE_FAIL
    qs, q_note = parse_questions(_call(client, _SYS_Q, diff or "(empty diff)", conn, task_id).text, diff)  # noqa: E501
    res = CoachResult(text, out_lang, badge, qs, q_note)
    if conn is not None and task_id is not None: db.append(conn, task_id, "coach", {"lang": out_lang, "badge": badge, "text": text, "questions": [list(x) for x in qs], "q_note": q_note})  # noqa: E501,E701
    return res

def format_coach(res: CoachResult) -> str:
    lines = [f"Coach [{res.badge}]:", res.text]
    if res.q_note or res.questions:
        lines.append(f"Three-question check (unverified): {res.q_note}".strip())
        lines.extend(f"  {i}. Q: {q}\n     A: {a}" for i, (q, a) in enumerate(res.questions, 1))
    return "\n".join(lines)
