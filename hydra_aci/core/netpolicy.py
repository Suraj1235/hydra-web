"""Which addresses may be connected to: URL normalisation, DNS, public-address and grant checks.

Why here: the core's egress, proxy, commit gate and the person's screens all
ask the same questions of an address, so one module answers them.
"""

from __future__ import annotations

import asyncio
import errno
import inspect
import ipaddress
import posixpath
import socket
import urllib.parse
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, Optional, Union

AddressResolver = Callable[
    [str, int],
    Union[Iterable[str], Awaitable[Iterable[str]]],
]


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

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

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

    def grants_host(self, host: str) -> bool:
        normalized = host.rstrip(".").lower()
        return normalized in self.hosts

    def grants_address(self, address: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]) -> bool:
        return any(address in network for network in self.networks)


#: Loopback ports Hydra serves to the person (the approval page, the UI) or uses as its browser's proxy, all
#: bound to 127.0.0.1. Its own fetches and browser navigations never reach them, whatever the grant says: a
#: tool call must not be able to answer a question meant for the person.
_PERSON_ONLY_PORTS: set[int] = set()
#: Addresses that connect to a listener on 127.0.0.1. Another 127.x address is another socket: a local site
#: that happens to use the same port number there is not the person's page.
_REACHES_LOOPBACK = frozenset(map(ipaddress.ip_address, ("127.0.0.1", "0.0.0.0", "::", "::1", "::ffff:127.0.0.1",
                                                          "::ffff:0.0.0.0")))


def reserve_person_only_port(port: int) -> None:
    _PERSON_ONLY_PORTS.add(int(port))


def release_person_only_port(port: int) -> None:
    _PERSON_ONLY_PORTS.discard(int(port))


def is_person_only_url(url: Any) -> bool:
    """True for a page on a person-only port, however 127.0.0.1 is written."""
    if not _PERSON_ONLY_PORTS:
        return False
    try:
        parsed = urllib.parse.urlsplit(str(url))
        if parsed.port not in _PERSON_ONLY_PORTS:
            return False
        host = (parsed.hostname or "").rstrip(".")
        if host == "localhost" or host.endswith(".localhost"):
            return True
        try:
            address = ipaddress.ip_address(host)
        except ValueError:  # "127.1", "2130706433": forms only the C library reads
            address = ipaddress.ip_address(socket.inet_aton(host))
        return address in _REACHES_LOOPBACK
    except (ValueError, OSError):
        return False


_METADATA_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata.azure.internal",
        "instance-data",
        "instance-data.ec2.internal",
    }
)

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


def looks_like_rate_limit(response: Any) -> bool:
    """True when a refusal carries standard rate-limit signal headers, i.e. it
    means "not right now" rather than "not you".

    Many HTTP APIs signal an exhausted quota via ``Retry-After``
    (RFC 9110 §10.2.3) or the de-facto ``X-RateLimit-Remaining: 0`` convention
    even when they answer 401/403 instead of 429 -- api.github.com does this on
    EVERY path, /robots.txt included. Protocol-header based, not tied to any
    vendor or domain.
    """
    headers = getattr(response, "headers", None)
    if not headers:
        return False
    try:
        # Case-insensitively, because a plain ``dict`` is NOT the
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
    ``the attempts would run out first. Interleaving makes the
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

    Matched by class NAME rather than ``isinstance``, so ``httpx`` and
    ``httpcore`` errors and the tests' stand-ins are all recognised.
    """
    names = {base.__name__ for base in type(exc).__mro__}
    if "ConnectError" in names or "ConnectTimeout" in names:
        return True
    if isinstance(exc, ConnectionRefusedError):
        return True
    return isinstance(exc, OSError) and exc.errno in _UNREACHABLE_ERRNOS


class EgressPolicy:
    def __init__(
        self,
        *,
        resolver: Optional[AddressResolver] = None,
        grant: Optional[EgressGrant] = None,
    ) -> None:
        self._resolver = resolver or self._resolve_addresses
        self._grant = grant if grant is not None else EgressGrant()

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

        if port in _PERSON_ONLY_PORTS and any(a in _REACHES_LOOPBACK for a in parsed_addresses):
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

    @staticmethod
    async def _resolve_addresses(
        host: str, port: int, *, dns_timeout: float = 5.0
    ) -> Iterable[str]:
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
