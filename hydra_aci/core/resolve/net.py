"""Every request discovery, reading and templating make goes through :class:`Egress`.

Why no client of our own (BUILD, §16.2): egress is where addresses, redirects,
signing, byte caps and unapproved writes are decided. Protocol reads that need
a POST (an MCP ``tools/list``, a GraphQL query) are marked
``Purpose.DISCOVERY``; :func:`is_protocol_read` is the exact rule an egress can
use to let them through without an intent while still refusing every write.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from ..ports import Clock, Egress, EgressError, EgressRefused, FetchRequest, FetchResponse, Purpose, RateLimiter
from ..schema import IdentityMode, constants, origin_of, site_key

# JSON-RPC methods that only describe a server. ``tools/call`` is never here.
PROTOCOL_READ_METHODS = frozenset({
    "initialize", "notifications/initialized", "notifications/cancelled", "server/discover", "ping",
    "tools/list", "resources/list", "prompts/list",
})
_GRAPHQL_NOISE = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*')


def is_graphql_query(document: object) -> bool:
    """True for a document with no mutation or subscription anywhere in it."""

    if not isinstance(document, str) or not document.strip():
        return False
    bare = _GRAPHQL_NOISE.sub(" ", document)
    if re.search(r"\b(mutation|subscription)\b", bare):
        return False
    return bool(re.match(r"\s*(query\b|\{|fragment\b)", bare))


def is_protocol_read(request: FetchRequest) -> bool:
    """A POST that changes nothing: a listing JSON-RPC call or a GraphQL query."""

    if request.method.upper() != "POST" or request.purpose not in (Purpose.DISCOVERY, Purpose.READ):
        return False
    try:
        body = json.loads(request.body or b"")
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    if body.get("jsonrpc") == "2.0":
        return body.get("method") in PROTOCOL_READ_METHODS
    return set(body) <= {"query", "variables", "operationName"} and is_graphql_query(body.get("query"))


def secure_endpoint(url: str) -> bool:
    """HTTPS, or a loopback address (local development): what a remote server or profile must use."""

    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "http":
        return parts.scheme == "https"
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _on_site(url: str, site: str) -> bool:
    try:
        return site_key(url) == site
    except ValueError:
        return False


@dataclass(frozen=True)
class Probe:
    """One request's outcome: a response, or why there is none."""

    url: str
    response: FetchResponse | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.response is not None and 200 <= self.response.status < 300

    def json(self) -> Any:
        """The body as JSON, or ``None`` when it is not."""

        if not self.ok or self.response is None:
            return None
        try:
            return json.loads(self.response.body)
        except ValueError:
            return None

    def header(self, name: str) -> str:
        if self.response is None:
            return ""
        return next((v for k, v in self.response.headers.items() if k.lower() == name.lower()), "")


def _origin(url: str) -> str | None:
    try:
        return origin_of(url)
    except ValueError:
        return None


RATE_TRIES = 3
RATE_WAIT_CAP_S = 10.0  # discovery waits briefly; a longer limit ends the run as blocked


def _retry_after(response: FetchResponse) -> float | None:
    value = next((v for k, v in response.headers.items() if k.lower() == "retry-after"), "")
    return float(value) if value.replace(".", "", 1).isdigit() else None


class Prober:
    """Bounded requests for one site: the deadline, the site's rate bucket, byte caps."""

    def __init__(self, egress: Egress, *, site: str, clock: Clock, deadline: float,
                 limiter: RateLimiter | None = None, identity: IdentityMode = IdentityMode.AGENT,
                 credential: str | None = None, credential_origin: str | None = None) -> None:
        self.egress = egress
        self.site = site
        self.clock = clock
        self.deadline = deadline
        self.limiter = limiter
        self.identity = identity
        self.credential = credential  # the person's session, a vault handle, sent to its own origin only
        self.credential_origin = credential_origin
        self.requests = 0

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock.monotonic())

    async def fetch(self, url: str, *, method: str = "GET", headers: Mapping[str, str] | None = None,
                    body: bytes | None = None, max_bytes: int = 2 * constants.MIB,
                    max_redirects: int = 5, offsite: bool = False) -> Probe:
        """One request to this site; a URL or redirect on another site is refused unless ``offsite``."""

        if not offsite and not _on_site(url, self.site):
            return Probe(url, error="another site; not requested")
        if self.remaining() <= 0:
            return Probe(url, error="discovery budget spent")
        if self.limiter is not None:
            await self.limiter.acquire(self.site, self.identity)
        request = FetchRequest(url=url, method=method, headers=dict(headers or {}), body=body,
                               identity=self.identity, purpose=Purpose.DISCOVERY, max_bytes=max_bytes,
                               timeout_s=max(1.0, min(10.0, self.remaining())), max_redirects=max_redirects,
                               credential=self.credential if self.credential and _origin(url) == self.credential_origin
                               else None)
        self.requests += 1
        try:
            response = await self.egress.fetch(request)
            for _ in range(RATE_TRIES):  # §16.8: a rate limit is waited out, never worked around
                wait = _retry_after(response)
                if response.status != 429 or wait is None or wait > min(RATE_WAIT_CAP_S, self.remaining() - 1):
                    break
                await self.clock.sleep(wait + 0.1)  # an early retry restarts many limiters' windows
                self.requests += 1
                response = await self.egress.fetch(request)
        except EgressRefused as error:
            return Probe(url, error=f"refused: {error}")
        except (EgressError, TimeoutError, OSError, ValueError) as error:
            return Probe(url, error=f"failed: {type(error).__name__}: {error}")
        if not offsite and response.url and not _on_site(response.url, self.site):
            return Probe(url, error="redirected to another site")
        if response.status == 429 and self.limiter is not None:
            retry = next((v for k, v in response.headers.items() if k.lower() == "retry-after"), "")
            self.limiter.penalize(self.site, self.identity, float(retry) if retry.isdigit() else None)
        return Probe(url, response=response)

    async def get(self, url: str, *, accept: str = "application/json, text/html;q=0.9, */*;q=0.5",
                  max_bytes: int = 2 * constants.MIB, max_redirects: int = 5, offsite: bool = False) -> Probe:
        return await self.fetch(url, headers={"Accept": accept}, max_bytes=max_bytes, max_redirects=max_redirects,
                                offsite=offsite)

    async def post_read(self, url: str, payload: Mapping[str, Any]) -> Probe:
        """A protocol read by POST; anything else is refused here, before egress."""

        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if not is_protocol_read(FetchRequest(url=url, method="POST", body=body, purpose=Purpose.DISCOVERY)):
            return Probe(url, error="refused: discovery only sends protocol reads")
        return await self.fetch(url, method="POST", headers=headers, body=body)
