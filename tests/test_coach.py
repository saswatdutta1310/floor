"""Tests for coach diff explanation, structure validation, 3-question check, and Bhasha."""
from __future__ import annotations

from pathlib import Path

import pytest
from fake_server import FakeServer

from floor.card import reduce
from floor.coach import check_structure, explain, extract_tokens, normalize_digits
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
        assert len(srv.requests) == 1

    st = reduce(iter_events(conn, "t2"))
    assert st.privacy_tags == ("code-sent-to-cloud",)
    assert st.cost != "unverified" and st.cost > 0
    conn.close()
