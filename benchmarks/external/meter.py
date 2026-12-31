"""Count each task's model calls and tokens the same way for every system.

A loopback proxy in front of the model endpoint: a system is given ``<url>/<tag>/v1`` as its
endpoint, and what passes under ``tag`` is counted. It changes nothing in the request except
the key, so both systems reach the same relay with the same settings.
"""

from __future__ import annotations

import json
import secrets
import threading
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

#: USD per million tokens, the list price with_bedrock.py uses.
PRICE = {"input": 3.00, "cached": 0.30, "output": 15.00}


@dataclass
class Usage:
    model_calls: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    model_errors: int = 0

    @property
    def usd(self) -> float:
        fresh = self.input_tokens - self.cached_tokens
        spent = (fresh * PRICE["input"] + self.cached_tokens * PRICE["cached"]
                 + self.output_tokens * PRICE["output"]) / 1e6
        return round(spent, 4)

    def record(self) -> dict[str, Any]:
        return {**asdict(self), "usd": self.usd}


def usage_in(body: bytes, *, stream: bool) -> dict[str, Any]:
    """The ``usage`` object of a completion, streamed or not; empty when there is none."""

    try:
        if not stream:
            return json.loads(body).get("usage") or {}
        usage: dict[str, Any] = {}
        for line in body.decode("utf-8", "replace").splitlines():
            if line.startswith("data: {"):
                usage = json.loads(line[6:]).get("usage") or usage
        return usage
    except (ValueError, AttributeError):
        return {}


class Meter:
    """``with Meter(base_url, api_key) as meter``: ``meter.base(tag)``, then ``meter.take(tag)``."""

    def __init__(self, upstream: str, upstream_key: str) -> None:
        self.upstream, self._upstream_key = upstream.rstrip("/"), upstream_key
        self.key = "meter-" + secrets.token_hex(16)
        self._usage: dict[str, Usage] = {}
        self._lock = threading.Lock()
        meter = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:
                meter._forward(self, None)

            def do_POST(self) -> None:
                meter._forward(self, self.rfile.read(int(self.headers.get("Content-Length") or 0)))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def __enter__(self) -> Meter:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def base(self, tag: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/{tag}/v1"

    def take(self, tag: str) -> Usage:
        with self._lock:
            return self._usage.pop(tag, Usage())

    def _forward(self, handler: BaseHTTPRequestHandler, body: bytes | None) -> None:
        tag, _, rest = handler.path.lstrip("/").partition("/v1")
        if handler.headers.get("Authorization") != f"Bearer {self.key}":
            status, data, kind = 401, b'{"error":{"message":"wrong meter key"}}', "application/json"
        else:
            request = urllib.request.Request(self.upstream + rest, data=body, headers={
                "Authorization": f"Bearer {self._upstream_key}", "Content-Type": "application/json"})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(request, timeout=900) as response:
                    status, data = response.status, response.read()
                    kind = response.headers.get("Content-Type", "application/json")
            except urllib.error.HTTPError as error:
                status, data, kind = error.code, error.read(), "application/json"
            except OSError as error:
                data = json.dumps({"error": {"message": f"upstream: {type(error).__name__}"}}).encode()
                status, kind = 502, "application/json"
            if body is not None:
                self._count(tag, status, usage_in(data, stream=b'"stream": true' in body or b'"stream":true' in body))
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", kind)
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the system gave up on the call (its time limit); the tokens are still counted

    def _count(self, tag: str, status: int, usage: dict[str, Any]) -> None:
        with self._lock:
            total = self._usage.setdefault(tag, Usage())
            if status != 200:
                total.model_errors += 1
                return
            total.model_calls += 1
            total.input_tokens += usage.get("prompt_tokens") or 0
            total.output_tokens += usage.get("completion_tokens") or 0
            total.cached_tokens += (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
