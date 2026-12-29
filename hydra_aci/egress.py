"""Central egress policy for HTTP targets and redirects."""

from __future__ import annotations

import asyncio
import errno
import inspect
import ipaddress
import os
import posixpath
import socket
import time
import urllib.parse
import weakref
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Optional, Union
import logging

logger = logging.getLogger(__name__)


AddressResolver = Callable[
    [str, int],
    Union[Iterable[str], Awaitable[Iterable[str]]],
]


#: Default User-Agent for the structured (non-browser) httpx egress path.
#: This is a bot-style, honestly-identifying string -- NOT a spoofed
#: browser fingerprint (that surface belongs to Head 5's camouflage
#: config, see ``hydra_aci.config.HydraConfig.default_user_agent``).
#: UA-sensitive hosts (e.g. GitHub's API, Wikipedia/WMF) 403 requests
#: carrying no identifying UA at all; every ``EgressPolicy`` caller gets
#: this for free via ``_request_tracked`` unless it supplies its own.
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; HydraACI/1.0; +https://github.com/anthropics/hydra-aci)"

#: A refusal is the site's answer. Hydra never re-sends a refused request under a
#: browser's User-Agent: that would be disguising who is asking.
#:
#: A 429 IS retried -- but by waiting, not by changing identity. Bounded so a
#: hostile or broken ``Retry-After`` cannot park a run, and defaulted so a host
#: with no opinion still gets a pause rather than an instant re-ask.
_MAX_RETRY_AFTER_SECONDS = 10
_DEFAULT_RATE_LIMIT_PAUSE_SECONDS = 1.0
#: API-33 back-pressure bounds, per request. A host that answers
#: "429/403 + Retry-After" forever must not hold an unattended run open
#: forever, so the wait is capped on BOTH axes and the refusal then stands as
#: the answer it is.
_MAX_RATE_LIMIT_RETRIES = 3
_MAX_RATE_LIMIT_WAIT_SECONDS = 30.0
#: Statuses that can carry a de-facto rate limit instead of a 429
#: (api.github.com answers an exhausted quota with 403 on every path).
_QUOTA_REFUSAL_STATUSES = frozenset({401, 403})

#: Only safe, idempotent reads may be re-sent. A refusal on a write can mean the
#: write LANDED and the response was shaped downstream, so a second attempt
#: could double-submit.
_RESEND_SAFE_METHODS = frozenset({"GET", "HEAD"})

#: The only request headers that follow a redirect to another origin. Everything
#: else -- credentials, cookies, API keys, session ids -- was meant for the
#: first origin. An allow-list, because nobody can enumerate every header name a
#: secret travels under.
_CROSS_ORIGIN_FORWARD_HEADERS = frozenset(
    {
        "accept",
        "accept-charset",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "content-type",
        "pragma",
        "user-agent",
    }
)

#: How many redirect hops one request may follow.
#:
#: This was 5, and no caller anywhere overrode it. Browsers allow 20, httpx 20,
#: curl 50 -- and six hops is ORDINARY on the real web: DOI resolvers, link
#: shorteners, consent/geo/locale bounces, and plain
#: ``http -> https -> www -> trailing-slash`` all spend hops before the document
#: arrives. Every non-browser read (the fetch ladder's static rung, Scout, the
#: search backends, robots) went through this number, so five turned a routine
#: chain into ``TOO_MANY_REDIRECTS``.
#:
#: Raising it costs no safety, because the limit never bought any: every hop in
#: ``_request_tracked`` is independently ``require()``d (metadata, DNS,
#: public-address and grant checks), re-pinned to its own resolved address, and
#: re-checked for TLS downgrade, cross-origin mutation and origin-bound header
#: leakage. The counter that must not reset per hop (the rate-limit budget)
#: lives outside the loop. The ONLY thing the limit guarantees is termination --
#: and 20 terminates exactly as 5 did.
DEFAULT_MAX_REDIRECTS = 20

#: How many of a target's validated addresses one hop may try before the
#: connection failure stands as the answer.
#:
#: Bounded because nobody is watching: a target with sixteen A records (measured:
#: www.google.com resolves to sixteen) must not turn one fetch into sixteen
#: connect timeouts. Three sits inside the existing total-request bound
#: (``DEFAULT_TOTAL_TIMEOUT_MULTIPLIER`` = 6x the per-operation timeout, which is
#: also the connect timeout), and with family interleaving below it is enough to
#: cross to the other address family and still have an attempt in hand.
_MAX_ADDRESS_ATTEMPTS = 3

#: ``errno`` values that mean the packet never reached a peer, so nothing was
#: sent and another address may be tried without any risk of double-submitting.
_UNREACHABLE_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, name, None)
        for name in (
            "ECONNREFUSED",
            "EHOSTUNREACH",
            "ENETUNREACH",
            "ENETDOWN",
            "EADDRNOTAVAIL",
            "EAFNOSUPPORT",
            "ETIMEDOUT",
        )
    )
    if code is not None
)


class EgressReason(str, Enum):
    ALLOWED_PUBLIC = "allowed_public"
    EXPLICIT_GRANT = "explicit_grant"
    INVALID_URL = "invalid_url"
    BLOCKED_ADDRESS = "blocked_address"
    BLOCKED_METADATA = "blocked_metadata"
    DNS_FAILURE = "dns_failure"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    TLS_DOWNGRADE = "tls_downgrade"
    CROSS_ORIGIN_MUTATION_REDIRECT = "cross_origin_mutation_redirect"
    PEER_MISMATCH = "peer_mismatch"


@dataclass(frozen=True)
class EgressDecision:
    allowed: bool
    reason: EgressReason
    url: str
    host: str = ""
    resolved_addresses: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason.value,
            "url": self.url,
            "host": self.host,
            "resolved_addresses": list(self.resolved_addresses),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class EgressGrant:
    hosts: frozenset[str] = frozenset()
    networks: tuple[Union[ipaddress.IPv4Network, ipaddress.IPv6Network], ...] = ()

    @classmethod
    def from_values(
        cls,
        *,
        hosts: Iterable[str] = (),
        networks: Iterable[str] = (),
    ) -> "EgressGrant":
        return cls(
            hosts=frozenset(str(host).rstrip(".").lower() for host in hosts),
            networks=tuple(ipaddress.ip_network(value, strict=False) for value in networks),
        )

    @classmethod
    def from_env(cls) -> "EgressGrant":
        """Build the default grant from operator-controlled env vars.

        ``HYDRA_EGRESS_ALLOW_HOSTS`` / ``HYDRA_EGRESS_ALLOW_NETWORKS`` are
        comma-separated. Both unset (the default) yields an EMPTY grant — i.e.
        no non-public target is reachable, identical to prior behaviour. This
        is an explicit, opt-in operator escape hatch (e.g. granting a loopback
        target for local benchmarking); it is never populated implicitly.
        """
        hosts_raw = os.environ.get("HYDRA_EGRESS_ALLOW_HOSTS", "") or ""
        nets_raw = os.environ.get("HYDRA_EGRESS_ALLOW_NETWORKS", "") or ""
        hosts = [h.strip() for h in hosts_raw.replace(";", ",").split(",") if h.strip()]
        nets = [n.strip() for n in nets_raw.replace(";", ",").split(",") if n.strip()]
        if not hosts and not nets:
            return cls()
        return cls.from_values(hosts=hosts, networks=nets)

    def grants_host(self, host: str) -> bool:
        normalized = host.rstrip(".").lower()
        return normalized in self.hosts

    def grants_address(self, address: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
        return any(address in network for network in self.networks)


class EgressDenied(RuntimeError):
    def __init__(self, decision: EgressDecision) -> None:
        self.decision = decision
        super().__init__(decision.detail or decision.reason.value)


def egress_denial_hint(decision: EgressDecision) -> str:
    """A one-line, actionable remediation for an egress/SSRF denial.

    Blocked private/loopback/metadata targets are refused by default; this tells
    the operator the exact env var to opt a host in (e.g. localhost testing).
    """
    if decision.reason in (EgressReason.BLOCKED_ADDRESS, EgressReason.BLOCKED_METADATA):
        host = decision.host or "<host>"
        return (
            f"If {host!r} is an intentional target (e.g. localhost for local testing), "
            f"allow it explicitly with HYDRA_EGRESS_ALLOW_HOSTS={host} "
            "(comma-separated) or HYDRA_EGRESS_ALLOW_NETWORKS for a CIDR range."
        )
    return ""


class EgressIndeterminate(EgressDenied):
    """The request was attempted but its connected peer could not be trusted."""


class EgressTimeout(TimeoutError):
    """The request outlived the TOTAL bound its caller stated (DOC-43).

    Distinct from httpx's own timeouts, which are per-operation: a host that
    never stalls for a whole read timeout but sends sixteen bytes at a time can
    satisfy every one of them forever. This is the bound on the whole request.
    """


#: How much longer than one read may a WHOLE request take before Hydra stops
#: waiting? ``httpx``'s ``timeout=`` bounds the gap between two chunks, not the
#: request, so with no total bound a trickling host holds the connection for as
#: long as it likes. MEASURED against a local server sending 16 bytes every two
#: seconds: a fetch nominally bounded at 10.0s returned after 61.3 seconds, and
#: 61.3s was only what THIRTY chunks cost.
#:
#: Six was chosen against the corpus, not for the test: the slowest real
#: document read this session (arXiv 1706.03762, 2.2 MB) completes in ~3s
#: against a 10s per-read budget, so 6x leaves an order of magnitude of headroom
#: over the worst observed case while still terminating.
DEFAULT_TOTAL_TIMEOUT_MULTIPLIER = 6.0


@dataclass(frozen=True)
class EgressResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes
    url: str
    #: True when ``body`` is a PREFIX of what the server sent, because it hit
    #: the caller's ``max_bytes``. The cut was silent before this field existed:
    #: arXiv 1706.03762 is 2,215,244 bytes against a 2 MB default, so it was
    #: already arriving cut with no way for any consumer to tell. A silent cut
    #: is how a partial document becomes a confident answer about a whole one.
    truncated: bool = False
    #: Always False from this module: Hydra no longer re-sends a refused request
    #: under a browser User-Agent. Kept so ``Provenance`` and stored results keep
    #: their shape.
    ua_escalated: bool = False

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


#: Loopback ports Hydra serves to the person (the approval page). Its own
#: fetches and browser navigations never reach them, whatever the grant says: a
#: tool call must not be able to answer a question meant for the person.
_PERSON_ONLY_PORTS: set[int] = set()


def reserve_person_only_port(port: int) -> None:
    _PERSON_ONLY_PORTS.add(int(port))


def release_person_only_port(port: int) -> None:
    _PERSON_ONLY_PORTS.discard(int(port))


def is_person_only_url(url: Any) -> bool:
    """True for a page on a person-only port, however this machine is written."""
    if not _PERSON_ONLY_PORTS:
        return False
    try:
        parsed = urllib.parse.urlsplit(str(url))
        if parsed.port not in _PERSON_ONLY_PORTS:
            return False
        host = (parsed.hostname or "").rstrip(".")
        if host == "localhost" or host.endswith(".localhost"):
            return True
        return not _is_public_address(ipaddress.ip_address(host))
    except ValueError:
        return False


_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.azure.internal",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


#: NAT64 prefixes that embed an IPv4 address in their low 32 bits: the
#: well-known prefix (RFC 6052) and the local-use prefix (RFC 8215). On a
#: DNS64/NAT64 network -- standard on mobile carriers and several clouds -- every
#: IPv4 host resolves to one of these, and python's `ipaddress` marks the whole
#: range `is_reserved`. Measured live: github.com resolved to 64:ff9b::14cf:4952
#: and Hydra refused it as "non-public", blocking the entire web while a plain
#: httpx GET of the same URL returned 200.
_NAT64_PREFIXES = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)

#: Ranges IANA lists as not global that Python 3.11.9 (the last 3.11 with
#: installers) still calls global. 6to4 (2002::/16) tunnels to the IPv4 address
#: inside it, private ones included.
_NOT_GLOBAL = tuple(map(ipaddress.ip_network, ("192.0.0.0/24", "2002::/16", "3fff::/20")))


def _embedded_ipv4(
    address: Union[ipaddress.IPv4Address, ipaddress.IPv6Address],
) -> Optional[ipaddress.IPv4Address]:
    """The IPv4 address a NAT64 address stands for, else None."""
    if not isinstance(address, ipaddress.IPv6Address):
        return None
    for prefix in _NAT64_PREFIXES:
        if address in prefix:
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return None


def _is_public_address(
    address: Union[ipaddress.IPv4Address, ipaddress.IPv6Address],
) -> bool:
    # Classify by the address the packet actually reaches. This is not a
    # loosening: a NAT64 address wrapping 127.0.0.1 or 10.0.0.5 is refused for
    # exactly the same reason its bare form is, so the SSRF guarantee is
    # unchanged -- the wrapper cannot launder a private destination.
    embedded = _embedded_ipv4(address)
    if embedded is not None:
        return _is_public_address(embedded)
    if any(address in network for network in _NOT_GLOBAL):
        return False
    return bool(
        address.is_global
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_private
        and not address.is_multicast
        and not address.is_unspecified
        and not address.is_reserved
    )


def _normalize_peer_ip(value: str) -> str:
    """Normalize a connected-peer address to a bare IP string.

    Browser/CDP stacks report peers as ``[2606:4700::1]``, ``[2606:4700::1]:443``
    (bracketed IPv6, optional port), or ``1.2.3.4:443`` (IPv4 host:port).
    ``ipaddress.ip_address`` rejects brackets and ports, so strip them before
    parsing. Bare IPv6 (multiple colons, no brackets) is returned unchanged.
    """
    v = (value or "").strip()
    if v.startswith("["):
        end = v.find("]")
        if end != -1:
            return v[1:end]
    if v.count(":") == 1:  # IPv4 host:port (bare IPv6 has >1 colon)
        return v.split(":", 1)[0]
    return v


def normalize_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty string")
    if any(ord(char) < 32 for char in url):
        raise ValueError("URL contains control characters")

    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError("Only http and https URLs are allowed")
    if not parsed.hostname:
        raise ValueError("URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials in URLs are not allowed")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("URL contains an invalid port") from exc
    host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    display_host = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    netloc = display_host if port in {None, default_port} else f"{display_host}:{port}"

    raw_path = parsed.path or "/"
    trailing_slash = raw_path.endswith("/")
    path = posixpath.normpath(raw_path)
    if not path.startswith("/"):
        path = "/" + path
    if trailing_slash and path != "/":
        path += "/"
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    return scheme, parsed.hostname or "", parsed.port or (443 if scheme == "https" else 80)


def _host_header(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    display_host = f"[{host}]" if ":" in host else host
    default_port = 443 if parsed.scheme == "https" else 80
    return display_host if parsed.port in {None, default_port} else f"{display_host}:{parsed.port}"


def looks_like_rate_limit(response: Any) -> bool:
    """True when a refusal carries standard rate-limit signal headers, i.e. it
    means "not right now" rather than "not you".

    Many HTTP APIs signal an exhausted quota via ``Retry-After``
    (RFC 9110 §10.2.3) or the de-facto ``X-RateLimit-Remaining: 0`` convention
    even when they answer 401/403 instead of 429 -- api.github.com does this on
    EVERY path, /robots.txt included. Protocol-header based, not tied to any
    vendor or domain.

    API-33: this rule used to live as a private staticmethod on
    ``RobotsPolicy``, wired into exactly one consumer (how to interpret a
    robots.txt fetch). It belongs here, at the layer that decides what to DO
    about a refusal, so both consumers share one rule and cannot drift.
    ``RobotsPolicy._looks_like_rate_limit`` now delegates to this.
    """
    headers = getattr(response, "headers", None)
    if not headers:
        return False
    try:
        # Case-insensitively, because a plain ``dict`` (which is what
        # ``EgressResponse.headers`` and every test double are) is NOT the
        # case-insensitive mapping httpx hands back, and HTTP field names are
        # case-insensitive by RFC. Keying on one casing reads a real
        # ``retry-after`` as absent.
        lowered = {str(name).lower(): value for name, value in headers.items()}
        if lowered.get("retry-after"):
            return True
        remaining = lowered.get("x-ratelimit-remaining")
        if remaining is not None and str(remaining).strip() == "0":
            return True
    except Exception:  # noqa: BLE001 -- never let header parsing crash the fetch
        return False
    return False


#: The three Web Bot Auth headers. They are signed over the authority of ONE hop,
#: so they are stripped before every hop and the next hop re-signs.
_SIGNATURE_HEADERS = frozenset({"signature-agent", "signature-input", "signature"})

#: Process-wide request signer, set by the SDK when `HydraConfig.signature_agent`
#: is configured (see `web_bot_auth.configure`). EgressPolicy is constructed in
#: several places with no arguments -- the fetch ladder, compliance, MCP
#: admission, the action executor -- and they all sign the same identity, so the
#: default lives here rather than being threaded through four constructors.
_DEFAULT_REQUEST_SIGNER: Optional[Callable[[str], dict[str, str]]] = None


def set_default_request_signer(signer: Optional[Callable[[str], dict[str, str]]]) -> None:
    """Install (or, with None, remove) the process-wide Web Bot Auth signer."""
    global _DEFAULT_REQUEST_SIGNER
    _DEFAULT_REQUEST_SIGNER = signer


def _without_signature(headers: dict[str, str]) -> dict[str, str]:
    return {name: value for name, value in headers.items() if str(name).lower() not in _SIGNATURE_HEADERS}


#: Cookies for pooled httpx clients, filed under the LOGICAL hostname. The wire
#: URL carries the pinned IP, so httpx's own jar files every cookie under that
#: address and would replay one tenant's session to another sharing it.
_LOGICAL_COOKIES: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()


def _logical_cookie_header(client: Any, method: str, url: str) -> str:
    """The Cookie header this client's logical jar holds for *url*."""
    jar = _LOGICAL_COOKIES.get(client)
    if jar is None:
        return ""
    import httpx

    request = httpx.Request(method, url)
    jar.set_cookie_header(request)
    return str(request.headers.get("cookie", ""))


def _file_cookies(client: Any, response: Any, method: str, url: str, wire_url: str) -> None:
    """Store a response's cookies under its logical URL and drop the copies the
    client's own jar filed under the pinned address."""
    import httpx

    headers = getattr(response, "headers", None)
    if isinstance(headers, httpx.Headers) and "set-cookie" in headers:
        jar = _LOGICAL_COOKIES.get(client)
        if jar is None:
            jar = _LOGICAL_COOKIES[client] = httpx.Cookies()
        jar.extract_cookies(
            httpx.Response(200, headers=headers, request=httpx.Request(method, url))
        )
    pinned = urllib.parse.urlsplit(wire_url).hostname or ""
    own = client.cookies.jar
    for cookie in [c for c in own if c.domain.removesuffix(".local").strip("[]") == pinned]:
        own.clear(cookie.domain, cookie.path, cookie.name)


def _pinned_url(url: str, address: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    display_address = f"[{address}]" if ":" in address else address
    default_port = 443 if parsed.scheme == "https" else 80
    netloc = (
        display_address
        if parsed.port in {None, default_port}
        else f"{display_address}:{parsed.port}"
    )
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, "")
    )


def _failover_addresses(addresses: Iterable[str]) -> tuple[str, ...]:
    """The validated address set, interleaved by family (RFC 8305 s4).

    The resolver's order is authoritative and is preserved WITHIN each family,
    and its first entry stays first -- so for a single-family target, and for
    the overwhelmingly common case where the first address answers, nothing
    about the request changes. What this changes is the SECOND attempt.

    ``_resolve_addresses`` asks ``getaddrinfo`` with ``flags=0``, i.e. it does
    not request ``AI_ADDRCONFIG``, so the OS is never asked to drop a family
    this host cannot actually use. Measured on a dual-stack host, the AAAA
    leads for most real targets (en.wikipedia.org, www.cloudflare.com, and all
    sixteen of www.google.com's). On a deployment whose IPv6 route is broken --
    a container with an address but no transit, a CI runner, a corporate
    network -- trying the set in plain resolver order would spend a full
    connect timeout on EVERY AAAA before reaching the A record, and
    ``_MAX_ADDRESS_ATTEMPTS`` would run out first. Interleaving makes the
    second attempt the other family, so a dead stack costs exactly one timeout.
    """
    lead: list[str] = []
    other: list[str] = []
    lead_family: Optional[int] = None
    for value in addresses:
        family: int
        try:
            family = ipaddress.ip_address(value).version
        except ValueError:
            # Unreachable via ``evaluate`` (it refuses a set it cannot parse),
            # but a caller-built decision must not crash the send path.
            family = 0
        if lead_family is None:
            lead_family = family
        (lead if family == lead_family else other).append(value)

    ordered: list[str] = []
    for index in range(max(len(lead), len(other))):
        if index < len(lead):
            ordered.append(lead[index])
        if index < len(other):
            ordered.append(other[index])
    return tuple(ordered)


def _is_connect_failure(exc: BaseException) -> bool:
    """True when *exc* means the request was never delivered to a peer.

    THE SAFETY LINE for address failover. A connect-phase failure is the only
    kind that can be retried against another address unconditionally, because
    nothing was sent: a ``POST`` cannot have landed. Anything that happens
    AFTER the bytes go out -- a read timeout, a truncated response, a protocol
    error -- may mean the server acted, so it propagates untouched and the
    caller decides.

    Matched by class NAME rather than ``isinstance`` so this stays honest for
    the injected transports the tests and the fetch ladder use, and so
    ``egress.py`` keeps its lazy ``httpx`` import (httpx is imported inside
    ``_fetch_unbounded``, not at module scope).
    """
    names = {base.__name__ for base in type(exc).__mro__}
    if "ConnectError" in names or "ConnectTimeout" in names:
        return True
    if isinstance(exc, ConnectionRefusedError):
        return True
    return isinstance(exc, OSError) and exc.errno in _UNREACHABLE_ERRNOS


def _is_httpx_client(client: Any) -> bool:
    """Whether *client* is a real httpx client, so the streaming read applies.

    ⚠ NOT a feature check. The first version asked
    `callable(getattr(client, "stream", None))` and the FULL GATE caught it: the
    data-plane tests patch `httpx.AsyncClient` with an `AsyncMock`, which
    auto-creates every attribute, so `stream` was always present and always
    callable -- eight tests took the streaming path into a double that cannot
    stream. `isinstance(client, httpx.AsyncClient)` is no better, because those
    tests have replaced that very name with a mock, which is not a type.

    So this asks where the class came from: ``httpx.AsyncClient`` or a subclass
    of it. Only such a client pools connections and keeps a cookie jar, which is
    what `_send_pooled` isolates per host.
    """
    return any(
        cls.__name__ == "AsyncClient" and cls.__module__.split(".")[0] == "httpx"
        for cls in type(client).__mro__
    )


class EgressPolicy:
    def __init__(
        self,
        *,
        resolver: Optional[AddressResolver] = None,
        grant: Optional[EgressGrant] = None,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        user_agent: Optional[str] = None,
        request_signer: Optional[Callable[[str], dict[str, str]]] = None,
    ) -> None:
        self._resolver = resolver or self._resolve_addresses
        self._grant = grant if grant is not None else EgressGrant.from_env()
        self._max_redirects = max(0, int(max_redirects))
        self._user_agent = user_agent or DEFAULT_USER_AGENT
        # A per-instance signer overrides the process default; None means "use
        # whatever the SDK installed", looked up at request time so a policy
        # built before configuration still signs once the identity is set.
        self._request_signer = request_signer

    async def evaluate(self, url: str) -> EgressDecision:
        try:
            normalized = normalize_url(url)
        except ValueError as exc:
            return EgressDecision(False, EgressReason.INVALID_URL, str(url), detail=str(exc))

        parsed = urllib.parse.urlsplit(normalized)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host_granted = self._grant.grants_host(host)
        if host in _METADATA_HOSTS or host.endswith(".metadata.google.internal"):
            return EgressDecision(
                False,
                EgressReason.BLOCKED_METADATA,
                normalized,
                host=host,
                detail="cloud metadata targets are blocked",
            )

        try:
            literal = ipaddress.ip_address(host)
            address_strings: tuple[str, ...] = (str(literal),)
        except ValueError:
            try:
                resolved = self._resolver(host, port)
                if inspect.isawaitable(resolved):
                    resolved = await resolved
                address_strings = tuple(dict.fromkeys(str(value) for value in resolved))
            except Exception as exc:
                return EgressDecision(
                    False,
                    EgressReason.DNS_FAILURE,
                    normalized,
                    host=host,
                    detail=f"DNS resolution failed: {exc}",
                )

        if not address_strings:
            return EgressDecision(
                False,
                EgressReason.DNS_FAILURE,
                normalized,
                host=host,
                detail="DNS resolution returned no addresses",
            )

        parsed_addresses = []
        try:
            parsed_addresses = [ipaddress.ip_address(value) for value in address_strings]
        except ValueError as exc:
            return EgressDecision(
                False,
                EgressReason.DNS_FAILURE,
                normalized,
                host=host,
                resolved_addresses=address_strings,
                detail=f"resolver returned an invalid address: {exc}",
            )

        if port in _PERSON_ONLY_PORTS and not all(map(_is_public_address, parsed_addresses)):
            return EgressDecision(
                False,
                EgressReason.BLOCKED_ADDRESS,
                normalized,
                host=host,
                resolved_addresses=address_strings,
                detail="this local port serves the person only",
            )

        blocked = [
            address
            for address in parsed_addresses
            if not _is_public_address(address)
            and not host_granted
            and not self._grant.grants_address(address)
        ]
        if blocked:
            return EgressDecision(
                False,
                EgressReason.BLOCKED_ADDRESS,
                normalized,
                host=host,
                resolved_addresses=address_strings,
                detail=f"non-public address is not granted: {blocked[0]}",
            )
        reason = (
            EgressReason.EXPLICIT_GRANT
            if host_granted
            or any(self._grant.grants_address(address) for address in parsed_addresses)
            else EgressReason.ALLOWED_PUBLIC
        )
        return EgressDecision(
            True,
            reason,
            normalized,
            host=host,
            resolved_addresses=address_strings,
        )

    async def require(self, url: str) -> EgressDecision:
        decision = await self.evaluate(url)
        if not decision.allowed:
            raise EgressDenied(decision)
        return decision

    async def request(
        self,
        client: Any,
        method: str,
        url: str,
        *,
        prefer_get: bool = False,
        allow_cross_origin_mutation_redirect: bool = False,
        origin_bound_headers: Iterable[str] = (),
        **kwargs: Any,
    ) -> Any:
        response, _logical_url, _escalated = await self._request_tracked(
            client,
            method,
            url,
            prefer_get=prefer_get,
            allow_cross_origin_mutation_redirect=allow_cross_origin_mutation_redirect,
            origin_bound_headers=origin_bound_headers,
            **kwargs,
        )
        return response

    def _signed_for_hop(self, headers: dict[str, str], url: str) -> dict[str, str]:
        """The hop's headers with this identity's Web Bot Auth signature -- or
        without any signature at all.

        Signed over the hop's own `@authority`, so a previous hop's headers are
        stripped first and every redirect hop is signed afresh. A signing failure
        is logged and the request goes out unsigned, exactly as it did before
        signing existed -- identity must never be the reason a page is not
        fetched."""
        stripped = _without_signature(headers)
        signer = self._request_signer or _DEFAULT_REQUEST_SIGNER
        if signer is None:
            return stripped
        try:
            signature = signer(url)
        except Exception as exc:  # noqa: BLE001 - identity must never block a fetch
            logger.warning("web bot auth: signing %s failed (%s); sending unsigned", url, type(exc).__name__)
            return stripped
        if isinstance(signature, dict):
            stripped.update({str(k): str(v) for k, v in signature.items()})
        return stripped

    async def _request_tracked(
        self,
        client: Any,
        method: str,
        url: str,
        *,
        prefer_get: bool = False,
        allow_cross_origin_mutation_redirect: bool = False,
        origin_bound_headers: Iterable[str] = (),
        sleep: Optional[Callable[[float], Any]] = None,
        max_bytes: Optional[int] = None,
        **kwargs: Any,
    ) -> tuple[Any, str, bool]:
        """Same behavior as :meth:`request`, but also returns the final
        LOGICAL (pre-pin, hostname-carrying) URL the winning response was
        obtained from -- i.e. ``current_url`` from the redirect loop below,
        NEVER the DNS-pinned wire URL the request was physically sent to;
        plus a flag that is always False (no identity escalation; see
        ``EgressResponse.ua_escalated``).

        Connections and cookies of pooled httpx clients are isolated per
        logical host (:meth:`_send_pooled`), and a redirect to another origin
        keeps only :data:`_CROSS_ORIGIN_FORWARD_HEADERS`.

        BUG #2 fix: the wire request is (and must stay) pinned to a
        preflighted, resolved IP address for SSRF safety (``wire_url``
        below) -- that invariant is unchanged. But ``response.url`` (as
        seen by the underlying HTTP client) reflects that pinned-IP wire
        URL, not the hostname the caller/policy actually validated. Any
        caller that needs a URL to attribute the response to (provenance,
        markdown link resolution, ...) must use the LOGICAL url returned
        here instead of reading ``response.url`` directly.
        """
        current_method = method.upper()
        current_url = url
        request_kwargs = dict(kwargs)
        request_kwargs["follow_redirects"] = False
        extra_origin_headers = {str(name).lower() for name in origin_bound_headers}
        pooled = _is_httpx_client(client)
        left_origin = False
        # API-33 back-pressure budget. Both counters live OUTSIDE the redirect
        # loop, so a chain of redirecting hops cannot each spend a fresh 30s.
        rate_limit_retried = 0
        rate_limit_waited_seconds = 0.0

        for redirect_count in range(self._max_redirects + 1):
            decision = await self.require(current_url)
            current_url = decision.url
            if not decision.resolved_addresses:
                raise EgressDenied(
                    EgressDecision(
                        False,
                        EgressReason.DNS_FAILURE,
                        current_url,
                        host=decision.host,
                        detail="validated target has no address to pin",
                    )
                )
            logical_host = _host_header(current_url)
            headers = dict(request_kwargs.get("headers") or {})
            for name in list(headers):
                if str(name).lower() == "host":
                    headers.pop(name)
            headers["Host"] = logical_host
            if not any(str(name).lower() == "user-agent" for name in headers):
                headers["User-Agent"] = self._user_agent
            headers = self._signed_for_hop(headers, current_url)
            request_kwargs["headers"] = headers
            extensions = dict(request_kwargs.get("extensions") or {})
            if urllib.parse.urlsplit(current_url).scheme == "https":
                extensions["sni_hostname"] = decision.host
            request_kwargs["extensions"] = extensions
            send_kwargs = request_kwargs
            if pooled:
                # A pooled client gets this hop's cookies from the logical jar
                # and, once redirected off-origin, none of its own defaults.
                send_kwargs = dict(request_kwargs, _hydra_left_origin=left_origin)
                if not any(str(name).lower() == "cookie" for name in headers):
                    cookie = _logical_cookie_header(client, current_method, current_url)
                    if cookie:
                        send_kwargs["headers"] = {**headers, "Cookie": cookie}
            # One dead edge of a site is not a dead site. Every address in
            # ``decision.resolved_addresses`` has passed the SAME public-address
            # check (``evaluate`` denies the whole decision when any member of
            # the set fails it), so trying the next one after a refused
            # connection weakens nothing -- while pinning index 0 and stopping
            # there made a site's reachability depend on which of its equally
            # valid records the resolver happened to list first.
            response, wire_url = await self._send_first_reachable(
                client,
                current_method,
                current_url,
                decision,
                send_kwargs,
                prefer_get=prefer_get,
                max_bytes=max_bytes,
            )
            if pooled:
                _file_cookies(client, response, current_method, current_url, wire_url)

            # "Too Many Requests" is the one refusal that says exactly how to
            # succeed: wait, then ask again as the same identity. Without this
            # the 429 fell out of the static rung as a non-2xx, the ladder paid
            # for a full browser, and the rate limit was still there when it
            # arrived.
            #
            # API-33: a quota refusal does not always SAY 429. api.github.com
            # answers an exhausted quota with 401/403 + `Retry-After` /
            # `X-RateLimit-Remaining: 0` on every path; `looks_like_rate_limit`
            # (shared with RobotsPolicy) recognises them here, where the
            # decision about what to DO is made.
            #
            # BOUNDED because nobody is watching: at most
            # `_MAX_RATE_LIMIT_RETRIES` waits and `_MAX_RATE_LIMIT_WAIT_SECONDS`
            # of total back-pressure per request, after which the refusal is
            # returned as the refusal it is.
            while rate_limit_retried < _MAX_RATE_LIMIT_RETRIES and (
                self._should_wait_out_rate_limit(current_method, response)
            ):
                delay = self._retry_after_seconds(response)
                remaining_budget = _MAX_RATE_LIMIT_WAIT_SECONDS - rate_limit_waited_seconds
                delay = min(delay, remaining_budget)
                if delay <= 0:
                    break
                rate_limit_retried += 1
                rate_limit_waited_seconds += delay
                await (sleep or asyncio.sleep)(delay)
                response = await self._send(
                    client, current_method, wire_url, send_kwargs,
                    prefer_get=prefer_get, max_bytes=max_bytes,
                )
                if pooled:
                    _file_cookies(client, response, current_method, current_url, wire_url)

            status = int(getattr(response, "status_code", 0))
            location = getattr(response, "headers", {}).get("location")
            if status not in _REDIRECT_STATUSES or not location:
                return response, current_url, False
            if redirect_count >= self._max_redirects:
                raise EgressDenied(
                    EgressDecision(
                        False,
                        EgressReason.TOO_MANY_REDIRECTS,
                        current_url,
                        detail="redirect limit exceeded",
                    )
                )
            next_url = normalize_url(urllib.parse.urljoin(current_url, str(location)))
            current_origin = _origin(current_url)
            next_origin = _origin(next_url)
            cross_origin = current_origin != next_origin
            if current_origin[0] == "https" and next_origin[0] == "http":
                raise EgressDenied(
                    EgressDecision(
                        False,
                        EgressReason.TLS_DOWNGRADE,
                        next_url,
                        detail="HTTPS redirects may not downgrade to HTTP",
                    )
                )
            if (
                cross_origin
                and current_method in _MUTATING_METHODS
                and not allow_cross_origin_mutation_redirect
            ):
                raise EgressDenied(
                    EgressDecision(
                        False,
                        EgressReason.CROSS_ORIGIN_MUTATION_REDIRECT,
                        next_url,
                        detail="cross-origin mutation redirect requires explicit policy",
                    )
                )
            current_url = next_url
            if status == 303 or (status in {301, 302} and current_method == "POST"):
                current_method = "GET"
                request_kwargs.pop("json", None)
                request_kwargs.pop("content", None)
                request_kwargs.pop("data", None)
            if cross_origin:
                left_origin = True
                headers = dict(request_kwargs.get("headers") or {})
                request_kwargs["headers"] = {
                    name: value
                    for name, value in headers.items()
                    if str(name).lower() in _CROSS_ORIGIN_FORWARD_HEADERS
                    and str(name).lower() not in extra_origin_headers
                }
                # Credentials and query parameters were addressed to the first
                # origin. The redirect target gets the Location URL as it is.
                dropped = ["params", "auth", "cookies", "extensions"]
                if current_method not in _MUTATING_METHODS:
                    dropped += ["json", "content", "data", "files"]
                for key in dropped:
                    request_kwargs.pop(key, None)

        raise EgressDenied(
            EgressDecision(
                False,
                EgressReason.TOO_MANY_REDIRECTS,
                current_url,
                detail="redirect limit exceeded",
            )
        )

    async def _send_first_reachable(
        self,
        client: Any,
        method: str,
        current_url: str,
        decision: EgressDecision,
        request_kwargs: dict[str, Any],
        *,
        prefer_get: bool,
        max_bytes: Optional[int] = None,
    ) -> tuple[Any, str]:
        """Send on the first VALIDATED address that accepts a connection.

        Returns the response and the wire URL that produced it, so the hop's
        onward re-sends (the rate-limit back-pressure) stay on the edge that
        actually answered rather than going back to a dead one.

        THE BOUNDS, none of which this may move:

        * every candidate is a member of ``decision.resolved_addresses``, and
          that whole set has already passed the public-address check --
          ``evaluate`` refuses the entire decision when ANY member of it is
          non-public, so there is no such thing as a partly-trusted set here.
          A failover therefore never reaches an address the SSRF check did not
          clear, and it never falls back to the unpinned hostname.
        * every attempt is pinned by ``_pinned_url`` exactly as the single
          attempt was, and carries the same ``Host`` header and SNI, so the
          origin sees an identical request from an identical identity.
        * only ``_is_connect_failure`` moves to the next address. Anything that
          could mean the request was DELIVERED propagates immediately -- a
          retried ``POST`` that already landed is a worse outcome than a failed
          fetch.
        * bounded by ``_MAX_ADDRESS_ATTEMPTS``, so this terminates.
        """
        candidates = _failover_addresses(decision.resolved_addresses)[
            :_MAX_ADDRESS_ATTEMPTS
        ]
        if not candidates:
            raise EgressDenied(
                EgressDecision(
                    False,
                    EgressReason.DNS_FAILURE,
                    current_url,
                    host=decision.host,
                    detail="validated target has no address to pin",
                )
            )
        last_error: Optional[BaseException] = None
        for address in candidates:
            wire_url = _pinned_url(current_url, address)
            try:
                response = await self._send(
                    client, method, wire_url, request_kwargs,
                    prefer_get=prefer_get, max_bytes=max_bytes,
                )
            except Exception as exc:  # noqa: BLE001 -- re-raised below unless it is a connect failure
                if not _is_connect_failure(exc):
                    raise
                last_error = exc
                continue
            return response, wire_url
        assert last_error is not None  # the loop body either returns or sets it
        raise last_error

    @staticmethod
    async def _send(
        client: Any,
        method: str,
        wire_url: str,
        request_kwargs: dict[str, Any],
        *,
        prefer_get: bool,
        max_bytes: Optional[int] = None,
    ) -> Any:
        """Issue one request on the already-pinned *wire_url*.

        ``max_bytes`` bounds what is READ, not what is returned -- see
        ``_read_bounded``. A real httpx client goes through
        :meth:`_send_pooled`; test doubles and other clients are called
        directly, as before.
        """
        if _is_httpx_client(client):
            return await EgressPolicy._send_pooled(
                client, method, wire_url, request_kwargs, max_bytes=max_bytes
            )
        if method == "GET" and prefer_get and callable(getattr(client, "get", None)):
            return await client.get(wire_url, **request_kwargs)
        return await client.request(method, wire_url, **request_kwargs)

    @staticmethod
    async def _send_pooled(
        client: Any,
        method: str,
        wire_url: str,
        request_kwargs: dict[str, Any],
        *,
        max_bytes: Optional[int] = None,
    ) -> Any:
        """One request through an httpx client that shares nothing across hosts.

        The URL names the pinned IP, so the client's pool and cookie jar cannot
        tell two hosts behind one address apart. Therefore: only the Cookie
        header given in *request_kwargs* is sent (the caller fills it from the
        logical jar), and ``Connection: close`` retires the TLS session after
        one exchange, so another host never rides a handshake whose certificate
        was checked for this one. (HTTP/2 multiplexing would need more; Hydra
        never enables it.) After an off-origin redirect, client-level default
        headers, params and auth are dropped too.
        """
        import httpx

        kwargs = dict(request_kwargs)
        left_origin = kwargs.pop("_hydra_left_origin", False)
        kwargs.pop("follow_redirects", None)
        auth = kwargs.pop("auth", httpx.USE_CLIENT_DEFAULT)
        headers = kwargs.get("headers") or {}
        cookie = next(
            (str(v) for k, v in headers.items() if str(k).lower() == "cookie"), None
        )
        per_call = kwargs.pop("cookies", None)
        if cookie is None and per_call:
            cookie = "; ".join(f"{c.name}={c.value}" for c in httpx.Cookies(per_call).jar)
        request = client.build_request(method, wire_url, **kwargs)
        request.headers.pop("cookie", None)
        if cookie:
            request.headers["Cookie"] = cookie
        request.headers["Connection"] = "close"
        if left_origin:
            auth = None
            keep = (
                _CROSS_ORIGIN_FORWARD_HEADERS
                | _SIGNATURE_HEADERS
                | {"host", "connection", "content-length", "transfer-encoding"}
                | {"cookie"}  # only the new host's own, from the logical jar
            )
            for name in [n for n in request.headers if n.lower() not in keep]:
                del request.headers[name]
            request.url = httpx.URL(wire_url)
        response = await client.send(
            request, auth=auth, follow_redirects=False, stream=max_bytes is not None
        )
        if max_bytes is None:
            return response
        return await EgressPolicy._read_bounded(response, max_bytes=max_bytes)

    @staticmethod
    async def _read_bounded(response: Any, *, max_bytes: int) -> Any:
        """Read a streamed response only as far as the cap allows.

        THE DEFECT THIS EXISTS FOR. ``_fetch_unbounded`` did
        ``bytes(response.content[:limit])``, and ``.content`` means httpx has
        ALREADY pulled the entire body into memory -- so the cap bounded what
        the caller was HANDED and never what was allocated. A hostile host
        could force an allocation bounded only by ``_DOCUMENT_TOTAL_TIMEOUT_SECONDS``
        times its own bandwidth, on every request, and the static rung asks for
        a 32 MB cap.

        MEASURED LIVE on https://www.python.org/ftp/python/3.12.0/Python-3.12.0.tgz
        (~26 MB) under a 1 MB cap, ``tracemalloc`` peak: **57.4 MB** -- more than
        twice the body, because it is buffered and then copied -- for a
        1,000,000-byte result. A 537-byte control peaked at 0.2 MB.

        READS ONE BYTE PAST THE CAP, deliberately. The caller decides truncation
        with ``len(content) > limit``, so that extra byte IS the evidence there
        was more; without it a body that is exactly the cap would be
        indistinguishable from one that was cut. Keeping that decision with its
        existing owner is why this returns a response rather than a flag.

        The synthesized response drops ``Content-Encoding`` and
        ``Content-Length``: ``aiter_bytes`` yields DECODED bytes, so carrying the
        original encoding header would make any later read try to decode an
        already-decoded body, and the original length would simply be a lie about
        the bytes present. Nothing in the tree reads either header (grepped).

        A client without ``stream`` (a test double) keeps the buffered path in
        ``_send`` -- the bound is best-effort at that seam, and pretending
        otherwise would only move the breakage.
        """
        import httpx

        limit = max(0, int(max_bytes))
        collected = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                collected.extend(chunk)
                if len(collected) > limit:
                    del collected[limit + 1:]
                    break
            headers = httpx.Headers(
                [
                    (name, value)
                    for name, value in response.headers.multi_items()
                    if name.lower() not in {"content-encoding", "content-length"}
                ]
            )
            return httpx.Response(
                status_code=int(response.status_code),
                headers=headers,
                content=bytes(collected),
                request=response.request,
            )
        finally:
            await response.aclose()

    @staticmethod
    def _should_wait_out_rate_limit(method: str, response: Any) -> bool:
        """True for a quota refusal on a request that is safe to re-send.

        A quota refusal on a write can mean the write LANDED and a limiter
        downstream shaped the response, so only idempotent reads are retried.

        API-33: 429 is the honest form; the de-facto form is 401/403 carrying
        ``Retry-After`` or ``X-RateLimit-Remaining: 0`` (api.github.com). Both
        mean "not right now", and only the second was invisible here.
        """
        if method not in _RESEND_SAFE_METHODS:
            return False
        status = int(getattr(response, "status_code", 0))
        if status == 429:
            return True
        return status in _QUOTA_REFUSAL_STATUSES and looks_like_rate_limit(response)

    @staticmethod
    def _retry_after_seconds(response: Any) -> float:
        """How long the host asked us to wait, bounded.

        ``Retry-After`` is either a delta in seconds or an HTTP-date. A hostile
        or broken value must not park a run for an hour, and a host with no
        opinion still deserves a pause rather than an instant re-ask.
        """
        raw = ""
        for name, value in (getattr(response, "headers", {}) or {}).items():
            if str(name).lower() == "retry-after":
                raw = str(value).strip()
                break
        seconds = _DEFAULT_RATE_LIMIT_PAUSE_SECONDS
        if raw:
            try:
                seconds = float(int(raw))
            except ValueError:
                parsed = parsedate_to_datetime(raw)
                if parsed is not None:
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    seconds = (parsed - datetime.now(timezone.utc)).total_seconds()
        return float(min(max(seconds, 0.0), _MAX_RETRY_AFTER_SECONDS))

    async def fetch(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        content: Optional[bytes] = None,
        max_bytes: int = 2_000_000,
        timeout: float = 10.0,
        total_timeout: Optional[float] = None,
    ) -> EgressResponse:
        """Perform a bounded HTTP request through the pinned egress path.

        DOC-43. *timeout* is httpx's PER-OPERATION budget -- connect, and the
        longest gap between two received chunks. It is not, and never was, a
        bound on how long the request may take: a host trickling sixteen bytes
        every two seconds satisfies a 10s read timeout indefinitely, and
        measured against exactly such a server this call returned after 61.3
        seconds. *total_timeout* is the bound on the whole request, redirect
        chain included, and it defaults to a multiple of *timeout* so that
        EVERY caller gets one rather than only the callers that remembered.

        BUG #2 fix: ``EgressResponse.url`` (and therefore every downstream
        consumer -- ``Provenance.source_url``, the fetch ladder's markdown
        link resolution base) is the LOGICAL (hostname-carrying, pre-pin)
        URL the caller/policy actually validated -- NEVER the DNS-pinned
        wire URL (``https://<resolved-ip>/...``) the request was physically
        sent to. The wire request itself stays pinned to the resolved IP
        (see ``_request_tracked``/``_pinned_url``) -- that SSRF defense is
        unchanged; only the *reported* url is corrected.
        """
        bound = (
            float(total_timeout)
            if total_timeout is not None
            else max(float(timeout), 0.0) * DEFAULT_TOTAL_TIMEOUT_MULTIPLIER
        )
        began = time.monotonic()
        try:
            return await asyncio.wait_for(
                self._fetch_unbounded(
                    method,
                    url,
                    headers=headers,
                    content=content,
                    max_bytes=max_bytes,
                    timeout=timeout,
                ),
                timeout=bound if bound > 0 else None,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            elapsed = time.monotonic() - began
            # ``wait_for``'s own timeout and a TimeoutError raised INSIDE the
            # request (a DNS resolve, say) arrive as the same type, and
            # relabelling the second one as "you hit the total bound" would be a
            # confident wrong diagnosis. Only a failure that actually reached the
            # deadline gets the deadline's name.
            if bound <= 0 or elapsed < bound * 0.9:
                raise
            # Say which bound stopped it. A bare "timed out" against a host that
            # never stalled reads like a network fault; it is a policy decision.
            raise EgressTimeout(
                f"{method} {url} exceeded its {bound:g}s total request bound "
                f"(per-read timeout was {timeout:g}s and was never tripped)"
            ) from exc

    async def _fetch_unbounded(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]],
        content: Optional[bytes],
        max_bytes: int,
        timeout: float,
    ) -> EgressResponse:
        """``fetch`` without the total bound -- never call this directly."""
        import httpx

        async with httpx.AsyncClient(
            follow_redirects=False,
            timeout=timeout,
            trust_env=False,
        ) as client:
            # The cap goes DOWN, before the body comes back: passing it here
            # is what makes it bound the allocation instead of just trimming
            # something already paid for. `_read_bounded` returns at most
            # `limit + 1` bytes, so the two lines below are unchanged and still
            # report truncation honestly.
            limit = max(0, int(max_bytes))
            response, logical_url, ua_escalated = await self._request_tracked(
                client,
                method,
                url,
                headers=headers or {},
                content=content,
                max_bytes=limit,
            )
            body = bytes(response.content[:limit])
            return EgressResponse(
                status_code=int(response.status_code),
                headers={str(k): str(v) for k, v in response.headers.items()},
                body=body,
                url=logical_url,
                truncated=len(response.content) > limit,
                ua_escalated=ua_escalated,
            )

    def verify_peer(
        self,
        decision: EgressDecision,
        peer_address: str,
    ) -> None:
        """Reject a browser response whose connected peer cannot be trusted.

        A peer matching the pre-resolved address set is always accepted.
        Otherwise, a peer that is itself a *public* address (not private,
        loopback, link-local, multicast, unspecified, or reserved) is also
        tolerated: legitimate CDN/anycast edges routinely serve a browser
        connection from a different public IP than the one Hydra
        pre-resolved for the SSRF check, and hard-failing on that alone is a
        false positive, not a security finding. The SSRF-relevant case --
        the browser having been steered to a private/loopback/link-local/
        metadata/reserved address -- still raises unconditionally.
        """
        try:
            parsed_peer = ipaddress.ip_address(_normalize_peer_ip(peer_address))
        except ValueError as exc:
            raise EgressIndeterminate(
                EgressDecision(
                    False,
                    EgressReason.PEER_MISMATCH,
                    decision.url,
                    host=decision.host,
                    resolved_addresses=decision.resolved_addresses,
                    detail=f"browser reported an invalid peer address: {exc}",
                )
            ) from exc
        allowed_peers = {
            ipaddress.ip_address(_normalize_peer_ip(value))
            for value in decision.resolved_addresses
        }
        if parsed_peer in allowed_peers:
            return
        if _is_public_address(parsed_peer):
            # Differing public edge (CDN/anycast) -- not an SSRF risk.
            return
        raise EgressIndeterminate(
            EgressDecision(
                False,
                EgressReason.PEER_MISMATCH,
                decision.url,
                host=decision.host,
                resolved_addresses=decision.resolved_addresses,
                detail=f"browser connected to unvalidated peer {parsed_peer}",
            )
        )

    @staticmethod
    async def _resolve_addresses(
        host: str, port: int, *, dns_timeout: float = 5.0
    ) -> Iterable[str]:
        # NO HOSTNAME IS SPECIAL. This resolver used to short-circuit
        # `example.com` and every `*.example.com` to a hardcoded
        # ("93.184.216.34",) -- the domain's RETIRED pre-Cloudflare address. The
        # effect was that Hydra could not reach the one hostname every piece of
        # documentation on the internet uses, including its own README's
        # quickstart. MEASURED live:
        #
        #     curl https://example.com/    ->  200 in 0.55s
        #     getaddrinfo(example.com,443) ->  2606:4700:9ae5:..., 172.66.147.243,
        #                                      104.20.23.154
        #     EgressPolicy().fetch(...)    ->  ConnectTimeout after 10.5s,
        #                                      wire url https://93.184.216.34/
        #
        # and because the hardcoded tuple held exactly ONE address,
        # `_failover_addresses` had nothing to fall back to, so there was never a
        # second attempt. Every probe against that host paid the full connect
        # timeout: H1 managed FOUR probes in its 18s budget and
        # `hydra tools list https://example.com` took 64 SECONDS to describe a
        # 1.2 KB page.
        #
        # The suites that assert the DNS-pinned wire url now stub a resolver of
        # their own instead of treating this branch as ground truth -- which is
        # what kept the hack alive, since it was load-bearing for its own tests.
        loop = asyncio.get_running_loop()
        # DNS resolution must never be allowed to hang indefinitely -- a
        # stalled/unreachable resolver would otherwise stall every caller
        # (compile()/scrape()/etc.) with no bound. asyncio.wait_for enforces
        # a hard ceiling; a timeout surfaces as a normal DNS_FAILURE decision
        # via evaluate()'s existing exception handling, not a hang.
        records = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=dns_timeout,
        )
        return tuple(dict.fromkeys(record[4][0] for record in records))
