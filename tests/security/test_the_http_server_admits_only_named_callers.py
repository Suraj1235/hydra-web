"""The HTTP MCP server: every request needs the token; Host and Origin exact.

With a token set, a loopback caller without it was still admitted, so any local
process -- or a web page after DNS rebinding -- could drive Hydra. No Host check
existed, and any loopback Origin on any port was accepted.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from hydra_aci.mcp_http_server import create_mcp_http_server

TOKEN = "s3cr3t"
PING = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()


class Engine:
    protocol_version = "2025-11-25"

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def process_request(self, request: dict) -> list[dict]:
        self.requests.append(request)
        return [{"jsonrpc": "2.0", "id": request.get("id"), "result": {}}]

    async def shutdown(self) -> None:
        pass


@contextlib.contextmanager
def server(**kwargs: Any) -> Iterator[tuple[int, Engine]]:
    engine = Engine()
    http_server = create_mcp_http_server(("127.0.0.1", 0), engine=engine, **kwargs)
    thread = threading.Thread(target=http_server.serve_forever, daemon=True)
    thread.start()
    try:
        yield http_server.server_port, engine
    finally:
        http_server.shutdown()
        http_server.server_close()


def send(
    port: int,
    method: str = "POST",
    *,
    host: str | None = None,
    headers: list[tuple[str, str]] | None = None,
    token: str | None = TOKEN,
) -> http.client.HTTPResponse:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.putrequest(method, "/mcp", skip_host=True)
    for value in [host if host is not None else f"127.0.0.1:{port}"]:
        if value:
            connection.putheader("Host", value)
    if token is not None:
        connection.putheader("Authorization", f"Bearer {token}")
    body = PING if method == "POST" else b""
    connection.putheader("Content-Type", "application/json")
    connection.putheader("Accept", "application/json, text/event-stream")
    connection.putheader("Content-Length", str(len(body)))
    for name, value in headers or []:
        connection.putheader(name, value)
    connection.endheaders(body)
    response = connection.getresponse()
    response.read()
    connection.close()
    return response


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE", "OPTIONS"])
def test_every_request_needs_the_token(method: str) -> None:
    with server(http_token=TOKEN) as (port, engine):
        assert send(port, method, token=None).status == 401
        assert send(port, method, token="wrong").status == 401
        assert send(port, method, token="s3cr3t-é").status == 401
    assert engine.requests == []


def test_a_cors_preflight_needs_no_token_but_an_allowed_origin() -> None:
    with server(http_token=TOKEN, allowed_origins=["https://app.example"]) as (port, engine):
        preflight = [("Origin", "https://app.example"), ("Access-Control-Request-Method", "POST")]
        allowed = send(port, "OPTIONS", token=None, headers=preflight)
        refused = send(
            port, "OPTIONS", token=None,
            headers=[("Origin", "https://evil.example"), ("Access-Control-Request-Method", "POST")],
        )
    assert allowed.status == 204
    assert "authorization" in allowed.getheader("Access-Control-Allow-Headers")
    assert refused.status == 403
    assert engine.requests == []


@pytest.mark.parametrize(
    "host",
    ["attacker.example", "attacker.example:{port}", "127.0.0.1", "127.0.0.1:1", "localhost.:{port}", ""],
)
def test_a_host_that_does_not_name_the_server_is_refused(host: str) -> None:
    with server(http_token=TOKEN) as (port, engine):
        for method in ("POST", "GET", "DELETE", "OPTIONS"):
            assert send(port, method, host=host.format(port=port)).status == 403, method
    assert engine.requests == []


def test_a_second_host_header_is_refused() -> None:
    with server() as (port, engine):
        assert send(port, headers=[("Host", "attacker.example")]).status == 403
    assert engine.requests == []


@pytest.mark.parametrize("host", ["127.0.0.1:{port}", "localhost:{port}", "LOCALHOST:{port}", "[::1]:{port}"])
def test_the_servers_own_names_are_accepted(host: str) -> None:
    with server(http_token=TOKEN) as (port, engine):
        assert send(port, host=host.format(port=port)).status == 200
    assert len(engine.requests) == 1


def test_an_extra_host_must_be_named_exactly() -> None:
    with server(allowed_hosts=["hydra.internal:8765"]) as (port, _engine):
        assert send(port, host="hydra.internal:8765").status == 200
        assert send(port, host="hydra.internal").status == 403


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "null",
        "http://localhost:3000",  # another local web app, previously admitted
        "http://127.0.0.1",
        "https://127.0.0.1:{port}",
        "http://127.0.0.1:{port}/",
        "https://app.example.evil.example",
    ],
)
def test_an_origin_not_listed_exactly_is_refused(origin: str) -> None:
    with server(allowed_origins=["https://app.example"]) as (port, engine):
        assert send(port, headers=[("Origin", origin.format(port=port))]).status == 403
    assert engine.requests == []


@pytest.mark.parametrize("origin", ["http://127.0.0.1:{port}", "http://localhost:{port}", "https://app.example"])
def test_listed_origins_are_accepted(origin: str) -> None:
    with server(allowed_origins=["https://app.example/"]) as (port, engine):
        response = send(port, headers=[("Origin", origin.format(port=port))])
    assert response.status == 200
    assert response.getheader("Access-Control-Allow-Origin") == origin.format(port=port)
