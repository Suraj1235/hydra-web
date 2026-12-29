"""Local servers, gates and lookups shared by the page-runtime tests."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from hydra_aci.core.ports import GateDecision
from hydra_aci.core.schema import ElementDescriptor


@dataclass
class Route:
    body: bytes
    status: int = 200
    content_type: str = "text/html; charset=utf-8"
    headers: list[tuple[str, str]] = field(default_factory=list)
    delay: float = 0.0


@dataclass
class Hit:
    method: str
    path: str
    body: bytes
    headers: dict[str, str]


class LocalSite:
    """One origin whose pages tests register by path."""

    def __init__(self, host: str) -> None:
        self.routes: dict[str, Route] = {}
        self.hits: list[Hit] = []
        site = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                path = self.path.split("?")[0]
                site.hits.append(Hit(self.command, self.path, body, {k.lower(): v for k, v in self.headers.items()}))
                route = site.routes.get(path) or Route(b"<!doctype html><h1>not found</h1>", status=404)
                if route.delay:
                    time.sleep(route.delay)
                self.send_response(route.status)
                self.send_header("Content-Type", route.content_type)
                self.send_header("Content-Length", str(len(route.body)))
                for name, value in route.headers:
                    self.send_header(name, value)
                self.end_headers()
                if self.command != "HEAD":
                    try:
                        self.wfile.write(route.body)
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = _serve

        self.server = ThreadingHTTPServer((host, 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.1,), daemon=True)
        self.thread.start()
        self.base = f"http://{host}:{self.server.server_address[1]}"

    def add(self, path: str, body: str | bytes, **kwargs: Any) -> str:
        data = body.encode() if isinstance(body, str) else body
        self.routes[path] = Route(data, **kwargs)
        return self.base + path

    def posts(self, path: str | None = None) -> list[Hit]:
        return [h for h in self.hits if h.method == "POST" and (path is None or h.path.split("?")[0] == path)]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def bindable(address: str) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind((address, 0))
        except OSError:
            return False
    return True


def chromium_installed() -> bool:
    """Whether Playwright's headless shell is on disk (no launch: fixtures run inside a loop)."""

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    result: list[bool] = []

    def probe() -> None:
        try:
            with sync_playwright() as p:
                result.append(Path(p.chromium.executable_path).exists())
        except Exception:
            result.append(False)

    thread = threading.Thread(target=probe)  # sync Playwright refuses a running loop
    thread.start()
    thread.join()
    return bool(result and result[0])


# The pinning proxy refuses private addresses unless the person opened them: tests open loopback.
LOOPBACK = ("127.0.0.0/8",)


class AllowAll:
    """A test gate for pages whose writes are the point of the test."""

    def expect(self, intent_id: str, requests: Any) -> None:
        pass

    def clear(self, intent_id: str) -> None:
        pass

    def check(self, request: Any) -> Any:
        return GateDecision(True)


def find(snapshot: Any, name: str, role: str | None = None, row: str | None = None) -> Any:
    """The one snapshot element with this name (and role, row)."""

    found = [e for e in snapshot.elements if e.descriptor.name == name
             and (role is None or e.descriptor.role == role) and (row is None or e.descriptor.row_key == row)]
    assert len(found) == 1, f"{name!r}: {[e.descriptor for e in found] or [e.descriptor.name for e in snapshot.elements]}"
    return found[0]


def wanted(role: str, name: str | None = None, **kwargs: Any) -> ElementDescriptor:
    return ElementDescriptor(role=role, name=name, **kwargs)
