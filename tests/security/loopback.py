"""Loopback recording servers and a resolver for egress security tests."""

from __future__ import annotations

import contextlib
import ssl
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from hydra_aci.egress import EgressGrant, EgressPolicy

Reply = tuple[int, dict[str, str], bytes]


class Recorder:
    """An HTTP(S) server on 127.0.0.1 that records every request it receives."""

    def __init__(
        self,
        reply: Callable[[dict[str, Any]], Reply] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.requests: list[dict[str, Any]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                entry = {
                    "method": self.command,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": self.rfile.read(length) if length else b"",
                    "connection": self.client_address,
                }
                recorder.requests.append(entry)
                status, headers, body = (reply or (lambda _e: (200, {}, b"ok")))(entry)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

        class Server(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                pass  # a refused TLS handshake is an expected outcome here

        self._server = Server(("127.0.0.1", 0), Handler)
        if ssl_context is not None:
            self._server.socket = ssl_context.wrap_socket(self._server.socket, server_side=True)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@contextlib.contextmanager
def recorder(
    reply: Callable[[dict[str, Any]], Reply] | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> Iterator[Recorder]:
    server = Recorder(reply, ssl_context)
    try:
        yield server
    finally:
        server.close()


async def to_loopback(_host: str, _port: int) -> list[str]:
    """Every name resolves to 127.0.0.1, as tenants of one CDN edge share an address."""
    return ["127.0.0.1"]


def loopback_policy() -> EgressPolicy:
    return EgressPolicy(resolver=to_loopback, grant=EgressGrant.from_values(networks=["127.0.0.0/8"]))
