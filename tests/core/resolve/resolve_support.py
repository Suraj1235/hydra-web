"""Test doubles shared by the resolve tests: a loopback-only egress and a local fixture server."""

from __future__ import annotations

import ipaddress
import json
import threading
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterator
from urllib.parse import urljoin, urlsplit

import httpx

from hydra_aci.core.ports import EgressError, EgressRefused, FetchRequest, FetchResponse
from hydra_aci.core.resolve.net import is_protocol_read


class LocalEgress:
    """A real HTTP egress for loopback tests with the rules discovery relies on.

    Only loopback addresses; a state change needs an intent id; a POST without
    one passes only if :func:`is_protocol_read` says it changes nothing.
    """

    def __init__(self) -> None:
        self.requests: list[FetchRequest] = []

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        url = request.url
        if request.method.upper() not in ("GET", "HEAD", "OPTIONS") and not request.intent_id \
                and not is_protocol_read(request):
            raise EgressRefused("a state-changing request needs an approved intent")
        self.requests.append(request)
        redirects: list[str] = []
        async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
            while True:
                host = urlsplit(url).hostname or ""
                if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
                    raise EgressRefused(f"not a loopback address: {host}")
                try:
                    response = await client.request(request.method, url, headers=dict(request.headers),
                                                    content=request.body, timeout=request.timeout_s)
                except httpx.HTTPError as error:
                    raise EgressError(str(error)) from error
                if response.status_code not in (301, 302, 303, 307, 308) or len(redirects) >= request.max_redirects:
                    break
                url = urljoin(url, response.headers.get("location", ""))
                redirects.append(url)
        body = response.content
        return FetchResponse(status=response.status_code, url=url, headers=dict(response.headers),
                             body=body[: request.max_bytes], truncated=len(body) > request.max_bytes,
                             redirects=tuple(redirects))

    def paths(self) -> list[tuple[str, str]]:
        return [(r.method, urlsplit(r.url).path) for r in self.requests]


Reply = tuple[int, Mapping[str, str], bytes]
Route = Callable[[str, str, bytes, Mapping[str, str]], Reply]


def reply(body: Any, status: int = 200, content_type: str = "application/json", **headers: str) -> Reply:
    data = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
    return status, {"Content-Type": content_type, **headers}, data


@contextmanager
def fixture_site(routes: Mapping[str, Reply | Route], host: str = "127.0.0.1") -> Iterator[str]:
    """Serve ``routes`` (by path) on a loopback port; yields the base URL without a slash."""

    seen: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            parts = urlsplit(self.path)
            seen.append((self.command, self.path))
            route = routes.get(parts.path)
            if route is None:
                status, headers, data = 404, {"Content-Type": "text/plain"}, b"not found"
            elif callable(route):
                status, headers, data = route(self.command, self.path, body, dict(self.headers.items()))
            else:
                status, headers, data = route
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = do_PUT = _serve

    server = ThreadingHTTPServer((host, 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
