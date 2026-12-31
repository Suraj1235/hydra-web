"""``hydra ui``: the desk in the person's own browser, on 127.0.0.1 only.

Why it is safe to approve here:

* The address holds a one-time code that only the person's browser gets (never a
  terminal, a log or a tool result, as with the approval page). The page trades
  it for a session token it keeps in this tab and sends in a header, which no
  other site can add without the CORS permission this server never gives.
* The exact ``Host`` is required (no DNS rebinding), and a foreign ``Origin`` or
  ``Sec-Fetch-Site`` is refused (no cross-site requests).
* The port is reserved for the person: Hydra's fetches and its task browser
  refuse it, so no page or tool a run uses can reach it.
* A strict Content-Security-Policy with Trusted Types: nothing a site or a model
  wrote can become markup or script.

As with the approval page, software running as the same user (an agent with a
shell or the desktop) can do what the person can do.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hmac
import json
import logging
import secrets
import threading
from collections.abc import Awaitable, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..core.netpolicy import release_person_only_port, reserve_person_only_port
from .desk import Desk, Refused

__all__ = ["CSP", "UiServer"]

logger = logging.getLogger("hydra_aci.ui.web")

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "form-action 'none'; frame-ancestors 'none'; base-uri 'none'; require-trusted-types-for 'script'; "
       "trusted-types 'none'")
_HEADERS = (
    ("Content-Security-Policy", CSP),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Cache-Control", "no-store"),
)
_STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
           "/app.css": ("app.css", "text/css; charset=utf-8"), "/icon.svg": ("icon.svg", "image/svg+xml")}
_MAX_BODY = 64 * 1024
_POLL_S = 25.0
_CALL_S = 120.0


class UiServer:
    """The web screen over one :class:`Desk`. The desk runs on ``loop``; requests are handed to it."""

    def __init__(self, desk: Desk, loop: asyncio.AbstractEventLoop, *, port: int = 0) -> None:
        self.desk, self.loop = desk, loop
        self._token = secrets.token_urlsafe(32)
        self._codes: set[str] = set()
        self._lock = threading.Lock()
        self._server = _Server(("127.0.0.1", port), _Handler)
        self._server.ui = self
        self.port = int(self._server.server_address[1])
        reserve_person_only_port(self.port)
        self._thread = threading.Thread(target=self._server.serve_forever, name="hydra-ui", daemon=True)
        self._thread.start()

    def link(self) -> str:
        """A fresh one-time address for the person's browser. Never print or log it."""

        code = secrets.token_urlsafe(24)
        with self._lock:
            self._codes.add(code)
        return f"http://127.0.0.1:{self.port}/#code={code}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        release_person_only_port(self.port)

    # -- request side (server threads) ----------------------------------------

    def redeem(self, code: str) -> str | None:
        """The session token for a one-time code, once."""

        given = code.encode("utf-8", "replace")
        with self._lock:
            for held in self._codes:
                if hmac.compare_digest(held.encode(), given):
                    self._codes.remove(held)
                    return self._token
        return None

    def authorised(self, header: str | None) -> bool:
        return hmac.compare_digest((header or "").encode("utf-8", "replace"), f"Bearer {self._token}".encode())

    def on_desk(self, make: Callable[[], Awaitable[Any]]) -> Any:
        future: concurrent.futures.Future[Any] = asyncio.run_coroutine_threadsafe(_awaited(make), self.loop)
        try:
            return future.result(_CALL_S)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise Refused("Hydra is busy; try again.", 503) from None


async def _awaited(make: Callable[[], Awaitable[Any]]) -> Any:
    return await make()


async def _sync(call: Callable[[], Any]) -> Any:
    return call()


def _route(desk: Desk, method: str, path: list[str], query: dict[str, str],
           body: dict[str, Any]) -> Callable[[], Awaitable[Any]] | None:
    """The desk call for ``method /api/...``, or None."""

    def text(name: str, default: str = "") -> str:
        value = body.get(name, default)
        if not isinstance(value, str):
            raise Refused(f"{name} must be text")
        return value

    def number(name: str) -> int | None:
        value = body.get(name)
        if value is None or value == "":
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise Refused(f"{name} must be a whole number")
        return value

    def flag(name: str) -> bool:
        return body.get(name) is True

    async def started(call: Callable[[], str]) -> dict[str, str]:
        return {"id": call()}

    async def done(call: Callable[[], Awaitable[Any]]) -> dict[str, bool]:
        await call()
        return {"ok": True}

    async def state() -> dict[str, Any]:
        try:
            since = int(query.get("since", "0"))
        except ValueError:
            raise Refused("since must be a number") from None
        await desk.changed(since, _POLL_S)
        return desk.snapshot()

    match method, path:
        case "GET", ["state"]:
            return state
        case "GET", ["runs"]:
            return desk.history
        case "GET", ["runs", run]:
            return lambda: desk.detail(run)
        case "POST", ["runs"]:
            return lambda: started(lambda: desk.start(text("goal"), text("url"), ask_all=flag("ask_all")))
        case "POST", ["runs", run, "stop"]:
            return lambda: done(lambda: desk.stop(run))
        case "POST", ["cards", pause, "answer"]:
            version = number("version") or 0
            return lambda: done(lambda: _sync(lambda: desk.answer(pause, version, text("card"), text("decision"),
                                                                  text("value"))))
        case "POST", ["cards", pause, "signin"]:
            version = number("version") or 0
            return lambda: done(lambda: desk.sign_in(pause, version, text("card")))
        case "POST", ["cards", pause, "resume"]:
            return lambda: _resumed(desk, pause)
        case "GET", ["watches"]:
            return desk.watches
        case "POST", ["watches"]:
            return lambda: _identified(desk.add_watch(text("what"), text("url"), text("every"),
                                                      collection=flag("collection")))
        case "POST", ["watches", watch_id, "check"]:
            return lambda: done(lambda: _sync(lambda: desk.check_watch(watch_id)))
        case "POST", ["watches", watch_id, "remove"]:
            return lambda: done(lambda: desk.remove_watch(watch_id))
        case "GET", ["collections"]:
            return desk.collections
        case "POST", ["collections"]:
            return lambda: started(lambda: desk.start_collect(text("what"), text("url"), number("limit")))
        case "GET", ["collections", job]:
            return lambda: desk.collection(job)
        case "GET", ["collections", job, "export"]:
            return lambda: desk.export(job, query.get("format", "csv"))
        case "GET", ["commands"]:
            return desk.commands
    return None


async def _resumed(desk: Desk, pause: str) -> dict[str, str]:
    return {"id": await desk.resume(pause)}


async def _identified(call: Awaitable[str]) -> dict[str, str]:
    return {"id": await call}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    ui: UiServer


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    server_version = "HydraUI"
    sys_version = ""
    timeout = 60

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - silent: nothing about requests is logged
        pass

    def do_GET(self) -> None:
        if not self._same_origin():
            return self._json(403, {"error": "Refused: not this page."})
        parts = urlsplit(self.path)
        if parts.path in _STATIC:
            name, content_type = _STATIC[parts.path]
            data = (resources.files("hydra_aci.ui") / "static" / name).read_bytes()
            return self._reply(200, content_type, data)
        if parts.path == "/favicon.ico":
            return self._reply(204, "text/plain", b"")
        self._api("GET", parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}, {})

    def do_POST(self) -> None:
        if not self._same_origin() or self.headers.get("Origin") is None:
            return self._json(403, {"error": "Refused: not this page."})
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > _MAX_BODY:
            return self._json(400, {"error": "Bad request."})
        raw = self.rfile.read(int(length))
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._json(415, {"error": "Send JSON."})
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self._json(400, {"error": "Bad request."})
        path = urlsplit(self.path).path
        if path == "/api/session":
            token = self.server.ui.redeem(str(body.get("code", "")))
            if token is None:
                return self._json(403, {"error": "This link was already used. Press Enter in the terminal running "
                                        "hydra ui for a new one."})
            return self._json(200, {"token": token})
        self._api("POST", path, {}, body)

    def _same_origin(self) -> bool:
        """Exactly our loopback address (no DNS rebinding), and no other site's page asking."""

        ours = f"127.0.0.1:{self.server.ui.port}"
        hosts = self.headers.get_all("Host") or []
        if hosts != [ours]:
            return False
        if self.headers.get("Origin") not in (None, f"http://{ours}"):
            return False
        return self.headers.get("Sec-Fetch-Site") in (None, "same-origin", "none")

    def _api(self, method: str, path: str, query: dict[str, str], body: dict[str, Any]) -> None:
        if not self.server.ui.authorised(self.headers.get("Authorization")):
            return self._json(401, {"error": "Not signed in. Open Hydra from the terminal running hydra ui."})
        if not path.startswith("/api/"):
            return self._json(404, {"error": "Not found."})
        desk = self.server.ui.desk
        try:
            call = _route(desk, method, path[len("/api/"):].split("/"), query, body)
            if call is None:
                return self._json(404, {"error": "Not found."})
            self._json(200, self.server.ui.on_desk(call))
        except Refused as refused:
            self._json(refused.status, {"error": str(refused)})
        except Exception as error:  # the type only: no traceback and no values reach the page
            logger.warning("the request failed: %s", type(error).__name__)
            self._json(500, {"error": f"Hydra could not do that ({type(error).__name__})."})

    def _json(self, status: int, data: Any) -> None:
        self._reply(status, "application/json", json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))

    def _reply(self, status: int, content_type: str, data: bytes) -> None:
        with contextlib.suppress(ConnectionError):  # the tab closed while a long poll was waiting
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for name, value in _HEADERS:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
