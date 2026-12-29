"""The one way core code reaches the network (§16.2; SAF-08 to SAF-23, SAF-60).

Every hop, in order: the URL is read strictly; a state-changing request must be
armed on the commit gate (a GraphQL query or a validated search POST is a read);
private values may not leave their site; a crawl obeys robots rules and AI-use
preferences; a rate-limited host is left alone until it says; the connection goes
to a checked address; the token is attached only for the resource it was issued
for; agent requests are signed; the body is read under the byte cap.

Identities never share anything: separate connection pools, cookies only inside
one redirect chain, tokens and signatures bound to their identity. The user agent
names Hydra and is never a browser's; a refusal is returned as the answer.
"""

from __future__ import annotations

import asyncio
import math
import ssl
import time
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.cookiejar import CookieJar
from typing import Any
from urllib.parse import urljoin

import httpx

from ..._version import __version__
from ...egress import (_CROSS_ORIGIN_FORWARD_HEADERS, _REDIRECT_STATUSES, is_person_only_url,
                       looks_like_rate_limit)
from ..ports import (Clock, EgressError, EgressRefused, FetchRequest, FetchResponse, OutgoingRequest, Purpose,
                     RateLimiter, RequestGate, SecretVault)
from ..safety.effects import get_action
from ..safety.gate import CommitGate
from ..safety.payments import carries_payment
from ..safety.provenance import TaintLedger
from ..safety.urls import UnsafeUrl, Url, parse_url
from ..safety.vault import SecretRefused, Vault
from ..schema import IdentityMode, constants, site_key
from .addresses import AddressGuard, AllowList, Resolver, is_loopback_host
from .identity import AgentIdentity
from .robots import AGENT_TOKEN, RobotsCache, parse_content_usage
from .transport import BoundedDecoder, PinnedTransport

__all__ = ["HttpEgress", "USER_AGENT", "parse_retry_after"]

USER_AGENT = f"Hydra/{__version__} (agent; +https://github.com/Suraj1235/Hydra-aci)"
_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"})
_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
# Set by the egress layer or never by a caller: identity, credentials and framing.
_FORBIDDEN_HEADERS = frozenset({
    "authorization", "cookie", "proxy-authorization", "proxy-connection", "host", "user-agent", "content-length",
    "transfer-encoding", "connection", "keep-alive", "upgrade", "te", "trailer", "expect", "accept-encoding",
    "signature", "signature-input", "signature-agent", "forwarded", "x-forwarded-for", "x-forwarded-host",
    "x-real-ip", "x-http-method-override", "x-http-method", "x-method-override",
})
_TOKEN_CHARS = frozenset("!#$%&'*+-.^_`|~0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
MAX_RETRY_AFTER_S = 86_400.0


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from a ``Retry-After`` value (delta or HTTP date), else None."""

    if value is None:
        return None
    text = value.strip()
    if text.isascii() and text.isdigit():
        return min(float(text[:12]), MAX_RETRY_AFTER_S)
    try:
        when = parsedate_to_datetime(text)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return min(max(0.0, (when - now).total_seconds()), MAX_RETRY_AFTER_S)
    except Exception:  # noqa: BLE001 - a garbled header is "no opinion", never a crash
        return None


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class _CookieResponse:
    def __init__(self, headers: httpx.Headers) -> None:
        self._headers = headers

    def info(self) -> Any:
        from email.message import Message

        message = Message()
        for name, value in self._headers.multi_items():
            if name.lower() == "set-cookie":
                message["Set-Cookie"] = value
        return message


class HttpEgress:
    """:class:`hydra_aci.core.ports.Egress` over pinned connections.

    Default deny: without ``allow`` no private address is reachable, without
    ``gate`` no state-changing request leaves, without ``vault`` no token is
    attached, and without an ``identity`` with a directory URL nothing is signed.
    """

    def __init__(self, *, allow: AllowList | None = None, resolver: Resolver | None = None,
                 gate: RequestGate | None = None, vault: SecretVault | None = None,
                 identity: AgentIdentity | None = None, limiter: RateLimiter | None = None,
                 taint: TaintLedger | None = None, clock: Clock | None = None,
                 ssl_context: ssl.SSLContext | None = None, user_agent: str = USER_AGENT,
                 min_interval_s: Mapping[IdentityMode, float] | None = None, crawl: bool = False) -> None:
        if "mozilla/" in user_agent.lower():
            raise ValueError("Hydra's fetcher never claims to be a browser")
        self.guard = AddressGuard(allow, resolver=resolver)
        self.gate: RequestGate = gate if gate is not None else CommitGate()  # nothing armed: default deny
        self.vault = vault
        self.identity = identity
        self.limiter = limiter
        self.taint = taint
        self.user_agent = user_agent
        self.crawl = crawl
        self._clock: Any = clock or _SystemClock()
        self._ssl = ssl_context
        self._interval = {IdentityMode.AGENT: 1.0 / constants.AGENT_REQUESTS_PER_S,
                          IdentityMode.PERSON_SESSION: 1.0 / constants.PERSON_REQUESTS_PER_S,
                          **(min_interval_s or {})}
        self._transports: dict[IdentityMode, PinnedTransport] = {}
        self._cooling: dict[tuple[str, int, IdentityMode], float] = {}
        self._next_slot: dict[tuple[str, int, IdentityMode], float] = {}
        self._jars: dict[tuple[str, IdentityMode, str], CookieJar] = {}  # named sessions, in memory only
        self._passed: dict[str, dict[str, str]] = {}  # origin -> cookies from a self-clearing check, waited out
        self.robots = RobotsCache(self._fetch_robots, clock=self._clock)

    def passed_check(self, origin: str, cookies: Mapping[str, str]) -> None:
        """Cookies a browser was given for waiting out a site's own check (§14.8); sent only to that origin."""

        self._passed.setdefault(origin, {}).update(cookies)

    async def aclose(self) -> None:
        for transport in self._transports.values():
            await transport.aclose()
        self._transports.clear()

    async def __aenter__(self) -> HttpEgress:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _transport(self, identity: IdentityMode) -> PinnedTransport:
        if identity not in self._transports:
            self._transports[identity] = PinnedTransport(self.guard, ssl_context=self._ssl)
        return self._transports[identity]

    # --- the fetch ------------------------------------------------------------

    async def fetch(self, request: FetchRequest) -> FetchResponse:
        try:
            async with asyncio.timeout(request.timeout_s):
                return await self._fetch(request, crawl=self.crawl)
        except TimeoutError as error:
            raise EgressError(f"{request.method} {request.url} exceeded {request.timeout_s:g} s") from error
        except httpx.HTTPError as error:
            raise EgressError(f"{request.method} {request.url} failed: {type(error).__name__}: {error}") from error

    async def _fetch(self, request: FetchRequest, *, crawl: bool) -> FetchResponse:
        method = request.method.upper()
        if method not in _METHODS:
            raise EgressRefused(f"method {request.method!r} is not allowed")
        current = self._url(request.url)
        headers = self._caller_headers(request.headers)
        body = request.body
        if body and method in ("GET", "HEAD"):
            raise EgressRefused(f"a {method} request carries no body")
        identity = request.identity
        # Cookies live for one redirect chain (or a named session) and go back only to the origin that
        # set them (RFC 6265 would also send them to other ports of the host).
        jars: dict[str, CookieJar] = {}
        hops: list[str] = []
        write_authorised = False
        credential = request.credential
        for hop in range(request.max_redirects + 1):
            url = str(current)
            if is_person_only_url(url):
                raise EgressRefused("this page is for the person only")
            # Everything that can stop the send comes before the gate, so a
            # request that never leaves does not use up an approval.
            cooling = self._cooling_left(current, identity)
            if cooling > 0:
                return FetchResponse(status=429, url=url, redirects=tuple(hops),
                                     headers={"retry-after": str(math.ceil(cooling)), "x-hydra-not-sent": "cooldown"})
            # A named session keeps them across requests, as a browser would (a form and its token).
            jar = jars.setdefault(current.origin, CookieJar()) if request.session is None else \
                self._jars.setdefault((request.session, identity, current.origin), CookieJar())
            hop_headers = await self._hop_headers(method, current, headers, identity, credential, jar, first=hop == 0)
            if crawl and identity is IdentityMode.AGENT and not await self.robots.allowed(url):
                raise EgressRefused(f"robots rules disallow {url} for {AGENT_TOKEN}")
            # A same-origin redirect of an approved write keeps the approval, unless
            # it leads to an action URL; anything else is asked again.
            authorise = not (write_authorised and method not in _SAFE and get_action(url) is None)
            if authorise:  # ask first, so a refused request takes no rate slot
                self._authorise(method, current, headers, body, request, consume=False)
            await self._pace(current, identity)
            if authorise:  # then commit the approval right before the send
                write_authorised = self._authorise(method, current, headers, body, request, consume=True)
            if not write_authorised:  # an approved write carries what the person saw
                self._check_leaks(url, headers, body, current.origin)
            timeouts = {name: request.timeout_s for name in ("connect", "read", "write", "pool")}
            outgoing = httpx.Request(method, url, headers=hop_headers, content=body,
                                     extensions={"timeout": timeouts})
            response = await self._transport(identity).handle_async_request(outgoing)
            try:
                status = response.status_code
                self._note_rate_limit(current, identity, response)
                jar.extract_cookies(_CookieResponse(response.headers), urllib.request.Request(url))  # type: ignore[arg-type]
                location = response.headers.get("location")
                redirect = status in _REDIRECT_STATUSES and bool(location)
                if crawl and not redirect:
                    usage = parse_content_usage(response.headers.get("content-usage", ""))
                    if usage.get("ai-use") is False:
                        raise EgressRefused(f"{current.origin} declines AI use of this content")
                data, truncated = (b"", False) if redirect or method == "HEAD" else await self._read(
                    response, min(request.max_bytes, constants.FETCH_MAX_BYTES))
            finally:
                await response.aclose()
            if not redirect:
                return FetchResponse(status=status, url=url, headers=self._response_headers(response.headers),
                                     body=data, truncated=truncated, redirects=tuple(hops))
            if hop >= request.max_redirects:
                break
            next_url = self._url(urljoin(url, (location or "").strip().replace(" ", "%20")))
            cross = next_url.origin != current.origin
            if current.scheme == "https" and next_url.scheme == "http":
                raise EgressRefused(f"redirect from https to http refused ({next_url.origin})")
            if method not in _SAFE and cross:
                raise EgressRefused(f"a {method} redirect to another origin refused ({next_url.origin})")
            if status == 303 or (status in (301, 302) and method == "POST"):
                method = "HEAD" if method == "HEAD" else "GET"
                body = None
                headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
            if cross:
                headers = {k: v for k, v in headers.items() if k.lower() in _CROSS_ORIGIN_FORWARD_HEADERS}
                credential = None
            current = next_url
            hops.append(str(current))
        raise EgressRefused(f"more than {request.max_redirects} redirects")

    # --- checks -----------------------------------------------------------------

    @staticmethod
    def _url(value: str) -> Url:
        try:
            return parse_url(value)
        except UnsafeUrl as error:
            raise EgressRefused(str(error)) from error

    @staticmethod
    def _caller_headers(headers: Mapping[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        seen: set[str] = set()
        for name, value in headers.items():
            lowered = str(name).lower()
            text = str(value)
            if not name or not set(str(name)) <= _TOKEN_CHARS or any(c in text for c in "\r\n\0"):
                raise EgressRefused(f"invalid header {name!r}")
            if lowered in seen:
                raise EgressRefused(f"header {name!r} given twice")
            seen.add(lowered)
            if lowered in _FORBIDDEN_HEADERS and not (lowered == "authorization" and carries_payment({name: text})):
                raise EgressRefused(f"header {name!r} is set by the egress layer; tokens come from the vault")
            out[str(name)] = text
        return out

    def _authorise(self, method: str, url: Url, headers: Mapping[str, str], body: bytes | None,
                   request: FetchRequest, *, consume: bool) -> bool:
        """Ask the gate about every request; True when an approved write."""

        outgoing = OutgoingRequest(method=method, url=str(url), headers=headers, body=body)
        writes = request.purpose is Purpose.WRITE and request.intent_id is not None
        if isinstance(self.gate, CommitGate):
            match = self.gate.examine(outgoing, intent_id=request.intent_id, writes=writes, consume=consume)
            if not match.decision.allow:
                why = match.decision.reason
                if not writes:
                    why = f"{why} (a write needs purpose=write and its intent id)"
                raise EgressRefused(why)
            return match.kind == "write"
        changing = method not in _SAFE or get_action(str(url)) is not None or carries_payment(headers)
        if changing and not writes:
            raise EgressRefused("a state-changing request needs an approved intent")
        if not consume:  # a plain port gate can only be asked once
            return changing
        decision = self.gate.check(outgoing)
        if not decision.allow:
            raise EgressRefused(decision.reason or "the commit gate held the request")
        return changing

    def _check_leaks(self, url: str, headers: Mapping[str, str], body: bytes | None, origin: str) -> None:
        if self.taint is None:
            return
        leaked = self.taint.leaks(url, body, headers, to_origin=origin)
        if leaked:
            raise EgressRefused(f"private values from {', '.join(leaked)} would leave for {origin}")

    def _cooling_left(self, url: Url, identity: IdentityMode) -> float:
        """Seconds this host asked for and has not yet had."""

        return self._cooling.get((url.host, url.port, identity), 0.0) - self._clock.monotonic()

    async def _pace(self, url: Url, identity: IdentityMode) -> None:
        """Wait for a slot in the shared bucket, or this layer's own."""

        if self.limiter is not None:
            await self.limiter.acquire(site_key(url.origin), identity)
            return
        key = (url.host, url.port, identity)
        now = self._clock.monotonic()
        slot = max(now, self._next_slot.get(key, now))
        self._next_slot[key] = slot + self._interval[identity]
        if slot > now:
            await self._clock.sleep(slot - now)

    def _note_rate_limit(self, url: Url, identity: IdentityMode, response: httpx.Response) -> None:
        status = response.status_code
        retry_after = response.headers.get("retry-after")
        limited = (status == 429 or (status == 503 and retry_after is not None)
                   or (status == 403 and looks_like_rate_limit(response)))
        if not limited:
            return
        wait = parse_retry_after(retry_after, self._clock.now())
        wait = constants.RATE_RETRY_DEFAULT_S if wait is None else wait
        key = (url.host, url.port, identity)
        self._cooling[key] = max(self._cooling.get(key, 0.0), self._clock.monotonic() + wait)
        if self.limiter is not None:
            self.limiter.penalize(site_key(url.origin), identity, wait)

    # --- headers and body ---------------------------------------------------------

    async def _hop_headers(self, method: str, url: Url, headers: Mapping[str, str], identity: IdentityMode,
                           credential: str | None, jar: CookieJar, *, first: bool) -> dict[str, str]:
        accept = {} if any(k.lower() == "accept" for k in headers) else {"Accept": "*/*"}
        out = {**accept, **headers, "User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate"}
        cookie_request = urllib.request.Request(str(url))
        jar.add_cookie_header(cookie_request)
        cookie = cookie_request.get_header("Cookie") or ""
        names = {part.split("=", 1)[0].strip() for part in cookie.split(";")}
        waited = "; ".join(f"{n}={v}" for n, v in self._passed.get(url.origin, {}).items() if n not in names)
        cookie = "; ".join(part for part in (cookie, waited) if part)
        if cookie:
            out["Cookie"] = cookie
        if credential:
            try:
                name, value = await self._credential(credential, url, identity)
                # A session cookie joins the ones this redirect chain was given.
                out[name] = f"{out[name]}; {value}" if name == "Cookie" and name in out else value
            except SecretRefused as error:
                if first:
                    raise EgressRefused(str(error)) from error
        if identity is IdentityMode.AGENT and self.identity is not None:
            out.update(self.identity.sign(method, str(url)))
        return out

    async def _credential(self, handle: str, url: Url, identity: IdentityMode) -> tuple[str, str]:
        if self.vault is None:
            raise SecretRefused("no vault is configured")
        if url.scheme != "https" and not is_loopback_host(url.host) and not self.guard.allow.names(url.host, url.port):
            raise SecretRefused("a token is never sent over plain http")
        if isinstance(self.vault, Vault):
            name, secret = self.vault.credential(handle, str(url), identity)
            return name, secret.get_secret_value()
        if identity is not IdentityMode.PERSON_SESSION:
            raise SecretRefused("tokens belong to the person's session")
        secret = await self.vault.release(handle, domain=url.host, purpose="http")
        return "Authorization", f"Bearer {secret.get_secret_value()}"

    @staticmethod
    async def _read(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
        decoder = BoundedDecoder(response.headers.get("content-encoding", ""), max(0, limit))
        async for chunk in response.aiter_raw():
            decoder.feed(chunk)
            if decoder.full:
                break
        return decoder.data(), decoder.full

    @staticmethod
    def _response_headers(headers: httpx.Headers) -> dict[str, str]:
        out: dict[str, str] = {}
        for name, value in headers.multi_items():
            lowered = name.lower()
            if lowered in ("set-cookie", "set-cookie2"):
                continue  # cookies are credentials; they stay in the egress layer
            out[lowered] = f"{out[lowered]}, {value}" if lowered in out else value
        return out

    async def _fetch_robots(self, origin: str) -> tuple[int, bytes]:
        response = await self._fetch(
            FetchRequest(url=f"{origin}/robots.txt", purpose=Purpose.DISCOVERY, max_bytes=512 * 1024,
                         timeout_s=30.0, max_redirects=5), crawl=False)
        return response.status, response.body
