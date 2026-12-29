"""HTTP MCP transport for Project Hydra.

This module is intentionally a transport shim over
``hydra_aci.mcp_engine.RealtimeMCPEngine``.  It handles HTTP framing, per-client
``Mcp-Session-Id`` routing, a server-owned async loop runner, request admission,
and response encoding; each engine remains the owner of its MCP lifecycle, Hydra
session, tools, request progress, in-flight cancellation, and list-change
notifications.

Admission (DNS rebinding and local web pages are the threats):

* ``Host`` must be exactly one of the server's own names with its port
  (127.0.0.1, localhost, [::1], the bound address) or an ``--allow-host`` value.
* ``Origin``, when sent, must be exactly one of those names over http, or an
  ``--allow-origin`` value.
* With a bearer token configured, every request needs it, loopback included.
  Only a CORS preflight, which browsers never send credentials with, is exempt.
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import sys
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION, is_supported_protocol_version
from hydra_aci.mcp_engine import RealtimeMCPEngine

logger = logging.getLogger("hydra_aci.mcp_http_server")

DEFAULT_MCP_HTTP_PATH = "/mcp"
MCP_SESSION_ID_HEADER = "Mcp-Session-Id"
MCP_PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
MAX_REQUEST_BYTES = 4 * 1024 * 1024

# Config-driven bearer/shared-secret gate for authenticated Streamable HTTP.
# When unset (the default) only the Host and Origin checks apply. When set,
# every caller must present ``Authorization: Bearer <token>``.
MCP_HTTP_TOKEN_ENV_VAR = "HYDRA_MCP_HTTP_TOKEN"


class MCPHTTPLoopRunner:
    """Own the async event loop used by HTTP MCP session runtimes."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._closed = False
        self._started = False
        self._thread = threading.Thread(
            target=self._run_loop,
            name="hydra-mcp-http-loop",
            daemon=True,
        )

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread.start()
        self._ready.wait(timeout=5)

    def run(self, coro: Any) -> Any:
        self.start()
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()

    def stream(self, async_iterator: Any) -> Iterable[Any]:
        self.start()
        exhausted = False
        try:
            while True:
                has_item, item = self.run(_next_async_item(async_iterator))
                if not has_item:
                    exhausted = True
                    break
                yield item
        finally:
            if not exhausted:
                closer = getattr(async_iterator, "aclose", None)
                if closer is not None:
                    self.run(closer())

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._started:
            self._loop.close()
            return
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5)
        self._loop.close()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()


class MCPHTTPRuntime:
    """Run the async MCP engine on one loop shared by all HTTP requests."""

    def __init__(
        self,
        engine: Optional[Any] = None,
        *,
        loop_runner: Optional[MCPHTTPLoopRunner] = None,
    ) -> None:
        self.engine = engine or RealtimeMCPEngine()
        self._loop_runner = loop_runner or MCPHTTPLoopRunner()
        self._owns_loop_runner = loop_runner is None
        self._closed = False

    def start(self) -> None:
        self._loop_runner.start()

    def process_request(self, request: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self._run_coroutine(self.engine.process_request(request))

    def process_request_stream(self, request: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
        streamer = getattr(self.engine, "process_request_stream", None)
        if streamer is None:
            yield from self.process_request(request)
            return
        yield from self._loop_runner.stream(streamer(request))

    def poll_tool_catalog_events(self, after_revision: int = 0) -> List[Any]:
        poller = getattr(self.engine, "poll_tool_catalog_events", None)
        if poller is None:
            return []
        return list(poller(after_revision=after_revision))

    @property
    def protocol_version(self) -> str:
        value = getattr(self.engine, "protocol_version", None)
        return value if isinstance(value, str) else MCP_PROTOCOL_VERSION

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            shutdown = getattr(self.engine, "shutdown", None)
            if shutdown is not None:
                self._run_coroutine(shutdown())
        finally:
            if self._owns_loop_runner:
                self._loop_runner.shutdown()

    def _run_coroutine(self, coro: Any) -> Any:
        return self._loop_runner.run(coro)


class HydraMCPHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server that delegates MCP behavior to engine runtimes."""

    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        *,
        engine: Optional[Any] = None,
        engine_factory: Optional[Callable[[], Any]] = None,
        path: str = DEFAULT_MCP_HTTP_PATH,
        allowed_origins: Optional[Iterable[str]] = None,
        http_token: Optional[str] = None,
        allowed_hosts: Optional[Iterable[str]] = None,
    ) -> None:
        if engine is not None and engine_factory is not None:
            raise ValueError("Pass either engine or engine_factory, not both.")

        super().__init__(server_address, handler_class)
        self.endpoint_path = _normalize_path(path)
        own_hosts = _own_hosts(str(server_address[0]), self.server_port)
        self.allowed_hosts = own_hosts | {host.lower() for host in (allowed_hosts or [])}
        self.allowed_origins = {f"http://{host}" for host in own_hosts} | {
            origin.rstrip("/").lower() for origin in (allowed_origins or [])
        }
        # Explicit constructor arg takes precedence; otherwise read the
        # ``HYDRA_MCP_HTTP_TOKEN`` env var fresh on every request check (see
        # ``MCPHTTPHandler._request_authenticated``) so it can be toggled at
        # runtime (e.g. in tests via monkeypatch).
        self.http_token = http_token
        self.engine_factory = engine_factory or RealtimeMCPEngine
        self._loop_runner = MCPHTTPLoopRunner()
        self._loop_runner.start()
        self._runtime_lock = threading.Lock()
        self._session_runtimes: Dict[str, MCPHTTPRuntime] = {}
        self._legacy_runtime: Optional[MCPHTTPRuntime] = None

        self.runtime: Optional[MCPHTTPRuntime]
        if engine is not None:
            self.runtime = MCPHTTPRuntime(engine, loop_runner=self._loop_runner)
            self.runtime.start()
        else:
            self.runtime = None

    def runtime_for_request(
        self,
        session_id: Optional[str],
        payload: Any,
    ) -> Tuple[Optional[str], Optional[MCPHTTPRuntime]]:
        """Return the MCP runtime for a request and the session id to echo."""
        if self.runtime is not None:
            return None, self.runtime

        if session_id:
            with self._runtime_lock:
                runtime = self._session_runtimes.get(session_id)
            return (session_id, runtime) if runtime is not None else (None, None)

        if _payload_contains_initialize(payload):
            return self._create_session_runtime()

        return None, self._get_legacy_runtime()

    def delete_session(self, session_id: str) -> bool:
        """Close and forget an MCP HTTP session runtime."""
        if self.runtime is not None:
            return False

        with self._runtime_lock:
            runtime = self._session_runtimes.pop(session_id, None)
        if runtime is None:
            return False
        runtime.shutdown()
        return True

    def runtime_for_session_id(self, session_id: str) -> Optional[MCPHTTPRuntime]:
        if self.runtime is not None:
            return self.runtime
        with self._runtime_lock:
            return self._session_runtimes.get(session_id)

    def server_close(self) -> None:
        runtimes: List[MCPHTTPRuntime] = []
        try:
            with self._runtime_lock:
                if self.runtime is not None:
                    runtimes.append(self.runtime)
                if self._legacy_runtime is not None:
                    runtimes.append(self._legacy_runtime)
                runtimes.extend(self._session_runtimes.values())
                self._session_runtimes.clear()
                self._legacy_runtime = None
            seen = set()
            try:
                for runtime in runtimes:
                    if id(runtime) in seen:
                        continue
                    seen.add(id(runtime))
                    runtime.shutdown()
            finally:
                self._loop_runner.shutdown()
        finally:
            super().server_close()

    def _create_session_runtime(self) -> Tuple[str, MCPHTTPRuntime]:
        runtime = MCPHTTPRuntime(
            self.engine_factory(),
            loop_runner=self._loop_runner,
        )
        runtime.start()
        session_id = str(uuid.uuid4())
        with self._runtime_lock:
            self._session_runtimes[session_id] = runtime
        return session_id, runtime

    def _get_legacy_runtime(self) -> MCPHTTPRuntime:
        with self._runtime_lock:
            if self._legacy_runtime is None:
                self._legacy_runtime = MCPHTTPRuntime(
                    self.engine_factory(),
                    loop_runner=self._loop_runner,
                )
                self._legacy_runtime.start()
            return self._legacy_runtime


class MCPHTTPHandler(BaseHTTPRequestHandler):
    server: HydraMCPHTTPServer
    _current_runtime: MCPHTTPRuntime
    _response_session_id: Optional[str]

    def do_POST(self) -> None:
        if not self._is_endpoint_path():
            self._reject_early(HTTPStatus.NOT_FOUND)
            return
        if not self._host_allowed():
            self._reject_early(HTTPStatus.FORBIDDEN, "Host is not allowed")
            return
        if not self._origin_allowed():
            self._reject_early(HTTPStatus.FORBIDDEN, "Origin is not allowed")
            return
        if not self._request_authenticated():
            self._reject_early(HTTPStatus.UNAUTHORIZED, "Authentication required")
            return
        if not _accepts(self.headers.get("Accept"), "application/json") and not _accepts(
            self.headers.get("Accept"),
            "text/event-stream",
        ):
            self._reject_early(HTTPStatus.NOT_ACCEPTABLE, "Accept application/json or text/event-stream")
            return

        body = self._read_body()
        if body is None:
            return

        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            self._write_json(
                _error_response(None, -32700, f"Parse error: {exc}"),
                status=HTTPStatus.OK,
            )
            return

        request_session_id = self.headers.get(MCP_SESSION_ID_HEADER)
        response_session_id, runtime = self.server.runtime_for_request(
            request_session_id,
            payload,
        )
        if runtime is None:
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown MCP session")
            return
        if not self._protocol_version_allowed(runtime):
            return

        self._current_runtime = runtime
        self._response_session_id = response_session_id
        if self._should_stream_response(payload):
            self._write_sse_stream(payload)
            return

        messages = self._process_payload(payload)
        if not messages:
            self._write_empty(status=HTTPStatus.ACCEPTED)
            return

        if len(messages) > 1 and _accepts(self.headers.get("Accept"), "text/event-stream"):
            self._write_sse(messages)
            return

        self._write_json(messages[0] if len(messages) == 1 else messages)

    def do_OPTIONS(self) -> None:
        if not self._is_endpoint_path():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self._host_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "Host is not allowed")
            return
        if not self._origin_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "Origin is not allowed")
            return
        preflight = self.headers.get("Origin") and self.headers.get("Access-Control-Request-Method")
        if not preflight and not self._request_authenticated():
            self.send_error(HTTPStatus.UNAUTHORIZED, "Authentication required")
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "POST, OPTIONS, DELETE")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS, DELETE")
        self.send_header(
            "Access-Control-Allow-Headers",
            "authorization, content-type, accept, mcp-session-id, mcp-protocol-version, last-event-id",
        )
        self._write_origin_headers()
        self.end_headers()

    def do_GET(self) -> None:
        if not self._is_endpoint_path():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self._host_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "Host is not allowed")
            return
        if not self._origin_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "Origin is not allowed")
            return
        if not self._request_authenticated():
            self.send_error(HTTPStatus.UNAUTHORIZED, "Authentication required")
            return
        if not _accepts(self.headers.get("Accept"), "text/event-stream"):
            self.send_error(HTTPStatus.NOT_ACCEPTABLE, "Accept text/event-stream")
            return

        session_id = self.headers.get(MCP_SESSION_ID_HEADER)
        if not session_id:
            self.send_error(HTTPStatus.BAD_REQUEST, "Mcp-Session-Id header required")
            return

        runtime = self.server.runtime_for_session_id(session_id)
        if runtime is None:
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown MCP session")
            return
        if not self._protocol_version_allowed(runtime):
            return

        events = runtime.poll_tool_catalog_events(
            after_revision=_parse_catalog_event_id(
                self.headers.get("Last-Event-ID")
            )
        )
        messages: List[Tuple[Optional[str], Dict[str, Any]]] = [
            (
                f"catalog:{getattr(event, 'revision', 0)}",
                {
                    "jsonrpc": "2.0",
                    "method": getattr(
                        event,
                        "method",
                        "notifications/tools/list_changed",
                    ),
                },
            )
            for event in events
        ]
        self._response_session_id = session_id
        self._write_sse_messages(messages)

    def do_DELETE(self) -> None:
        if not self._is_endpoint_path():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self._host_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "Host is not allowed")
            return
        if not self._origin_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "Origin is not allowed")
            return
        if not self._request_authenticated():
            self.send_error(HTTPStatus.UNAUTHORIZED, "Authentication required")
            return

        session_id = self.headers.get(MCP_SESSION_ID_HEADER)
        if not session_id:
            self.send_error(HTTPStatus.BAD_REQUEST, "Mcp-Session-Id header required")
            return
        if not self.server.delete_session(session_id):
            self.send_error(HTTPStatus.NOT_FOUND, "Unknown MCP session")
            return
        self._response_session_id = None
        self._write_empty(status=HTTPStatus.ACCEPTED)

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("MCP HTTP %s - %s", self.address_string(), format % args)

    def _process_payload(self, payload: Any) -> List[Dict[str, Any]]:
        if isinstance(payload, list):
            if not payload:
                return [_error_response(None, -32600, "Invalid Request")]
            messages: List[Dict[str, Any]] = []
            for item in payload:
                messages.extend(self._process_single_payload(item))
            return messages
        return self._process_single_payload(payload)

    def _process_single_payload(self, payload: Any) -> List[Dict[str, Any]]:
        if _is_client_response(payload):
            return []
        if not isinstance(payload, dict):
            return [_error_response(None, -32600, "Invalid Request")]
        return self._current_runtime.process_request(payload)

    def _should_stream_response(self, payload: Any) -> bool:
        accept = self.headers.get("Accept")
        if _accepts(accept, "application/json"):
            return False
        if not _accepts(accept, "text/event-stream"):
            return False
        if not isinstance(payload, dict) or _is_client_response(payload):
            return False
        return "id" in payload

    def _protocol_version_allowed(self, runtime: MCPHTTPRuntime) -> bool:
        version = self.headers.get(MCP_PROTOCOL_VERSION_HEADER)
        if not version:
            return True
        if not is_supported_protocol_version(version):
            self.send_error(HTTPStatus.BAD_REQUEST, "Unsupported MCP protocol version")
            return False
        self._request_protocol_version = version
        return True

    def _drain_request_body(self) -> None:
        """Consume any pending request body before an early error response.

        A request rejected *before* its body is read (bad origin, failed
        auth, unacceptable ``Accept``) leaves the client mid-upload. If the
        handler sends the status and lets the connection close while the
        client is still writing, the OS resets the socket and the client sees
        a connection abort (``WinError 10053`` on Windows) instead of the
        status line. Draining the declared ``Content-Length`` first lets the
        client read its 401/403/406 cleanly.
        """
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return
        try:
            remaining = int(raw_length)
        except (TypeError, ValueError):
            return
        remaining = min(remaining, MAX_REQUEST_BYTES)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            remaining -= len(chunk)

    def _reject_early(self, status: HTTPStatus, message: Optional[str] = None) -> None:
        """Send an error for a request rejected before its body was read,
        draining the pending body first so the client reliably receives the
        status (see :meth:`_drain_request_body`)."""
        self._drain_request_body()
        if message is None:
            self.send_error(status)
        else:
            self.send_error(status, message)

    def _read_body(self) -> Optional[bytes]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            self.send_error(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
            return None
        try:
            length = int(raw_length)
        except ValueError:
            self.send_error(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
            return None
        if length < 0 or length > MAX_REQUEST_BYTES:
            self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body too large")
            return None
        return self.rfile.read(length)

    def _write_json(self, payload: Any, *, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._write_session_header()
        self._write_protocol_version_header()
        self._write_origin_headers()
        self.end_headers()
        self.wfile.write(body)

    def _write_sse(self, messages: List[Dict[str, Any]]) -> None:
        self._write_sse_messages([(None, message) for message in messages])

    def _write_sse_stream(self, payload: Dict[str, Any]) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self._write_session_header()
        self._write_protocol_version_header()
        self._write_origin_headers()
        self.end_headers()
        self.close_connection = True

        for message in self._current_runtime.process_request_stream(payload):
            self.wfile.write(_encode_sse_message(None, message))
            self.wfile.flush()

    def _write_sse_messages(
        self,
        messages: List[Tuple[Optional[str], Dict[str, Any]]],
    ) -> None:
        chunks = []
        for event_id, message in messages:
            chunks.append(_format_sse_message(event_id, message))
        body = "".join(chunks).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self._write_session_header()
        self._write_protocol_version_header()
        self._write_origin_headers()
        self.end_headers()
        self.wfile.write(body)

    def _write_empty(self, *, status: int) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self._write_session_header()
        self._write_protocol_version_header()
        self._write_origin_headers()
        self.end_headers()

    def _write_session_header(self) -> None:
        session_id = getattr(self, "_response_session_id", None)
        if session_id:
            self.send_header(MCP_SESSION_ID_HEADER, session_id)

    def _write_protocol_version_header(self) -> None:
        runtime = getattr(self, "_current_runtime", None)
        if runtime is not None:
            self.send_header(MCP_PROTOCOL_VERSION_HEADER, runtime.protocol_version)

    def _write_origin_headers(self) -> None:
        origin = self.headers.get("Origin")
        if origin and self._origin_allowed():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _host_allowed(self) -> bool:
        hosts = self.headers.get_all("Host") or []
        return len(hosts) == 1 and hosts[0].strip().lower() in self.server.allowed_hosts

    def _origin_allowed(self) -> bool:
        origins = self.headers.get_all("Origin") or []
        if not origins:
            return True  # not a browser; the Host and token checks still apply
        return len(origins) == 1 and origins[0].strip().lower() in self.server.allowed_origins

    def _request_authenticated(self) -> bool:
        """Authenticated Streamable HTTP gate.

        Without a configured token every request passes. With one
        (``HYDRA_MCP_HTTP_TOKEN`` or the ``http_token`` argument) every request
        must send ``Authorization: Bearer <token>``; a loopback address proves
        nothing, since any local process and any rebound web page has one.
        """
        token = self._configured_http_token()
        if not token:
            return True
        headers = getattr(self, "headers", None)
        auth_header = headers.get("Authorization") if headers is not None else None
        # Header bytes arrive latin-1 decoded; compare the raw bytes.
        return bool(auth_header) and hmac.compare_digest(
            str(auth_header).encode("latin-1", "replace"), f"Bearer {token}".encode("utf-8")
        )

    def _configured_http_token(self) -> Optional[str]:
        server = getattr(self, "server", None)
        token = getattr(server, "http_token", None) if server is not None else None
        if token:
            return token
        return os.environ.get(MCP_HTTP_TOKEN_ENV_VAR)

    def _is_endpoint_path(self) -> bool:
        return urlparse(self.path).path == self.server.endpoint_path


def create_mcp_http_server(
    server_address: Tuple[str, int],
    *,
    engine: Optional[Any] = None,
    engine_factory: Optional[Callable[[], Any]] = None,
    path: str = DEFAULT_MCP_HTTP_PATH,
    allowed_origins: Optional[Iterable[str]] = None,
    http_token: Optional[str] = None,
    allowed_hosts: Optional[Iterable[str]] = None,
) -> HydraMCPHTTPServer:
    """Create a Hydra MCP HTTP server without starting ``serve_forever``."""

    return HydraMCPHTTPServer(
        server_address,
        MCPHTTPHandler,
        engine=engine,
        engine_factory=engine_factory,
        path=path,
        allowed_origins=allowed_origins,
        http_token=http_token,
        allowed_hosts=allowed_hosts,
    )


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="Run Hydra MCP over local HTTP.")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind. Defaults to 127.0.0.1.")
    parser.add_argument("--port", type=int, default=8765, help="Port to bind. Defaults to 8765.")
    parser.add_argument("--path", default=DEFAULT_MCP_HTTP_PATH, help="HTTP MCP endpoint path.")
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="Additional exact browser Origin allowed to call this local server. Repeatable.",
    )
    parser.add_argument(
        "--allow-host",
        action="append",
        default=[],
        help=(
            "Additional exact Host header value (name:port) to accept, e.g. when "
            "clients reach the server by another name. Repeatable."
        ),
    )
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Grant Hydra advanced-capability authorization at server startup.",
    )
    parser.add_argument(
        "--http-token",
        default=None,
        help=(
            "Bearer token every request must present. Defaults to the "
            f"{MCP_HTTP_TOKEN_ENV_VAR} env var; unset means no authentication."
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    _configure_authorization(args.authorize)

    server = create_mcp_http_server(
        (args.host, args.port),
        path=args.path,
        allowed_origins=args.allow_origin,
        http_token=args.http_token,
        allowed_hosts=args.allow_host,
    )
    logger.info("Starting Hydra MCP HTTP server at http://%s:%s%s", args.host, server.server_port, server.endpoint_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Stopping Hydra MCP HTTP server")
    finally:
        server.server_close()


def _configure_authorization(authorize: bool) -> None:
    if authorize:
        from .authorization import ACCEPTANCE_TEXT, grant_authorization

        grant_authorization(True, note="mcp-http-config --authorize")
        logger.info("Hydra MCP HTTP: advanced-capability authorization granted at startup.")
        logger.info("Hydra MCP HTTP: authorized scope -> %s", ACCEPTANCE_TEXT)
    try:
        from .authorization import is_authorized

        logger.info(
            "Hydra MCP HTTP: advanced capabilities %s (set --authorize or "
            "HYDRA_AUTHORIZED_USE=1 to enable).",
            "ENABLED" if is_authorized() else "disabled (default)",
        )
    except Exception:
        pass


def _normalize_path(path: str) -> str:
    if not path:
        return DEFAULT_MCP_HTTP_PATH
    return path if path.startswith("/") else "/" + path


async def _next_async_item(async_iterator: Any) -> Tuple[bool, Any]:
    try:
        return True, await async_iterator.__anext__()
    except StopAsyncIteration:
        return False, None


def _accepts(accept_header: Optional[str], media_type: str) -> bool:
    if not accept_header:
        return True
    accepted = [part.split(";", 1)[0].strip().lower() for part in accept_header.split(",")]
    top_level = media_type.split("/", 1)[0] + "/*"
    return "*/*" in accepted or top_level in accepted or media_type.lower() in accepted


def _own_hosts(bind_host: str, port: int) -> set[str]:
    """The exact ``Host`` values that name this server."""
    names = {"127.0.0.1", "localhost", "[::1]"}
    if bind_host and bind_host not in {"0.0.0.0", "::"}:
        names.add(f"[{bind_host}]" if ":" in bind_host else bind_host.lower())
    hosts = {f"{name}:{port}" for name in names}
    if port == 80:
        hosts |= names
    return hosts


def _is_client_response(payload: Any) -> bool:
    return (
        isinstance(payload, dict)
        and "method" not in payload
        and ("result" in payload or "error" in payload)
    )


def _payload_contains_initialize(payload: Any) -> bool:
    if isinstance(payload, dict):
        return payload.get("method") == "initialize"
    if isinstance(payload, list):
        return any(
            isinstance(item, dict) and item.get("method") == "initialize"
            for item in payload
        )
    return False


def _parse_catalog_event_id(event_id: Optional[str]) -> int:
    if not event_id:
        return 0
    if event_id.startswith("catalog:"):
        _, _, value = event_id.partition(":")
    else:
        value = event_id
    try:
        revision = int(value)
    except ValueError:
        return 0
    return max(0, revision)


def _format_sse_message(event_id: Optional[str], message: Dict[str, Any]) -> str:
    chunks = []
    if event_id:
        chunks.append(f"id: {event_id}\n")
    chunks.append("event: message\n")
    chunks.append(
        f"data: {json.dumps(message, default=str, separators=(',', ':'))}\n\n"
    )
    return "".join(chunks)


def _encode_sse_message(event_id: Optional[str], message: Dict[str, Any]) -> bytes:
    return _format_sse_message(event_id, message).encode("utf-8")


def _error_response(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


if __name__ == "__main__":
    main()
