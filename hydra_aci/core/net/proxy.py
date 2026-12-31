"""A pinning forward proxy for the browser (§16.2 "browser traffic"; report 05 §2.6).

Why: the old guard resolved with Python while Chromium resolved again, so a
rebound name delivered POSTs, WebSockets and navigations to internal servers.
Here Chromium resolves nothing: with the loopback bypass removed
(:mod:`.browser`), every request and every WebSocket goes to this proxy, which
resolves once, checks every address and connects to a checked one.

HTTPS is tunnelled (``CONNECT``), so the proxy sees hosts, not payloads. Payload
rules live in the commit gate at the page's request interception, which must be
their only check: a second check would use up the approval.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import weakref
from collections import deque
from dataclasses import dataclass

import h11

from ..ports import EgressRefused
from ..safety.urls import UnsafeUrl, parse_url
from .addresses import AddressGuard
from ..netpolicy import is_person_only_url, release_person_only_port, reserve_person_only_port

__all__ = ["REFUSAL_HEADER", "PinningProxy", "Refusal"]

# Marks the proxy's own "address refused" answer, so it is not read as the site's 403.
# Removed from whatever a site sends through the plain-HTTP path.
REFUSAL_HEADER = "x-hydra-refused"

logger = logging.getLogger(__name__)

_HOP_BY_HOP = frozenset({b"connection", b"proxy-connection", b"proxy-authorization", b"proxy-authenticate",
                         b"keep-alive", b"te", b"trailer", b"transfer-encoding", b"upgrade"})
_AUTHORITY = re.compile(r"^(\[[0-9a-fA-F:.]+\]|[A-Za-z0-9._-]+):(\d{1,5})$")
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
IDLE_S = 300.0
CONNECT_S = 30.0
CLOSE_S = 1.0


@dataclass(frozen=True)
class Refusal:
    host: str
    port: int
    reason: str


class _Closed(Exception):
    pass


class PinningProxy:
    """One proxy per browser; start it, pass :attr:`url` to the browser."""

    def __init__(self, guard: AddressGuard, *, max_connections: int = 256) -> None:
        self.guard = guard
        self.refusals: deque[Refusal] = deque(maxlen=1000)
        self._limit = asyncio.Semaphore(max_connections)
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: weakref.WeakSet[asyncio.StreamWriter] = weakref.WeakSet()  # both sides
        self._port = 0

    @property
    def url(self) -> str:
        if not self._port:
            raise RuntimeError("the proxy is not running")
        return f"http://127.0.0.1:{self._port}"

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self._port = self._server.sockets[0].getsockname()[1]
        reserve_person_only_port(self._port)  # no page or fetch may loop back into it
        return self.url

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        # Abort, not close: buffered bytes for a peer that stopped reading would never drain.
        for writer in list(self._writers):
            writer.transport.abort()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # Every connection is aborted and served. Python 3.12+ also waits here for each transport to
        # detach, which on Windows can never happen for a socket the peer reset: bound it.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_S):
                await self._server.wait_closed()
        release_person_only_port(self._port)
        self._server, self._port = None, 0

    async def __aenter__(self) -> PinningProxy:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._server is None or not self._server.is_serving():  # accepted as the proxy closed
            writer.transport.abort()
            return
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        self._writers.add(writer)
        try:
            async with self._limit:
                await self._serve(reader, writer)
        except (OSError, TimeoutError, h11.ProtocolError, _Closed) as error:
            logger.debug("proxy connection ended: %s", error)
        finally:
            self._tasks.discard(task)
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    @staticmethod
    async def _event(connection: h11.Connection, reader: asyncio.StreamReader) -> h11.Event:
        while True:
            event = connection.next_event()
            if event is h11.NEED_DATA:
                async with asyncio.timeout(IDLE_S):
                    data = await reader.read(65536)
                connection.receive_data(data)
                continue
            if event is h11.PAUSED:
                raise _Closed("pipelined request")
            return event  # type: ignore[return-value]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = h11.Connection(h11.SERVER, max_incomplete_event_size=64 * 1024)
        while True:
            try:
                event = await self._event(client, reader)
            except h11.RemoteProtocolError as error:
                await self._reply(client, writer, 400, f"malformed request: {error}")
                return
            if isinstance(event, h11.ConnectionClosed):
                return
            if not isinstance(event, h11.Request):
                raise _Closed("unexpected event")
            if event.method == b"CONNECT":
                await self._tunnel(client, reader, writer, event)
                return
            if not await self._forward(client, reader, writer, event):
                return
            if client.our_state is not h11.DONE or client.their_state is not h11.DONE:
                return
            client.start_next_cycle()

    async def _reply(self, client: h11.Connection, writer: asyncio.StreamWriter, status: int, message: str, *,
                     refused: bool = False) -> None:
        body = f"Hydra proxy: {message}\n".encode()
        if client.our_state not in (h11.IDLE, h11.SEND_RESPONSE):
            return
        headers = [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode()),
                   (b"connection", b"close")]
        if refused:
            headers.append((REFUSAL_HEADER.encode(), b"1"))
        writer.write(client.send(h11.Response(status_code=status, headers=headers)) or b"")
        writer.write(client.send(h11.Data(data=body)) or b"")
        writer.write(client.send(h11.EndOfMessage()) or b"")
        await writer.drain()

    def _refuse(self, host: str, port: int, reason: str) -> str:
        self.refusals.append(Refusal(host, port, reason))
        logger.warning("proxy refused %s:%s: %s", host, port, reason)
        return reason

    async def _open(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if is_person_only_url(f"http://{f'[{host}]' if ':' in host else host}:{port}/"):
            raise EgressRefused("this port serves the person only")
        addresses = await self.guard.addresses(host, port)
        last: BaseException | None = None
        for address in addresses[:3]:
            try:
                async with asyncio.timeout(CONNECT_S):
                    reader, writer = await asyncio.open_connection(address, port)
                self._writers.add(writer)
                return reader, writer
            except (OSError, TimeoutError) as error:
                last = error
        raise OSError(f"cannot connect to {host}:{port}: {last}")

    # --- CONNECT (HTTPS, WSS and WS) -------------------------------------------

    async def _tunnel(self, client: h11.Connection, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                      request: h11.Request) -> None:
        end = await self._event(client, reader)
        if not isinstance(end, h11.EndOfMessage):
            raise _Closed("CONNECT with a body")
        match = _AUTHORITY.match(request.target.decode("ascii", errors="replace"))
        if not match or not 0 < int(match.group(2)) < 65536:
            await self._reply(client, writer, 400, "malformed CONNECT target")
            return
        host, port = match.group(1).strip("[]").lower().rstrip("."), int(match.group(2))
        try:
            upstream_reader, upstream_writer = await self._open(host, port)
        except EgressRefused as error:
            await self._reply(client, writer, 403, self._refuse(host, port, str(error)), refused=True)
            return
        except OSError as error:
            await self._reply(client, writer, 502, str(error))
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            early, _ = client.trailing_data
            if early:
                upstream_writer.write(early)
            await asyncio.gather(self._pipe(reader, upstream_writer), self._pipe(upstream_reader, writer))
        finally:
            upstream_writer.close()
            with contextlib.suppress(OSError):
                await upstream_writer.wait_closed()

    @staticmethod
    async def _pipe(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            while True:
                async with asyncio.timeout(IDLE_S):
                    data = await source.read(65536)
                if not data:
                    break
                sink.write(data)
                await sink.drain()
        except (OSError, TimeoutError):
            pass
        finally:
            with contextlib.suppress(OSError, RuntimeError):
                if sink.can_write_eof():
                    sink.write_eof()

    # --- plain HTTP (absolute-form) ----------------------------------------------

    async def _forward(self, client: h11.Connection, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                       request: h11.Request) -> bool:
        target = request.target.decode("ascii", errors="replace")
        body = bytearray()
        if client.they_are_waiting_for_100_continue:
            writer.write(client.send(h11.InformationalResponse(status_code=100, headers=[])) or b"")
        while True:
            event = await self._event(client, reader)
            if isinstance(event, h11.EndOfMessage):
                break
            if not isinstance(event, h11.Data):
                raise _Closed("unexpected event in a body")
            body += event.data
            if len(body) > MAX_UPLOAD_BYTES:
                await self._reply(client, writer, 413, "upload too large")
                return False
        if not target.lower().startswith("http://"):
            await self._reply(client, writer, 400, "only absolute http:// requests and CONNECT are proxied")
            return False
        try:
            url = parse_url(target, schemes=("http",))
        except UnsafeUrl as error:
            await self._reply(client, writer, 400, str(error))
            return False
        headers = [(name, value) for name, value in request.headers]
        dropped = set(_HOP_BY_HOP)
        for name, value in headers:
            if name == b"connection":
                dropped.update(token.strip().lower() for token in value.split(b","))
        forwarded = [(name, value) for name, value in headers if name not in dropped and name != b"host"
                     and name != b"content-length"]
        try:
            upstream_reader, upstream_writer = await self._open(url.host, url.port)
        except EgressRefused as error:
            await self._reply(client, writer, 403, self._refuse(url.host, url.port, str(error)), refused=True)
            return False
        except OSError as error:
            await self._reply(client, writer, 502, str(error))
            return False
        try:
            return await self._exchange(client, writer, upstream_reader, upstream_writer, request.method,
                                        url.netloc, (url.path + (f"?{url.query}" if url.query else "")),
                                        forwarded, bytes(body))
        finally:
            upstream_writer.close()
            with contextlib.suppress(OSError):
                await upstream_writer.wait_closed()

    async def _exchange(self, client: h11.Connection, writer: asyncio.StreamWriter,
                        upstream_reader: asyncio.StreamReader, upstream_writer: asyncio.StreamWriter,
                        method: bytes, netloc: str, target: str, headers: list[tuple[bytes, bytes]],
                        body: bytes) -> bool:
        server = h11.Connection(h11.CLIENT)
        out = [(b"host", netloc.encode("ascii")), *headers, (b"connection", b"close")]
        if body or method not in (b"GET", b"HEAD", b"OPTIONS"):
            out.append((b"content-length", str(len(body)).encode()))
        upstream_writer.write(server.send(h11.Request(method=method, target=target.encode("ascii"), headers=out)) or b"")
        if body:
            upstream_writer.write(server.send(h11.Data(data=body)) or b"")
        upstream_writer.write(server.send(h11.EndOfMessage()) or b"")
        await upstream_writer.drain()
        while True:
            try:
                event = server.next_event()
                if event is h11.NEED_DATA:
                    async with asyncio.timeout(IDLE_S):
                        server.receive_data(await upstream_reader.read(65536))
                    continue
            except h11.RemoteProtocolError as error:
                await self._reply(client, writer, 502, f"the site sent a malformed response: {error}")
                return False
            if isinstance(event, h11.InformationalResponse):
                continue
            if isinstance(event, h11.Response):
                response_headers = [(n, v) for n, v in event.headers
                                    if n not in _HOP_BY_HOP and n != REFUSAL_HEADER.encode()]
                writer.write(client.send(h11.Response(status_code=event.status_code, reason=event.reason,
                                                      headers=response_headers)) or b"")
            elif isinstance(event, h11.Data):
                writer.write(client.send(h11.Data(data=event.data)) or b"")
            elif isinstance(event, h11.EndOfMessage):
                writer.write(client.send(h11.EndOfMessage()) or b"")
                await writer.drain()
                return True
            elif isinstance(event, h11.ConnectionClosed):
                return False
            await writer.drain()
