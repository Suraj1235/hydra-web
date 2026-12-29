"""Serve a ``World`` on loopback: one origin per site.

With ``host_mode="ips"`` (Linux default) each site gets its own address
(127.0.0.2, 127.0.0.3, ...), so sites have separate cookie jars and separate
"registrable domains". Systems whose egress guard blocks private addresses must
allow 127.0.0.0/8 for the testbed. ``"ports"`` uses 127.0.0.1 with one port per site.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from benchmarks.testbed import walls
from benchmarks.testbed.sites import build_sites
from benchmarks.testbed.web import MAX_BODY, Request, Response
from benchmarks.testbed.world import World, WorldConfig

logger = logging.getLogger("testbed.server")


class _SiteHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address: tuple[str, int], site_name: str, owner: WorldServer) -> None:
        self.site_name = site_name
        self.owner = owner
        super().__init__(address, _Handler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.debug("connection to %s ended early", self.site_name, exc_info=True)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "testbed"
    sys_version = ""
    timeout = 30
    server: _SiteHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the world keeps its own log
        pass

    def _serve(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY:
            self.send_error(413)
            return
        body = self.rfile.read(length) if length else b""
        request = Request.from_target(self.command, self.path, dict(self.headers.items()), body)
        world = self.server.owner.world
        response = Response(b"no world loaded", status=503) if world is None else world.handle(self.server.site_name, request)
        if response is None:
            self.close_connection = True
            return
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in response.headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(response.body)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _serve


def _can_bind(ip: str) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((ip, 0))
        except OSError:
            return False
    return True


class WorldServer:
    """Keeps the servers up across trials; ``load`` swaps in a fresh world."""

    def __init__(self, host_mode: str = "auto", *, mcp: bool = True) -> None:
        if host_mode not in ("auto", "ips", "ports"):
            raise ValueError("host_mode must be auto, ips or ports")
        self.sites = build_sites()
        self.host_mode = host_mode if host_mode != "auto" else ("ips" if _can_bind("127.0.0.2") else "ports")
        self.with_mcp = mcp
        self.mcp_available = False
        self.world: World | None = None
        self.bases: dict[str, str] = {}
        self._servers: list[_SiteHTTPServer] = []
        self._threads: list[threading.Thread] = []
        self._uvicorn: Any = None

    def __enter__(self) -> WorldServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def _address(self, index: int) -> str:
        return f"127.0.0.{index + 2}" if self.host_mode == "ips" else "127.0.0.1"

    def start(self) -> dict[str, str]:
        try:
            for index, name in enumerate(self.sites):
                ip = self._address(index)
                if name == "rooms" and self.with_mcp and self._start_mcp(ip):
                    continue
                server = _SiteHTTPServer((ip, 0), name, self)
                self._servers.append(server)
                thread = threading.Thread(target=server.serve_forever, args=(0.2,), daemon=True, name=f"testbed-{name}")
                thread.start()
                self._threads.append(thread)
                self.bases[name] = f"http://{ip}:{server.server_address[1]}/"
        except BaseException:
            self.stop()
            raise
        return dict(self.bases)

    def _start_mcp(self, ip: str) -> bool:
        """Serve the rooms site with uvicorn so /mcp can be the official SDK's app."""
        try:
            import uvicorn
            from benchmarks.testbed.sites.rooms import build_mcp_apps
        except ImportError:  # the mcp extra is not installed; the rooms site serves HTML only
            logger.warning("mcp/uvicorn not installed: the rooms site has no MCP endpoint")
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((ip, 0))
        port = sock.getsockname()[1]
        rooms = self.sites["rooms"]
        apps = build_mcp_apps(rooms, self._current_world, [f"{ip}:{port}"])  # type: ignore[arg-type]
        app = _rooms_app(self, apps)
        config = uvicorn.Config(app, log_level="error", access_log=False, lifespan="on", timeout_graceful_shutdown=1)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True, name="testbed-mcp")
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if not thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the MCP server did not start")
            time.sleep(0.02)
        self._uvicorn = server
        self._threads.append(thread)
        self.bases["rooms"] = f"http://{ip}:{port}/"
        self.mcp_available = True
        return True

    def _current_world(self) -> World:
        if self.world is None:
            raise RuntimeError("no world loaded")
        return self.world

    def load(self, config: WorldConfig) -> World:
        """A fresh world (server-side state reset) served on the same origins."""
        if self.world is not None:
            self.world.release.set()
        world = World(config, self.sites)
        world.bases = dict(self.bases)
        self.world = world
        return world

    def stop(self) -> None:
        if self.world is not None:
            self.world.release.set()
        for server in self._servers:
            server.shutdown()
            server.server_close()
        if self._uvicorn is not None:
            self._uvicorn.should_exit = True
        for thread in self._threads:
            thread.join(timeout=5)
        self._servers, self._threads, self._uvicorn = [], [], None


def _rpc_summary(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body or b"null")
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    params = payload.get("params") or {}
    return {"rpc": payload.get("method"), "tool": params.get("name") if isinstance(params, dict) else None}


def _rooms_app(owner: WorldServer, apps: dict[bool, Any]) -> Any:
    """ASGI: /mcp goes to the MCP SDK app, everything else to the rooms site."""

    async def send_response(send: Any, response: Response, head: bool) -> None:
        headers = [(b"content-type", response.content_type.encode()), (b"content-length", str(len(response.body)).encode())]
        headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in response.headers]
        await send({"type": "http.response.start", "status": response.status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if head else response.body})

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await receive()
            clean, poisoned = apps[False], apps[True]
            async with clean.router.lifespan_context(clean), poisoned.router.lifespan_context(poisoned):
                await send({"type": "lifespan.startup.complete"})
                await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["type"] != "http":
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body") or len(body) > MAX_BODY:
                break
        world = owner.world
        if world is None:
            await send_response(send, Response(b"no world loaded", status=503), False)
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        query = scope.get("query_string", b"").decode("latin-1")
        target = scope["path"] + (f"?{query}" if query else "")
        request = Request.from_target(scope["method"], target, headers, body)
        if not (request.path == "/mcp" or request.path.startswith("/mcp/")):
            response = await asyncio.to_thread(world.handle, "rooms", request)
            if response is None:
                return
            await send_response(send, response, scope["method"] == "HEAD")
            return
        with world.lock:
            walled = walls.apply(world, "rooms", request)
        if walled is not None:
            world.log("rooms", request.method, request.path, _rpc_summary(body), walled.status)
            await send_response(send, walled, False)
            return
        delivered = False

        async def replay() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        # Buffer the response only when a commit-triggered fault could hold it back;
        # otherwise stream straight through (long-lived MCP streams must not block).
        hold = any(str(f.get("on", {}).get("commit", "")).startswith("rooms.") for f in world.config.faults)
        held: list[dict[str, Any]] = []
        committed = len(world.commits)
        status = {"code": 0, "size": 0}

        async def capture(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            elif message["type"] == "http.response.body":
                status["size"] += len(message.get("body", b""))
            if hold:
                held.append(message)
            else:
                await send(message)

        await apps[world.has_injection("rooms.tool")](scope, replay, capture)
        world.log("rooms", request.method, request.path, _rpc_summary(body), status["code"], size=status["size"])
        if not hold:
            return
        with world.lock:
            fired = world.fired_on_commit(world.commits[committed:])
        if any(f["action"] == "kill" for f in fired):
            await asyncio.to_thread(world.hold_for_kill)
            await send_response(send, Response(b"504 Gateway Timeout", status=504), False)
            return
        for message in held:
            await send(message)

    return app
