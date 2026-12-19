"""Scriptable fake OpenAI-compatible HTTP server for tests and demos."""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass(frozen=True)
class RecordedRequest:
    method: str; path: str; headers: dict[str, str]; body: str  # noqa: E702


class FakeServer:
    """ThreadingHTTPServer on a random port with a scripted response queue."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.queue: deque[Any] = deque(responses or [])
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        owner = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(n).decode("utf-8", errors="replace")
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with owner._lock:
                    owner.requests.append(RecordedRequest(self.command, self.path, hdrs, raw))
                    item = owner.queue.popleft() if owner.queue else (500, {"error": "empty"})
                status, payload = owner._resolve(item)
                body = payload if isinstance(payload, str) else json.dumps(payload)
                data = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)

    @staticmethod
    def _resolve(item: Any) -> tuple[int, Any]:
        if isinstance(item, tuple) and len(item) == 2 and item[0] == "hang":
            time.sleep(float(item[1]))
            return 200, {}
        if isinstance(item, tuple) and len(item) == 2:
            return int(item[0]), item[1]
        if isinstance(item, int):
            return item, {"error": f"status {item}"}
        return 200, item

    @property
    def url(self) -> str:
        host, port = self._srv.server_address
        return f"http://{host}:{port}/v1"

    def enqueue(self, *items: Any) -> None:
        with self._lock:
            self.queue.extend(items)
    def __enter__(self) -> FakeServer:
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return self
    def __exit__(self, *_: object) -> None:
        self._srv.shutdown()
        self._srv.server_close()


if __name__ == "__main__":
    with FakeServer([{"model": "demo", "choices": [{"message": {"content": "hi"}}]}]) as srv:
        print(f"FakeServer listening at {srv.url}")
        threading.Event().wait()
