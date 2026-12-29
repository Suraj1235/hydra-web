"""How model requests leave: through egress, or a guarded direct client.

Why: every core call should leave through one egress layer (SAF-45). The
:class:`EgressTransport` does that once the composition root has named the
endpoint: egress holds every POST until it is armed (``ReadRequest`` with
``vary=MODEL_REQUEST_FIELDS`` plus any extra body fields), and a local server
must be on the allow list. Until egress has a model destination of its own,
:class:`HttpxTransport` is the direct path and applies the rules that matter for
a request carrying the person's key: TLS (plain HTTP only to this machine), no
redirects, and a bounded reply.
"""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from ..ports import Egress, EgressError, EgressRefused, FetchRequest, Purpose

REPLY_MAX_BYTES = 4 * 1024 * 1024
# The JSON fields the two provider styles send (JSON paths, for egress arming).
MODEL_REQUEST_FIELDS = ("$.model", "$.messages", "$.system", "$.max_tokens", "$.max_completion_tokens",
                        "$.temperature", "$.grammar", "$.response_format", "$.output_config",
                        "$.chat_template_kwargs")


class TransportError(Exception):
    """The request may not have been answered: timeout or connection (retried once)."""


class TransportRefused(Exception):
    """Refused before sending."""


@dataclass(frozen=True)
class HttpReply:
    status: int
    body: bytes
    headers: Mapping[str, str] = field(default_factory=dict)


class Transport(Protocol):
    async def post(self, url: str, headers: Mapping[str, str], body: bytes, *, timeout_s: float) -> HttpReply: ...


def is_loopback(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class HttpxTransport:
    """A direct client for one model endpoint; ``client`` is for tests."""

    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    async def post(self, url: str, headers: Mapping[str, str], body: bytes, *, timeout_s: float) -> HttpReply:
        parts = urlsplit(url)
        local = is_loopback(url)
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise TransportRefused("a model endpoint needs https (plain http only on this machine)")
        client = self._client or httpx.AsyncClient(trust_env=not local, follow_redirects=False)
        try:
            async with asyncio.timeout(timeout_s):
                async with client.stream("POST", url, headers=dict(headers), content=body,
                                         timeout=timeout_s) as response:
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > REPLY_MAX_BYTES:
                            raise TransportRefused("the model reply is too large")
                        chunks.append(chunk)
                    return HttpReply(response.status_code, b"".join(chunks), dict(response.headers))
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise TransportError(f"timed out after {timeout_s:.0f} s") from exc
        except httpx.TransportError as exc:
            raise TransportError(f"{type(exc).__name__}: could not reach the model endpoint") from exc
        finally:
            if self._client is None:
                await client.aclose()


class EgressTransport:
    """Model requests as egress fetches (the person's endpoint must be an allowed destination)."""

    def __init__(self, egress: Egress) -> None:
        self.egress = egress

    async def post(self, url: str, headers: Mapping[str, str], body: bytes, *, timeout_s: float) -> HttpReply:
        request = FetchRequest(url=url, method="POST", headers=dict(headers), body=body, purpose=Purpose.READ,
                               max_redirects=0, timeout_s=timeout_s, max_bytes=REPLY_MAX_BYTES)
        try:
            response = await self.egress.fetch(request)
        except EgressRefused as exc:
            raise TransportRefused(str(exc)) from exc
        except (EgressError, TimeoutError) as exc:
            raise TransportError(str(exc)) from exc
        return HttpReply(response.status, response.body, response.headers)
