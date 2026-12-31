"""Which addresses Hydra may connect to (§16.2; SAF-13, SAF-14).

Why: every address a name resolves to must be public (NAT64 and mapped forms
unwrapped) unless the person allowed that host, and the connection goes to the
address that was checked, so a second lookup cannot redirect it. The first
Hydra's classifier is reused. Added here: an explicit allow-list (no
environment variable grants anything), ``host:port`` entries, and cloud
metadata addresses that no entry can open.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from ..ports import EgressRefused
from ..netpolicy import EgressGrant, EgressPolicy, _embedded_ipv4, _failover_addresses

__all__ = ["AddressGuard", "AllowList", "Resolver", "is_loopback_host"]

Resolver = Callable[[str, int], "Iterable[str] | Awaitable[Iterable[str]]"]
_Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Instance metadata and platform agents: credentials live here, so never allowed.
_METADATA = frozenset(map(ipaddress.ip_address, (
    "169.254.169.254", "169.254.170.2", "169.254.170.23", "100.100.100.200", "168.63.129.16",
    "192.0.0.192", "fd00:ec2::254", "fd00:ec2::23", "fd20:ce::254",
)))


def is_loopback_host(host: str) -> bool:
    """``localhost`` or any literal loopback address: a secret sent to it stays on this machine."""

    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host == "localhost"


def _is_metadata(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        inner = address.ipv4_mapped or _embedded_ipv4(address) or address.sixtofour
        if inner is not None:
            return inner in _METADATA
    return address in _METADATA


@dataclass(frozen=True)
class AllowList:
    """The person's named private destinations. Empty by default."""

    hosts: frozenset[str] = frozenset()  # any port
    endpoints: frozenset[tuple[str, int]] = frozenset()
    networks: tuple[_Network, ...] = ()

    @classmethod
    def of(cls, *entries: str) -> AllowList:
        """Entries are ``host``, ``host:port``, ``[v6]:port`` or a CIDR network."""

        hosts: set[str] = set()
        endpoints: set[tuple[str, int]] = set()
        networks: list[_Network] = []
        for entry in entries:
            text = entry.strip().lower()
            if "/" in text:
                networks.append(ipaddress.ip_network(text, strict=False))
            elif text.startswith("[") and "]:" in text:
                host, _, port = text[1:].partition("]:")
                endpoints.add((host, int(port)))
            elif text.count(":") == 1:
                host, _, port = text.partition(":")
                endpoints.add((host.rstrip("."), int(port)))
            elif text:
                hosts.add(text.strip("[]").rstrip("."))
        return cls(frozenset(hosts), frozenset(endpoints), tuple(networks))

    def names(self, host: str, port: int) -> bool:
        return host in self.hosts or (host, port) in self.endpoints


class AddressGuard:
    """Resolve once, check every address, hand back only checked addresses."""

    def __init__(self, allow: AllowList | None = None, *, resolver: Resolver | None = None) -> None:
        self.allow = allow or AllowList()
        self._resolver = resolver

    async def addresses(self, host: str, port: int) -> tuple[str, ...]:
        """Checked addresses for ``host:port`` in connection order, or :class:`EgressRefused`."""

        host = host.strip("[]").rstrip(".").lower()
        granted = frozenset({host}) if self.allow.names(host, port) else frozenset()
        policy = EgressPolicy(resolver=self._resolver,
                              grant=EgressGrant(hosts=granted, networks=self.allow.networks))
        netloc = f"[{host}]" if ":" in host else host
        decision = await policy.evaluate(f"http://{netloc}:{port}/")
        if not decision.allowed:
            raise EgressRefused(f"{host}:{port} refused: {decision.detail or decision.reason.value}")
        if any(_is_metadata(ipaddress.ip_address(a)) for a in decision.resolved_addresses):
            raise EgressRefused(f"{host}:{port} refused: cloud metadata addresses are never allowed")
        return _failover_addresses(decision.resolved_addresses)
