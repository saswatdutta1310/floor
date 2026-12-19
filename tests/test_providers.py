"""Tests for OpenAI-compatible ChatClient, tool fallback, and Ladder."""

from __future__ import annotations

import json

import pytest
from fake_server import FakeServer

from floor.config import Config, Provider
from floor.providers import ChatClient, Completion, Ladder, ProviderError


def _local(url: str) -> Provider:
    return Provider(name="local", base_url=url, model="qwen", local=True)


def _remote(url: str) -> Provider:
    return Provider(
        name="openai", base_url=url, model="gpt-4o", local=False, api_key_env="TEST_KEY"
    )


def test_local_omits_auth_and_remote_reads_key_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok = {"model": "qwen", "choices": [{"message": {"content": "hi"}}]}
    with FakeServer([ok, ok]) as srv:
        c_local = ChatClient(_local(srv.url), backoff=0.001)
        res = c_local.complete([{"role": "user", "content": "hello"}])
        assert res.text == "hi"
        assert "authorization" not in srv.requests[0].headers

        c_remote = ChatClient(_remote(srv.url), backoff=0.001)
        monkeypatch.delenv("TEST_KEY", raising=False)
        with pytest.raises(ProviderError) as exc_info:
            c_remote.complete([{"role": "user", "content": "hello"}])
        assert exc_info.value.kind == "auth"

        monkeypatch.setenv("TEST_KEY", "sk-secret-xyz")
        c_remote.complete([{"role": "user", "content": "hello"}])
        assert srv.requests[1].headers.get("authorization") == "Bearer sk-secret-xyz"
        assert json.loads(srv.requests[1].body)["model"] == "gpt-4o"


def test_429_and_500_retry_once_auth_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = {"model": "m", "choices": [{"message": {"content": "ok"}}]}
    with FakeServer([429, ok, 500, 500, 401, ok]) as srv:
        client = ChatClient(_local(srv.url), backoff=0.001)
        assert client.complete([{"role": "user", "content": "1"}]).text == "ok"
        assert len(srv.requests) == 2

        with pytest.raises(ProviderError) as e500:
            client.complete([{"role": "user", "content": "2"}])
        assert e500.value.kind == "server"
        assert len(srv.requests) == 4

        monkeypatch.setenv("TEST_KEY", "sk-super-secret")
        rc = ChatClient(_remote(srv.url), backoff=0.001)
        with pytest.raises(ProviderError) as e401:
            rc.complete([{"role": "user", "content": "3"}])
        assert e401.value.kind == "auth"
        assert len(srv.requests) == 5
        assert "sk-super-secret" not in str(e401.value)


def test_timeout_and_malformed_json() -> None:
    with FakeServer([("hang", 0.3), "{bad json"]) as srv:
        client = ChatClient(_local(srv.url), timeout=0.05, backoff=0.001)
        with pytest.raises(ProviderError) as e_to:
            client.complete([{"role": "user", "content": "hang"}])
        assert e_to.value.kind == "timeout"
        assert len(srv.requests) == 1

        with pytest.raises(ProviderError) as e_bad:
            client.complete([{"role": "user", "content": "bad"}])
        assert e_bad.value.kind == "bad_response"


def test_usage_normalization_and_native_tool_calls() -> None:
    with_usage = {
        "model": "gpt-4o-mini",
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                        }
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
    }
    no_usage = {"model": "qwen", "choices": [{"message": {"content": "done"}}]}
    with FakeServer([with_usage, no_usage]) as srv:
        client = ChatClient(_local(srv.url), backoff=0.001)
        r1 = client.complete([{"role": "user", "content": "1"}])
        assert r1.tokens_in == 12 and r1.tokens_out == 8
        assert r1.latency_ms >= 0
        assert r1.model == "gpt-4o-mini"
        assert len(r1.tool_calls) == 1
        assert r1.tool_calls[0].name == "read_file"
        assert r1.tool_calls[0].arguments == {"path": "a.py"}

        r2 = client.complete([{"role": "user", "content": "2"}])
        assert r2.tokens_in is None and r2.tokens_out is None
        assert r2.tool_calls == []


def test_multiple_tool_calls_unknown_tools_and_invalid_tool_call_args() -> None:
    multi = {
        "model": "qwen",
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "tc1",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                        },
                        {
                            "id": "tc2",
                            "type": "function",
                            "function": {"name": "totally_unknown_tool", "arguments": '{"x": 1}'},
                        },
                    ],
                }
            }
        ],
    }
    bad_json_args = {
        "model": "qwen",
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [{"id": "tc1", "function": {"name": "run", "arguments": "{bad"}}],
                }
            }
        ],
    }
    non_obj_args = {
        "model": "qwen",
        "choices": [
            {
                "message": {
                    "content": "",
                    "tool_calls": [
                        {"id": "tc1", "function": {"name": "run", "arguments": "[1, 2]"}}
                    ],
                }
            }
        ],
    }
    with FakeServer([multi, bad_json_args, non_obj_args]) as srv:
        client = ChatClient(_local(srv.url), backoff=0.001)
        res = client.complete([{"role": "user", "content": "multi"}])
        assert [(tc.id, tc.name, tc.arguments) for tc in res.tool_calls] == [
            ("tc1", "read_file", {"path": "a.py"}),
            ("tc2", "totally_unknown_tool", {"x": 1}),
        ]

        for _ in range(2):
            with pytest.raises(ProviderError) as exc_info:
                client.complete([{"role": "user", "content": "bad"}])
            assert exc_info.value.kind == "bad_response"


def test_non_dict_message_fields_and_oversized_body(monkeypatch: pytest.MonkeyPatch) -> None:
    import floor.providers as prov_mod

    malformed = [
        {"choices": [{"message": None}]},
        {"choices": [{"message": "oops"}]},
        {"choices": [{"message": {"content": 123}}]},
        {"choices": [{"message": {"content": "", "tool_calls": [{"function": "bad"}]}}]},
    ]
    with FakeServer(malformed) as srv:
        client = ChatClient(_local(srv.url), backoff=0.001)
        for _ in malformed:
            with pytest.raises(ProviderError) as exc_info:
                client.complete([{"role": "user", "content": "x"}])
            assert exc_info.value.kind == "bad_response"

    monkeypatch.setattr(prov_mod, "_MAX_RESPONSE_BYTES", 256)
    big = {"model": "qwen", "choices": [{"message": {"content": "a" * 512}}]}
    with FakeServer([big]) as srv:
        client = ChatClient(_local(srv.url), backoff=0.001)
        with pytest.raises(ProviderError) as exc_info:
            client.complete([{"role": "user", "content": "big"}])
        assert exc_info.value.kind == "bad_response"


def test_text_tool_call_fallback_and_ambiguity() -> None:
    def _msg(content: str) -> dict:
        return {"model": "qwen", "choices": [{"message": {"content": content}}]}

    cases = [
        _msg('{"tool": "run", "args": {"cmd": "pytest"}}'),
        _msg('```json\n{"tool": "edit", "args": {"path": "x.py"}}\n```'),
        _msg('Sure! {"tool": "run", "args": {}}'),
        _msg('{"tool": "a", "args": {}}\n{"tool": "b", "args": {}}'),
        _msg('{"tool": "a", "args": "not-a-dict"}'),
    ]
    with FakeServer(cases) as srv:
        client = ChatClient(_local(srv.url), backoff=0.001)
        r1 = client.complete([{"role": "user", "content": "1"}])
        assert len(r1.tool_calls) == 1
        assert r1.tool_calls[0].name == "run"
        assert r1.tool_calls[0].arguments == {"cmd": "pytest"}

        r2 = client.complete([{"role": "user", "content": "2"}])
        assert len(r2.tool_calls) == 1
        assert r2.tool_calls[0].name == "edit"

        for _ in range(3):
            assert client.complete([{"role": "user", "content": "x"}]).tool_calls == []


def test_ladder_ordering_privacy_tags_and_cost() -> None:
    p_local = Provider(name="local", base_url="http://127.0.0.1:1/v1", model="qwen", local=True)
    p_cloud = Provider(
        name="openai",
        base_url="https://api.example/v1",
        model="gpt-4o",
        local=False,
        api_key_env="OPENAI_API_KEY",
        cost_in_per_mtok=2.5,
        cost_out_per_mtok=10.0,
    )
    p_noprice = Provider(
        name="other", base_url="https://other/v1", model="m", local=False, api_key_env="OTHER_KEY"
    )
    cfg = Config(providers=[p_cloud, p_local, p_noprice], ladder=["local", "openai"])
    ladder = Ladder(cfg)

    assert ladder.current() == p_local
    assert ladder.privacy_tag(p_local) == "local"
    assert ladder.privacy_tag(p_cloud) == "code-sent-to-openai"
    assert ladder.leaves_local(p_local, p_cloud) is True
    assert ladder.leaves_local(p_cloud, p_local) is False

    nxt = ladder.next()
    assert nxt == p_cloud
    assert ladder.current() == p_cloud
    assert ladder.next() is None

    c_with = Completion("ok", [], tokens_in=1000, tokens_out=500, latency_ms=10, model="gpt-4o")
    c_none = Completion("ok", [], tokens_in=None, tokens_out=500, latency_ms=10, model="gpt-4o")
    assert ladder.cost(p_local, c_none) == 0.0
    assert ladder.cost(p_noprice, c_with) is None
    assert ladder.cost(p_cloud, c_none) is None
    assert ladder.cost(p_cloud, c_with) == pytest.approx((1000 * 2.5 + 500 * 10.0) / 1_000_000.0)

    # Ladder never exceeds 2 rungs: Config rejects >2, and Ladder slices [:2] defensively.
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Config(providers=[p_local, p_cloud, p_noprice], ladder=["local", "openai", "other"])
    cfg3 = Config.model_construct(
        providers=[p_local, p_cloud, p_noprice], ladder=["local", "openai", "other"]
    )
    ladder3 = Ladder(cfg3)
    assert ladder3.current() == p_local
    assert ladder3.next() == p_cloud
    assert ladder3.next() is None
