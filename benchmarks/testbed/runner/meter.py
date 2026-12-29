"""An OpenAI-compatible proxy between every system and the model.

Model calls and tokens are counted here, not taken from the system's own report,
and every system gets the same model (the single-model arm). Each trial has its own
base URL, so calls are attributed exactly. Scripted upstreams are marked as such and
can never produce competitive evidence.
"""

from __future__ import annotations

import json
import logging
import random
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator, Protocol

import httpx

logger = logging.getLogger("testbed.meter")


class Upstream(Protocol):
    kind: str  # "live" or "scripted"
    model: str

    def complete(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...

    def stream(self, payload: dict[str, Any]) -> tuple[int, Iterator[bytes]]: ...

    def describe(self) -> dict[str, Any]: ...


class HttpUpstream:
    """A real endpoint: any OpenAI-compatible ``/chat/completions``."""

    kind = "live"

    def __init__(self, base_url: str, api_key: str, model: str, *, timeout_s: float = 900.0,
                 provider: str | None = None, extra: dict[str, Any] | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self.model = model
        self.provider = provider or httpx.URL(base_url).host
        self.extra = dict(extra or {})
        self.client = httpx.Client(timeout=httpx.Timeout(timeout_s, connect=30))

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"} if self._key else {}

    def complete(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        response = self.client.post(f"{self.base_url}/chat/completions", json={**payload, **self.extra},
                                    headers=self._headers())
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, {"error": {"message": response.text[:500]}}

    def stream(self, payload: dict[str, Any]) -> tuple[int, Iterator[bytes]]:
        request = self.client.build_request("POST", f"{self.base_url}/chat/completions",
                                            json={**payload, **self.extra}, headers=self._headers())
        response = self.client.send(request, stream=True)

        def chunks() -> Iterator[bytes]:
            try:
                yield from response.iter_raw()
            finally:
                response.close()

        return response.status_code, chunks()

    def describe(self) -> dict[str, Any]:
        return {"kind": self.kind, "model": self.model, "provider": self.provider, "base_url_host": self.provider}


@dataclass
class ModelCall:
    trial: str
    at: float
    duration_s: float
    input_tokens: int
    output_tokens: int
    estimated: bool
    status: int


class Meter:
    def __init__(self, upstream: Upstream) -> None:
        self.upstream = upstream
        self.api_key = f"meter-{secrets.token_hex(12)}"
        self.calls: list[ModelCall] = []
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 1200

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _reply(self, status: int, payload: Any) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if re.fullmatch(r"/t/[\w.-]+/v1/models", self.path):
                    self._reply(200, {"object": "list", "data": [{"id": owner.upstream.model, "object": "model"}]})
                else:
                    self._reply(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                match = re.fullmatch(r"/t/([\w.-]+)/v1/chat/completions", self.path.split("?")[0])
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(length, 32 << 20))
                if self.headers.get("Authorization") != f"Bearer {owner.api_key}":
                    self._reply(401, {"error": {"message": "wrong key"}})
                    return
                if not match:
                    self._reply(404, {"error": {"message": "only /chat/completions is served"}})
                    return
                try:
                    payload = json.loads(raw)
                except ValueError:
                    self._reply(400, {"error": {"message": "bad JSON"}})
                    return
                payload["model"] = owner.upstream.model
                if payload.get("stream"):
                    owner._stream(self, match.group(1), payload)
                else:
                    owner._complete(self, match.group(1), payload)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.2,), daemon=True)

    def __enter__(self) -> Meter:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def url_for(self, trial: str) -> str:
        safe = re.sub(r"[^\w.-]", "_", trial)
        return f"http://127.0.0.1:{self._server.server_address[1]}/t/{safe}/v1"

    def _record(self, trial: str, started: float, status: int, usage: dict[str, Any] | None,
                request: dict[str, Any], output_text: str) -> None:
        estimated = not usage
        usage = usage or {}
        input_tokens = int(usage.get("prompt_tokens") or len(json.dumps(request.get("messages", []))) // 4)
        output_tokens = int(usage.get("completion_tokens") or len(output_text) // 4)
        with self._lock:
            self.calls.append(ModelCall(trial, started, time.monotonic() - started, input_tokens, output_tokens,
                                        estimated, status))

    def _complete(self, handler: Any, trial: str, payload: dict[str, Any]) -> None:
        started = time.monotonic()
        try:
            status, body = self.upstream.complete(payload)
        except httpx.HTTPError as exc:
            self._record(trial, started, 502, None, payload, "")
            handler._reply(502, {"error": {"message": f"upstream: {type(exc).__name__}"}})
            return
        text = json.dumps(body.get("choices", [])) if isinstance(body, dict) else ""
        self._record(trial, started, status, body.get("usage") if isinstance(body, dict) else None, payload, text)
        handler._reply(status, body)

    def _stream(self, handler: Any, trial: str, payload: dict[str, Any]) -> None:
        started = time.monotonic()
        payload = {**payload, "stream_options": {**(payload.get("stream_options") or {}), "include_usage": True}}
        try:
            status, chunks = self.upstream.stream(payload)
        except httpx.HTTPError as exc:
            self._record(trial, started, 502, None, payload, "")
            handler._reply(502, {"error": {"message": f"upstream: {type(exc).__name__}"}})
            return
        handler.send_response(status)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.close_connection = True
        received = b""
        try:
            for chunk in chunks:
                received += chunk
                handler.wfile.write(chunk)
                handler.wfile.flush()
        finally:
            usage = None
            for line in received.decode("utf-8", "replace").splitlines():
                if line.startswith("data: ") and '"usage"' in line:
                    try:
                        usage = json.loads(line[6:]).get("usage") or usage
                    except ValueError:
                        pass
            self._record(trial, started, status, usage, payload, received.decode("utf-8", "replace"))

    def usage(self, trial: str) -> dict[str, Any]:
        safe = re.sub(r"[^\w.-]", "_", trial)
        with self._lock:
            calls = [c for c in self.calls if c.trial == safe]
        return {
            "model_calls": len(calls),
            "failed_model_calls": sum(c.status >= 400 for c in calls),
            "input_tokens": sum(c.input_tokens for c in calls),
            "output_tokens": sum(c.output_tokens for c in calls),
            "model_time_s": round(sum(c.duration_s for c in calls), 3),
            "tokens_estimated": any(c.estimated for c in calls),
        }

    def call_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return [asdict(c) for c in self.calls]


def liveness_probe(upstream: Upstream, *, rounds: int = 3, seed: int | None = None) -> dict[str, Any]:
    """Random arithmetic a stub cannot answer. A real model passes at least 2 of 3."""
    rng = random.Random(seed if seed is not None else secrets.randbits(32))
    correct = 0
    for _ in range(rounds):
        a, b = rng.randint(1000, 9999), rng.randint(1000, 9999)
        payload = {
            "model": upstream.model,
            "temperature": 0,
            "max_tokens": 256,
            "messages": [{"role": "user", "content": f"What is {a} + {b}? Answer with the number only."}],
        }
        try:
            status, body = upstream.complete(payload)
            text = body["choices"][0]["message"].get("content") or ""
        except (httpx.HTTPError, KeyError, IndexError, TypeError) as exc:
            logger.warning("liveness probe failed: %s", exc)
            continue
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
        if status == 200 and str(a + b) in re.sub(r"[,' ]", "", text):
            correct += 1
    return {"rounds": rounds, "correct": correct, "passed": correct >= max(1, rounds - 1)}
