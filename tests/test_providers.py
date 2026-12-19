"""Tests for OpenAI-compatible ChatClient, tool fallback, and Ladder."""

from __future__ import annotations

import json

import pytest
from fake_server import FakeServer

from floor.config import Provider
from floor.providers import ChatClient, ProviderError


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
