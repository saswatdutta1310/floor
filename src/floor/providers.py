"""OpenAI-compatible synchronous chat client and provider ladder."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from floor.config import Provider

ErrorKind = Literal["timeout", "connect", "rate_limit", "server", "auth", "bad_response"]
_RETRYABLE: frozenset[ErrorKind] = frozenset({"connect", "rate_limit", "server"})


class ProviderError(Exception):
    """Typed provider call failure without leaking headers or secrets."""

    def __init__(self, kind: ErrorKind, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Completion:
    text: str
    tool_calls: list[ToolCall]
    tokens_in: int | None
    tokens_out: int | None
    latency_ms: int
    model: str


class ChatClient:
    """Synchronous OpenAI-compatible /chat/completions client."""

    def __init__(self, provider: Provider, timeout: float = 30.0, backoff: float = 0.05) -> None:
        self.provider = provider
        self.timeout = timeout
        self.backoff = backoff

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
            except ProviderError as exc:
                if attempt == 0 and exc.kind in _RETRYABLE:
                    time.sleep(self.backoff)
                    continue
                raise
            except httpx.TimeoutException as exc:
                raise ProviderError("timeout", "request timed out") from exc
            except httpx.TransportError as exc:
                if attempt == 0:
                    time.sleep(self.backoff)
                    continue
                raise ProviderError("connect", "connection failed") from exc
        raise AssertionError("unreachable")

    def _parse(self, resp: httpx.Response, latency_ms: int) -> Completion:
        code = resp.status_code
        if code in (401, 403):
            raise ProviderError("auth", f"auth failed ({code})", code)
        if code == 429:
            raise ProviderError("rate_limit", "rate limited (429)", code)
        if 500 <= code < 600:
            raise ProviderError("server", f"server error ({code})", code)
        if code >= 400:
            raise ProviderError("bad_response", f"http error ({code})", code)
        try:
            data = resp.json()
            msg = data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError("bad_response", "malformed completion response", code) from exc
        text = msg.get("content") or ""
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        tool_calls: list[ToolCall] = []
        for idx, tc in enumerate(msg.get("tool_calls") or []):
            try:
                fn = tc["function"]
                raw_args = fn.get("arguments", "{}")
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(args, dict):
                    raise TypeError("arguments must be object")
                tool_calls.append(ToolCall(str(tc.get("id") or f"tc-{idx}"), str(fn["name"]), args))
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderError("bad_response", "malformed tool call", code) from exc
        if not tool_calls and text:
            tool_calls = _parse_text_tool_call(text)
        return Completion(
            text=text,
            tool_calls=tool_calls,
            tokens_in=tin if type(tin) is int else None,
            tokens_out=tout if type(tout) is int else None,
            latency_ms=latency_ms,
            model=str(data.get("model") or self.provider.model),
        )


def _parse_text_tool_call(text: str) -> list[ToolCall]:
    s = text.strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if len(lines) < 3 or lines[-1].strip() != "```":
            return []
        s = "\n".join(lines[1:-1]).strip()
    if not (s.startswith("{") and s.endswith("}")):
        return []
    try:
        obj = json.loads(s)
    except ValueError:
        return []
    if (
        isinstance(obj, dict)
        and set(obj.keys()) == {"tool", "args"}
        and isinstance(obj["tool"], str)
        and obj["tool"]
        and isinstance(obj["args"], dict)
    ):
        return [ToolCall(id="text-0", name=obj["tool"], arguments=obj["args"])]
    return []
