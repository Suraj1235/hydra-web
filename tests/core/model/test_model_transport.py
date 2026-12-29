"""The direct model transport's guards, and model requests through egress."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from hydra_aci.core.model import (MODEL_REQUEST_FIELDS, EgressTransport, HttpxTransport, TransportError,
                                  TransportRefused)
from hydra_aci.core.model.transport import REPLY_MAX_BYTES
from hydra_aci.core.net import AllowList, HttpEgress
from hydra_aci.core.safety import CommitGate, ReadRequest

pytestmark = pytest.mark.asyncio


def mock(handler) -> HttpxTransport:  # type: ignore[no-untyped-def]
    return HttpxTransport(client=httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False))


@pytest.mark.parametrize("url", ["http://models.example/v1", "ftp://127.0.0.1/x", "http://10.0.0.5/v1"])
async def test_a_key_never_leaves_in_the_clear(url: str) -> None:
    with pytest.raises(TransportRefused, match="https"):
        await mock(lambda request: httpx.Response(200)).post(url, {}, b"{}", timeout_s=5)


async def test_a_redirect_is_not_followed() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://evil.example/steal"})

    reply = await mock(handler).post("https://models.example/v1", {"authorization": "Bearer k"}, b"{}", timeout_s=5)
    assert reply.status == 307 and seen == ["https://models.example/v1"]


async def test_an_oversized_reply_is_refused() -> None:
    transport = mock(lambda request: httpx.Response(200, content=b"x" * (REPLY_MAX_BYTES + 1)))
    with pytest.raises(TransportRefused, match="too large"):
        await transport.post("https://models.example/v1", {}, b"{}", timeout_s=5)


async def test_a_slow_reply_times_out() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200)

    with pytest.raises(TransportError, match="timed out"):
        await mock(slow).post("https://models.example/v1", {}, b"{}", timeout_s=0.05)


class _Model(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("content-length", 0)))
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def endpoint() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1/chat/completions"
    server.shutdown()
    server.server_close()


async def test_egress_lets_a_model_request_out_only_when_the_endpoint_is_armed(endpoint: str) -> None:
    """A POST is state changing to egress: the composition root must arm the model endpoint as a read."""

    host = endpoint.split("/")[2]
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}]}).encode()
    async with HttpEgress(allow=AllowList.of(host)) as egress:
        with pytest.raises(TransportRefused):
            await EgressTransport(egress).post(endpoint, {"content-type": "application/json"}, body, timeout_s=10)
    gate = CommitGate()
    gate.expect("model-endpoint", [ReadRequest("POST", endpoint, vary=MODEL_REQUEST_FIELDS)])
    async with HttpEgress(allow=AllowList.of(host), gate=gate) as egress:
        reply = await EgressTransport(egress).post(endpoint, {"content-type": "application/json"}, body, timeout_s=10)
    assert reply.status == 200 and json.loads(reply.body) == {"ok": True}
