"""Tests for coach diff explanation, structure validation, 3-question check, and Bhasha."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fake_server import FakeServer

from floor.card import reduce
from floor.coach import (
    check_structure,
    explain,
    extract_tokens,
    format_coach,
    normalize_digits,
    parse_questions,
)
from floor.config import Provider
from floor.db import append, connect, iter_events
from floor.providers import ChatClient

SAMPLE_DIFF = (
    "--- a/src/offbyone.py\n"
    "+++ b/src/offbyone.py\n"
    "@@ -1,3 +1,3 @@\n"
    " def last_item(items):\n"
    "-    return items[len(items)]\n"
    "+    return items[len(items) - 1]\n"
)


def test_normalize_digits_and_structure_check() -> None:
    assert normalize_digits("लाइन १ और ২ में 3 बदलाव") == "लाइन 1 और 2 में 3 बदलाव"
    eng = "Updated `last_item` in src/offbyone.py at line 3 by subtracting 1."
    assert {"last_item", "src/offbyone.py", "3", "1"} <= extract_tokens(eng)
    assert check_structure(eng, "src/offbyone.py में `last_item` को लाइन ३ पर १ घटाकर सुधारा।")
    assert not check_structure(eng, "src/offbyone.py में `last_item` को सुधारा।")


def test_explain_local_records_model_call(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "t1", "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"})
    called = False

    def _approve(_q: str) -> bool:
        nonlocal called
        called = True
        return True

    with FakeServer([
        {"model": "m-local", "usage": {"prompt_tokens": 5, "completion_tokens": 4},
         "choices": [{"message": {"content": "Fixed `last_item` in src/offbyone.py line 3."}}]},
        {"model": "m-local", "usage": {"prompt_tokens": 5, "completion_tokens": 10},
         "choices": [{"message": {"content": json.dumps({"questions": [
             {"q": "What does `last_item` return?", "a": "The last element."},
             {"q": "Which file changed: src/offbyone.py?", "a": "Yes."},
             {"q": "What does `items` index now?", "a": "len(items) - 1"},
         ]})}}]},
    ]) as srv:
        prov = Provider(name="local", base_url=srv.url, model="m-local", local=True)
        res = explain(
            SAMPLE_DIFF, "en", ChatClient(prov), conn=conn, task_id="t1", approve=_approve
        )
    assert not called
    assert "last_item" in res.text
    st = reduce(iter_events(conn, "t1"))
    assert st.privacy_tags == ("local",)
    assert st.phase == "PROOF"
    conn.close()


def test_explain_remote_requires_approval_and_records_privacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REM_KEY", "secret")
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "t2", "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"})

    with FakeServer([
        {"model": "m-rem", "usage": {"prompt_tokens": 100, "completion_tokens": 50},
         "choices": [{"message": {"content": "Fixed `last_item` in src/offbyone.py."}}]},
        {"model": "m-rem", "usage": {"prompt_tokens": 50, "completion_tokens": 20},
         "choices": [{"message": {"content": '{"questions":[]}'}}]},
    ]) as srv:
        prov = Provider(
            name="cloud", base_url=srv.url, model="m-rem", local=False,
            api_key_env="REM_KEY", cost_in_per_mtok=1.0, cost_out_per_mtok=2.0,
        )
        declined = explain(
            SAMPLE_DIFF, "en", ChatClient(prov), conn=conn, task_id="t2", approve=lambda _q: False
        )
        assert declined.declined
        assert len(srv.requests) == 0

        approved = explain(
            SAMPLE_DIFF, "en", ChatClient(prov), conn=conn, task_id="t2", approve=lambda _q: True
        )
        assert not approved.declined
        assert len(srv.requests) == 2

    st = reduce(iter_events(conn, "t2"))
    assert st.privacy_tags == ("code-sent-to-cloud",)
    assert st.cost != "unverified" and st.cost > 0
    conn.close()


def test_three_question_check_filters_ungrounded() -> None:
    raw = json.dumps({"questions": [
        {"q": "Why did `last_item` subtract 1?", "a": "To avoid IndexError."},
        {"q": "What is the capital of France?", "a": "Paris."},
        {"q": "Did `offbyone.py` change?", "a": "Yes."},
    ]})
    qs, note = parse_questions(raw, SAMPLE_DIFF)
    assert len(qs) == 2
    assert "2/3" in note and "unverified" in note.lower()
    qs_bad, note_bad = parse_questions("not json", SAMPLE_DIFF)
    assert qs_bad == () and "0/3" in note_bad
    qs_wrong_type, note_wrong = parse_questions('{"questions": "nope"}', SAMPLE_DIFF)
    assert qs_wrong_type == () and "0/3" in note_wrong
    qs_one, note_one = parse_questions(
        json.dumps({"questions": [{"q": "Why change `last_item`?", "a": "Off-by-one."}]}),
        SAMPLE_DIFF,
    )
    assert len(qs_one) == 1 and "1/3" in note_one
    formatted = format_coach(
        explain_res := __import__("floor.coach", fromlist=["CoachResult"]).CoachResult(
            "summary", "en", "english · unverified", qs, note
        )
    )
    assert explain_res.questions == qs
    assert "unverified" in formatted.lower()


def test_bhasha_translation_retry_and_fallback(tmp_path: Path) -> None:
    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    append(conn, "tb", "task_end", {"status": "PASS", "reason": "PASS", "tests_status": "clean"})
    eng = "Changed `last_item` in src/offbyone.py at line 3."
    hi_bad = "फ़ाइल बदली गई।"
    hi_ok = "src/offbyone.py में `last_item` को लाइन ३ पर बदला।"
    bn_ok = "src/offbyone.py এ `last_item` লাইন ৩ এ বদলানো হয়েছে।"
    q_json = json.dumps({"questions": [{"q": "Why change `last_item`?", "a": "Fix index."}]})

    with FakeServer([
        {"model": "m", "choices": [{"message": {"content": eng}}]},
        {"model": "m", "choices": [{"message": {"content": hi_bad}}]},
        {"model": "m", "choices": [{"message": {"content": hi_ok}}]},
        {"model": "m", "choices": [{"message": {"content": q_json}}]},
        {"model": "m", "choices": [{"message": {"content": eng}}]},
        {"model": "m", "choices": [{"message": {"content": hi_bad}}]},
        {"model": "m", "choices": [{"message": {"content": hi_bad}}]},
        {"model": "m", "choices": [{"message": {"content": q_json}}]},
        {"model": "m", "choices": [{"message": {"content": eng}}]},
        {"model": "m", "choices": [{"message": {"content": bn_ok}}]},
        {"model": "m", "choices": [{"message": {"content": q_json}}]},
    ]) as srv:
        prov = Provider(name="local", base_url=srv.url, model="m", local=True)
        # 1st attempt fails structure check -> retry succeeds with Devanagari digit
        res_hi = explain(SAMPLE_DIFF, "hi", ChatClient(prov), conn=conn, task_id="tb")
        assert res_hi.lang == "hi" and res_hi.text == hi_ok
        assert res_hi.badge == "structure-checked · fluency unverified"
        assert "verified" not in res_hi.badge.replace("unverified", "")

        # Both attempts fail -> fallback to English
        res_fail = explain(SAMPLE_DIFF, "hi", ChatClient(prov), conn=conn, task_id="tb")
        assert res_fail.lang == "en" and res_fail.text == eng
        assert res_fail.badge == "structure check failed: showing English"

        # Bengali succeeds on first try
        res_bn = explain(SAMPLE_DIFF, "bn", ChatClient(prov), conn=conn, task_id="tb")
        assert res_bn.lang == "bn"
        assert res_bn.badge == "structure-checked · fluency unverified"
    conn.close()


def test_bhasha_digits_identifiers_and_untranslated(tmp_path: Path) -> None:
    eng = "Updated `last_item` in src/offbyone.py at line 3 by subtracting 1."
    # Drops a number (missing 1) -> FAIL
    assert not check_structure(eng, "src/offbyone.py में `last_item` को लाइन ३ पर बदला।")
    # Converts digits to Devanagari / Bengali -> PASS after normalization
    assert check_structure(eng, "src/offbyone.py में `last_item` को लाइन ३ पर १ घटाकर सुधारा।")
    assert check_structure(eng, "src/offbyone.py এ `last_item` লাইন ৩ এ ১ কমিয়ে ঠিক করা হয়েছে।")
    # Identifiers transliterated -> FAIL
    assert not check_structure(eng, "src/offbyone.py में `लास्ट_आइटम` को लाइन ३ पर १ घटाकर सुधारा।")
    # Path split across lines -> FAIL
    assert not check_structure(eng, "src/\noffbyone.py में `last_item` को लाइन ३ पर १ घटाकर सुधारा।")
    # Empty translation -> FAIL even when English has no tokens
    assert not check_structure("Simple summary.", "")
    assert not check_structure(eng, "   ")

    db_path = tmp_path / "events.db"
    conn = connect(db_path)
    q_json = json.dumps({"questions": [{"q": "Why change `last_item`?", "a": "Fix index."}]})
    with FakeServer([
        {"model": "m", "choices": [{"message": {"content": eng}}]},
        {"model": "m", "choices": [{"message": {"content": eng}}]},
        {"model": "m", "choices": [{"message": {"content": eng}}]},
        {"model": "m", "choices": [{"message": {"content": q_json}}]},
        {"model": "m", "choices": [{"message": {"content": ""}}]},
        {"model": "m", "choices": [{"message": {"content": q_json}}]},
    ]) as srv:
        prov = Provider(name="local", base_url=srv.url, model="m", local=True)
        res_same = explain(SAMPLE_DIFF, "hi", ChatClient(prov), conn=conn, task_id="tb2")
        assert res_same.lang == "en"
        assert res_same.badge == "not translated: showing English"

        res_empty = explain(SAMPLE_DIFF, "hi", ChatClient(prov), conn=conn, task_id="tb3")
        assert res_empty.text == ""
        assert res_empty.badge == "empty explanation"
    conn.close()
