"""Connections pinned at the socket, and bounded response reading.

Why at the socket (report 05 §2.6): the first Hydra rewrote the URL to the
checked IP, so the client's pool and cookie jar filed two hosts behind one
address together (a cookie and a token crossed hosts, and the second host's
certificate went unchecked). Here the URL keeps its hostname, so TLS name checks,
pooling and cookies stay per origin, and only the TCP connect goes to a checked
address (the approach of the httpx-secure library, built on httpcore's public
``network_backend``). Response bodies are decoded here with bounded output, so a
compression bomb cannot allocate past the cap.
"""

from __future__ import annotations

import logging
import ssl
import zlib
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpcore
import httpx

from ..ports import EgressError, EgressRefused
from ..schema import constants
from .addresses import AddressGuard
from ..netpolicy import _is_connect_failure

__all__ = ["BoundedDecoder", "PinnedTransport", "guarded_client", "mcp_client_factory"]


def _without_cookies(record: logging.LogRecord) -> bool:
    """httpcore's DEBUG trace prints response headers, and a session cookie is a secret (§16.3)."""

    return "set-cookie" not in record.getMessage().lower()


for _trace in ("httpcore.http11", "httpcore.http2"):
    logging.getLogger(_trace).addFilter(_without_cookies)


async def _connect_checked(core: Any, guard: AddressGuard, inner: Any, host: str, port: int,
                           **options: Any) -> Any:
    """Resolve and check once, then connect to a checked address (never the name)."""

    addresses = await guard.addresses(host, port)
    last: BaseException | None = None
    for address in addresses[: constants.MAX_ADDRESS_ATTEMPTS]:
        try:
            return await inner.connect_tcp(address, port, **options)
        except Exception as error:  # noqa: BLE001 - only a connect failure moves on
            if not (_is_connect_failure(error) or isinstance(error, core.ConnectError)):
                raise
            last = error
    raise core.ConnectError(f"cannot connect to {host}:{port}: {last}")


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, guard: AddressGuard) -> None:
        self._guard = guard
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                          local_address: str | None = None,
                          socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None) -> httpcore.AsyncNetworkStream:
        stream: httpcore.AsyncNetworkStream = await _connect_checked(
            httpcore, self._guard, self._inner, host, port, timeout=timeout, local_address=local_address,
            socket_options=socket_options)
        return stream

    async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                  socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None
                                  ) -> httpcore.AsyncNetworkStream:
        raise EgressRefused("unix sockets are not an egress destination")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


_ERRORS: tuple[tuple[type[Exception], type[httpx.HTTPError]], ...] = (
    (httpcore.ConnectTimeout, httpx.ConnectTimeout),
    (httpcore.ReadTimeout, httpx.ReadTimeout),
    (httpcore.WriteTimeout, httpx.WriteTimeout),
    (httpcore.PoolTimeout, httpx.PoolTimeout),
    (httpcore.TimeoutException, httpx.ReadTimeout),
    (httpcore.ConnectError, httpx.ConnectError),
    (httpcore.ReadError, httpx.ReadError),
    (httpcore.WriteError, httpx.WriteError),
    (httpcore.NetworkError, httpx.NetworkError),
    (httpcore.RemoteProtocolError, httpx.RemoteProtocolError),
    (httpcore.ProtocolError, httpx.ProtocolError),
)


def _as_httpx(error: Exception) -> Exception:
    for source, target in _ERRORS:
        if isinstance(error, source):
            return target(str(error))
    return error


class _Stream(httpx.AsyncByteStream):
    def __init__(self, stream: Any) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except Exception as error:
            raise _as_httpx(error) from error

    async def aclose(self) -> None:
        close = getattr(self._stream, "aclose", None)
        if close:
            await close()


class PinnedTransport(httpx.AsyncBaseTransport):
    """An httpx transport whose every connection goes to a checked address.

    No environment proxies, no redirects, no cookies: those belong to the caller.
    """

    def __init__(self, guard: AddressGuard, *, ssl_context: ssl.SSLContext | None = None,
                 max_connections: int = 20, keepalive_expiry: float = 5.0) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context or httpx.create_ssl_context(trust_env=False),
            network_backend=_PinnedBackend(guard), max_connections=max_connections,
            max_keepalive_connections=max_connections, keepalive_expiry=keepalive_expiry)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme not in ("http", "https"):
            raise EgressRefused(f"scheme {request.url.scheme!r} is not allowed")
        extensions = {k: v for k, v in request.extensions.items() if k != "sni_hostname"}
        core = httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host, port=request.url.port,
                             target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=extensions)
        try:
            response = await self._pool.handle_async_request(core)
        except EgressRefused:
            raise
        except Exception as error:
            raise _as_httpx(error) from error
        return httpx.Response(response.status, headers=response.headers, stream=_Stream(response.stream),
                              extensions=response.extensions, request=request)

    async def aclose(self) -> None:
        await self._pool.aclose()


def guarded_client(guard: AddressGuard, *, timeout: float = constants.FETCH_TIMEOUT_S,
                   headers: dict[str, str] | None = None,
                   ssl_context: ssl.SSLContext | None = None) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` for protocol libraries (MCP, SSE) that keeps the
    address rules. It does not gate writes: the caller's act check must."""

    return httpx.AsyncClient(transport=PinnedTransport(guard, ssl_context=ssl_context), trust_env=False,
                             follow_redirects=False, timeout=timeout, headers=headers)


def mcp_client_factory(guard: AddressGuard, *, ssl_context: ssl.SSLContext | None = None) -> Any:
    """A client factory for the official MCP SDK, which uses ``httpx2``: its
    ``sse_client(httpx_client_factory=...)`` or, called once,
    ``streamable_http_client(http_client=...)``. Same address rules as above.

    Writes over MCP are gated at the tool call (the act check), not here.
    """

    import httpcore2
    import httpx2

    class Backend(httpcore2.AsyncNetworkBackend):
        inner = httpcore2.AnyIOBackend()

        async def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                              local_address: str | None = None, socket_options: Any = None) -> Any:
            return await _connect_checked(httpcore2, guard, self.inner, host, port, timeout=timeout,
                                          local_address=local_address, socket_options=socket_options)

        async def connect_unix_socket(self, path: str, timeout: float | None = None,
                                      socket_options: Any = None) -> Any:
            raise EgressRefused("unix sockets are not an egress destination")

        async def sleep(self, seconds: float) -> None:
            await self.inner.sleep(seconds)

    class Transport(httpx2.AsyncHTTPTransport):
        def __init__(self) -> None:
            super().__init__(trust_env=False)
            self._pool = httpcore2.AsyncConnectionPool(
                ssl_context=ssl_context or httpx2.create_ssl_context(trust_env=False), network_backend=Backend())

    def factory(headers: dict[str, str] | None = None, timeout: Any = None, auth: Any = None) -> Any:
        return httpx2.AsyncClient(transport=Transport(), trust_env=False, follow_redirects=False,
                                  headers=headers, auth=auth,
                                  timeout=timeout or httpx2.Timeout(30.0, read=300.0))

    return factory


class BoundedDecoder:
    """Decode ``gzip``/``deflate`` keeping at most ``limit + 1`` bytes in memory."""

    def __init__(self, encoding: str, limit: int) -> None:
        self.encoding = encoding.strip().lower()
        if self.encoding not in ("", "identity", "gzip", "x-gzip", "deflate"):
            raise EgressError(f"unsupported content encoding {encoding!r}")
        self.limit = limit
        self._out = bytearray()
        self._raw = 0
        self._inflate: Any = None

    @property
    def full(self) -> bool:
        return len(self._out) > self.limit

    def data(self) -> bytes:
        return bytes(self._out[: self.limit])

    def feed(self, chunk: bytes) -> None:
        self._raw += len(chunk)
        if self._raw > 2 * self.limit + 64 * 1024:
            raise EgressError("the compressed body is larger than the byte cap allows")
        if self.encoding in ("", "identity"):
            self._out += chunk[: self.limit + 1 - len(self._out)]
            return
        pending = chunk
        while pending and not self.full:
            if self._inflate is None:
                gzip = self.encoding != "deflate"
                wrapped = gzip or (len(pending) > 1 and pending[0] & 0x0F == 8 and (pending[0] << 8 | pending[1]) % 31 == 0)
                self._inflate = zlib.decompressobj(31 if gzip else (15 if wrapped else -15))
            try:
                self._out += self._inflate.decompress(pending, self.limit + 1 - len(self._out))
            except zlib.error as error:
                raise EgressError(f"corrupt {self.encoding} body: {error}") from error
            if self._inflate.eof:
                pending, self._inflate = self._inflate.unused_data, None
            else:
                pending = self._inflate.unconsumed_tail
