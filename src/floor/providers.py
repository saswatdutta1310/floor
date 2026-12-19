"""OpenAI-compatible synchronous chat client and provider ladder."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from floor.config import Config, Provider

ErrorKind = Literal["timeout", "connect", "rate_limit", "server", "auth", "bad_response"]
_RETRYABLE: frozenset[ErrorKind] = frozenset({"connect", "rate_limit", "server"})
_STATUS_KIND: dict[int, ErrorKind] = {401: "auth", 403: "auth", 429: "rate_limit"}
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024


class ProviderError(Exception):
    """Typed provider call failure without leaking headers or secrets."""
    def __init__(self, kind: ErrorKind, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.kind, self.status_code = kind, status_code


@dataclass(frozen=True)
class ToolCall:
    id: str; name: str; arguments: dict[str, Any]  # noqa: E702


@dataclass(frozen=True)
class Completion:
    text: str; tool_calls: list[ToolCall]; tokens_in: int | None  # noqa: E702
    tokens_out: int | None; latency_ms: int; model: str  # noqa: E702


class ChatClient:
    """Synchronous OpenAI-compatible /chat/completions client."""
    def __init__(self, provider: Provider, timeout: float = 30.0, backoff: float = 0.05) -> None:
        self.provider, self.timeout, self.backoff = provider, timeout, backoff
    def _headers(self) -> dict[str, str]:
        hdrs = {"Content-Type": "application/json"}
        if not self.provider.local:
            key = os.environ.get(self.provider.api_key_env or "", "")
            if not key:
                raise ProviderError("auth", f"missing env var {self.provider.api_key_env}")
            hdrs["Authorization"] = f"Bearer {key}"
        return hdrs
    def complete(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None
    ) -> Completion:
        url = f"{self.provider.base_url.rstrip('/')}/chat/completions"
        body: dict[str, Any] = {"model": self.provider.model, "messages": messages}
        if tools:
            body["tools"] = tools
        hdrs = self._headers()
        for attempt in range(2):
            t0 = time.monotonic()
            try:
                resp = httpx.post(url, json=body, headers=hdrs, timeout=self.timeout)
                return self._parse(resp, int((time.monotonic() - t0) * 1000))
            except httpx.TimeoutException as exc:
                raise ProviderError("timeout", "request timed out") from exc
            except (ProviderError, httpx.TransportError) as exc:
                err = exc if isinstance(exc, ProviderError) else ProviderError("connect", "connect failed")  # noqa: E501
                if attempt == 0 and err.kind in _RETRYABLE:
                    time.sleep(self.backoff)
                    continue
                raise err from exc
        raise AssertionError("unreachable")

    def _parse(self, resp: httpx.Response, latency_ms: int) -> Completion:
        code = resp.status_code
        if kind := _STATUS_KIND.get(code) or ("server" if 500 <= code < 600 else None):
            raise ProviderError(kind, f"http error ({code})", code)
        if code >= 400:
            raise ProviderError("bad_response", f"http error ({code})", code)
        if len(resp.content) > _MAX_RESPONSE_BYTES:
            raise ProviderError("bad_response", "response body exceeds limit", code)
        try:
            data = resp.json()
            msg = data["choices"][0]["message"]
            if not isinstance(msg, dict):
                raise TypeError("message must be object")
            raw_content = msg.get("content")
            if raw_content is None:
                text = ""
            elif isinstance(raw_content, str):
                text = raw_content
            else:
                raise TypeError("content must be string or null")
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError("bad_response", "malformed completion response", code) from exc
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        calls = _parse_tool_calls(msg.get("tool_calls") or [], code)
        if not calls and text:
            calls = _parse_text_tool_call(text)
        return Completion(
            text, calls, tin if type(tin) is int else None, tout if type(tout) is int else None,
            latency_ms, str(data.get("model") or self.provider.model),
        )
def _parse_tool_calls(raw_calls: Any, code: int) -> list[ToolCall]:
    if not isinstance(raw_calls, list):
        raise ProviderError("bad_response", "malformed tool call", code)
    calls: list[ToolCall] = []
    for idx, tc in enumerate(raw_calls):
        try:
            fn = tc["function"]
            if not isinstance(fn, dict):
                raise TypeError("function must be object")
            raw = fn.get("arguments", "{}")
            args = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(args, dict):
                raise TypeError("arguments must be object")
            calls.append(ToolCall(str(tc.get("id") or f"tc-{idx}"), str(fn["name"]), args))
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("bad_response", "malformed tool call", code) from exc
    return calls
def _parse_text_tool_call(text: str) -> list[ToolCall]:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if len(lines) < 3 or lines[-1].strip() != "```":
            return []
        s = "\n".join(lines[1:-1]).strip()
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
        except ValueError:
            return []
        if isinstance(obj, dict) and set(obj) == {"tool", "args"}:
            if isinstance(obj["tool"], str) and obj["tool"] and isinstance(obj["args"], dict):
                return [ToolCall("text-0", obj["tool"], obj["args"])]
    return []
class Ladder:
    """Config-ordered provider ladder (max 2 rungs) with privacy and cost helpers."""
    def __init__(self, cfg: Config) -> None:
        self._rungs = [{p.name: p for p in cfg.providers}[n] for n in cfg.ladder[:2]]
        self._idx = 0
    def current(self) -> Provider:
        return self._rungs[self._idx]
    def next(self) -> Provider | None:
        if self._idx + 1 >= len(self._rungs):
            return None
        self._idx += 1
        return self._rungs[self._idx]
    @staticmethod
    def leaves_local(a: Provider, b: Provider) -> bool:
        return bool(a.local and not b.local)
    @staticmethod
    def privacy_tag(p: Provider) -> str:
        return "local" if p.local else f"code-sent-to-{p.name}"
    @staticmethod
    def cost(p: Provider, c: Completion) -> float | None:
        if p.local:
            return 0.0
        ci, co, ti, to = p.cost_in_per_mtok, p.cost_out_per_mtok, c.tokens_in, c.tokens_out
        if ci is None or co is None or ti is None or to is None:
            return None
        return (ti * ci + to * co) / 1_000_000.0
