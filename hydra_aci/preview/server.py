"""Loopback-only HTTP/WebSocket transport for human browser handoff."""

from __future__ import annotations

import base64
import inspect
import ipaddress
import json
from http import HTTPStatus
from http.cookies import SimpleCookie
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, quote, urlsplit

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

from .contracts import PreviewFrame, PreviewInputEvent, PreviewLease
from .leases import PreviewLeaseManager
from .ui import render_loopback_ui


InputHandler = Callable[[PreviewLease, PreviewInputEvent], Awaitable[None] | None]
FrameProvider = Callable[[PreviewLease], Awaitable[PreviewFrame | None] | PreviewFrame | None]


class PreviewServer:
    def __init__(
        self,
        *,
        lease_manager: PreviewLeaseManager | None = None,
        input_handler: InputHandler | None = None,
        frame_provider: FrameProvider | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
        allowed_origins: tuple[str, ...] = ("null",),
        max_message_bytes: int = 16_384,
        max_frame_bytes: int = 2_000_000,
    ) -> None:
        try:
            address = ipaddress.ip_address(host)
        except ValueError as exc:
            raise ValueError("Preview server must bind to a numeric loopback address") from exc
        if not address.is_loopback:
            raise ValueError("Preview server must bind to loopback")
        self.lease_manager = lease_manager or PreviewLeaseManager()
        self.input_handler = input_handler
        self.frame_provider = frame_provider
        self.host = host
        self.port = int(port)
        self.allowed_origins = frozenset(allowed_origins)
        self.max_message_bytes = max_message_bytes
        self.max_frame_bytes = max_frame_bytes
        self._server: Server | None = None

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await serve(
            self._handle_socket,
            self.host,
            self.port,
            process_request=self._process_request,
            compression=None,
            max_size=self.max_message_bytes,
            max_queue=8,
            ping_interval=20,
            ping_timeout=20,
            server_header="Hydra-Preview",
        )
        sockets = self._server.sockets
        if not sockets:
            await self.stop()
            raise RuntimeError("Preview server started without a listening socket")
        self.port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.close()
        await server.wait_closed()

    def http_url(self, path: str, *, token: str | None = None) -> str:
        suffix = f"?token={quote(token, safe='')}" if token is not None else ""
        return f"http://{self.host}:{self.port}{path}{suffix}"

    def websocket_url(self, lease_id: str, bearer_token: str) -> str:
        return (
            f"ws://{self.host}:{self.port}/ws/{quote(lease_id, safe='')}"
            f"?token={quote(bearer_token, safe='')}"
        )

    async def _process_request(
        self,
        _connection: ServerConnection,
        request: Request,
    ) -> Response | None:
        host = request.headers.get("Host", "")
        if host not in {f"{self.host}:{self.port}", f"localhost:{self.port}"}:
            return self._response(HTTPStatus.FORBIDDEN, b"Forbidden")

        parsed = urlsplit(request.path)
        lease_id = self._lease_id(parsed.path)
        if lease_id is None:
            return self._response(HTTPStatus.NOT_FOUND, b"Not found")
        origin = request.headers.get("Origin")
        if origin not in (None, *self.allowed_origins, self._local_origin()):
            return self._response(HTTPStatus.FORBIDDEN, b"Forbidden")

        if parsed.path.startswith("/handoff/"):
            try:
                lease = self.lease_manager.authorize_loopback_handoff(lease_id)
            except PermissionError:
                return self._response(HTTPStatus.NOT_FOUND, b"Not found")
            except (TimeoutError, RuntimeError):
                return self._response(HTTPStatus.GONE, b"Preview closed")
            body = render_loopback_ui().encode("utf-8")
            return self._response(
                HTTPStatus.OK,
                body,
                content_type="text/html; charset=utf-8",
                extra_headers=[
                    (
                        "Set-Cookie",
                        f"hydra_preview={lease.bearer_token}; HttpOnly; SameSite=Strict; Path=/",
                    )
                ],
            )

        token = parse_qs(parsed.query).get("token", [""])[0] or self._cookie_token(request)
        try:
            self.lease_manager.verify(lease_id, token)
        except PermissionError:
            return self._response(HTTPStatus.UNAUTHORIZED, b"Unauthorized")
        except (TimeoutError, RuntimeError):
            return self._response(HTTPStatus.GONE, b"Preview closed")

        if request.headers.get("Upgrade", "").lower() == "websocket":
            return None
        if not parsed.path.startswith("/preview/"):
            return self._response(HTTPStatus.NOT_FOUND, b"Not found")
        body = render_loopback_ui().encode("utf-8")
        return self._response(
            HTTPStatus.OK,
            body,
            content_type="text/html; charset=utf-8",
        )

    async def _handle_socket(self, connection: ServerConnection) -> None:
        request = connection.request
        if request is None:
            await connection.close(code=1008, reason="Missing request")
            return
        parsed = urlsplit(request.path)
        lease_id = self._lease_id(parsed.path)
        token = parse_qs(parsed.query).get("token", [""])[0] or self._cookie_token(request)
        if lease_id is None:
            await connection.close(code=1008, reason="Invalid preview")
            return
        lease = self.lease_manager.mark_active(lease_id, token)
        await connection.send(json.dumps({"type": "ready", "state": "open"}))
        async for raw in connection:
            if not isinstance(raw, str):
                await connection.send(json.dumps({"type": "error", "code": "text_required"}))
                continue
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                await connection.send(json.dumps({"type": "error", "code": "invalid_json"}))
                continue
            if not isinstance(payload, dict):
                await connection.send(json.dumps({"type": "error", "code": "invalid_message"}))
                continue
            message_type = payload.get("type")
            if message_type == "input":
                try:
                    event_payload = payload.get("event")
                    if not isinstance(event_payload, dict):
                        raise ValueError("Input event must be an object")
                    event = PreviewInputEvent.from_untrusted(event_payload)
                    await self._call(self.input_handler, lease, event)
                except ValueError:
                    await connection.send(json.dumps({"type": "error", "code": "invalid_input"}))
                    continue
                await connection.send(json.dumps({"type": "ack", "sequence": event.sequence}))
                continue
            if message_type == "frame_request":
                frame = await self._call(self.frame_provider, lease)
                if frame is None:
                    await connection.send(json.dumps({"type": "frame_pending"}))
                    continue
                if not isinstance(frame, PreviewFrame) or len(frame.data) > self.max_frame_bytes:
                    await connection.send(json.dumps({"type": "error", "code": "frame_unavailable"}))
                    continue
                await connection.send(
                    json.dumps(
                        {
                            "type": "frame",
                            "sequence": frame.sequence,
                            "media_type": frame.media_type,
                            "width": frame.width,
                            "height": frame.height,
                            "data": base64.b64encode(frame.data).decode("ascii"),
                        }
                    )
                )
                continue
            await connection.send(json.dumps({"type": "error", "code": "unknown_message"}))

    async def _call(self, callback: Any, *args: Any) -> Any:
        if callback is None:
            return None
        result = callback(*args)
        return await result if inspect.isawaitable(result) else result

    def _response(
        self,
        status: HTTPStatus,
        body: bytes,
        *,
        content_type: str = "text/plain; charset=utf-8",
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> Response:
        header_items = [
                ("Content-Type", content_type),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("Pragma", "no-cache"),
                ("Referrer-Policy", "no-referrer"),
                ("X-Content-Type-Options", "nosniff"),
                ("X-Frame-Options", "SAMEORIGIN"),
                (
                    "Content-Security-Policy",
                    "default-src 'none'; script-src 'unsafe-inline'; "
                    "style-src 'unsafe-inline'; img-src data:; "
                    f"connect-src ws://{self.host}:{self.port}; frame-ancestors 'self'",
                ),
            ]
        header_items.extend(extra_headers or [])
        headers = Headers(header_items)
        return Response(status.value, status.phrase, headers, body)

    @staticmethod
    def _lease_id(path: str) -> str | None:
        for prefix in ("/preview/", "/handoff/", "/ws/"):
            if path.startswith(prefix):
                lease_id = path[len(prefix) :].strip("/")
                if len(lease_id) == 32 and lease_id.isalnum():
                    return lease_id
        return None

    def _local_origin(self) -> str:
        return f"http://{self.host}:{self.port}"

    @staticmethod
    def _cookie_token(request: Request) -> str:
        cookie = SimpleCookie()
        cookie.load(request.headers.get("Cookie", ""))
        morsel = cookie.get("hydra_preview")
        return morsel.value if morsel is not None else ""
