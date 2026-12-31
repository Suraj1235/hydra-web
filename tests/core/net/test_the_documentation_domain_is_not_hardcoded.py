"""example.com must resolve like any other host.

`EgressPolicy._resolve_addresses` short-circuited the RFC 2606 documentation
domain to a hardcoded literal:

    if host == "example.com" or host.endswith(".example.com"):
        return ("93.184.216.34",)

That address is example.com's RETIRED pre-Cloudflare IP. It stopped answering
when the domain moved behind Cloudflare, so the effect was that Hydra could not
reach the one hostname every piece of documentation on the internet uses --
including Hydra's own README quickstart.

MEASURED, live:

    curl https://example.com/                    ->  200 in 0.55s
    getaddrinfo('example.com', 443)              ->  2606:4700:9ae5:...,
                                                     172.66.147.243, 104.20.23.154
    EgressPolicy().fetch('GET','https://example.com/')
                                                 ->  ConnectTimeout after 10.5s
                                                     wire url: https://93.184.216.34/

and because the hardcoded tuple holds exactly ONE address, `_failover_addresses`
had nothing to fall back to -- so there was no second attempt, ever.

The blast radius was not just one fetch. Every probe against that host paid the
full connect timeout, so H1's discovery managed **four probes in 18 seconds** and
blew its whole budget, and `hydra tools list https://example.com` took **64
seconds** to describe a 1.2 KB page.

⚠ WHY THE TESTS DID NOT CATCH IT. Several suites assert the DNS-pinned wire URL
equals `https://93.184.216.34/...` -- a real and valuable property, pinned
against the WRONG oracle: they took the production short-circuit as ground truth
instead of stubbing a resolver of their own. So the hack was load-bearing for its
own tests, which is exactly how a hardcode survives. Those suites now stub
`_resolve_addresses` themselves and their assertions are unchanged.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from hydra_aci.core.netpolicy import EgressPolicy

_RETIRED = "93.184.216.34"


@pytest.mark.asyncio
async def test_the_documentation_domain_goes_through_dns() -> None:
    """THE MEASURED CASE: resolution must ASK, not answer from a constant."""
    loop = asyncio.get_running_loop()
    asked: list[tuple] = []
    real = loop.getaddrinfo

    async def _spy(host, port, *a, **kw):
        asked.append((host, port))
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", port)),
        ]

    loop.getaddrinfo = _spy  # type: ignore[method-assign]
    try:
        addresses = tuple(
            await EgressPolicy._resolve_addresses("example.com", 443)
        )
    finally:
        loop.getaddrinfo = real  # type: ignore[method-assign]

    assert asked == [("example.com", 443)], (
        "example.com was answered from a hardcoded constant instead of DNS"
    )
    assert addresses == ("203.0.113.7",)
    assert _RETIRED not in addresses


@pytest.mark.asyncio
async def test_a_subdomain_is_not_short_circuited_either() -> None:
    """The branch caught every `*.example.com` too, which is what made the
    api.example.com fixtures in other suites 'work'."""
    loop = asyncio.get_running_loop()
    asked: list[tuple] = []
    real = loop.getaddrinfo

    async def _spy(host, port, *a, **kw):
        asked.append((host, port))
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", port)),
        ]

    loop.getaddrinfo = _spy  # type: ignore[method-assign]
    try:
        addresses = tuple(
            await EgressPolicy._resolve_addresses("api.example.com", 443)
        )
    finally:
        loop.getaddrinfo = real  # type: ignore[method-assign]

    assert asked == [("api.example.com", 443)]
    assert addresses == ("203.0.113.9",)


@pytest.mark.asyncio
async def test_every_resolved_address_is_offered_for_failover() -> None:
    """THE BOUND that the hardcode quietly removed: one address means no second
    attempt. A dual-stack host must hand back everything it resolved, so
    `_failover_addresses` has something to fail over TO."""
    loop = asyncio.get_running_loop()
    real = loop.getaddrinfo

    async def _spy(host, port, *a, **kw):
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.8", port)),
        ]

    loop.getaddrinfo = _spy  # type: ignore[method-assign]
    try:
        addresses = tuple(
            await EgressPolicy._resolve_addresses("example.com", 443)
        )
    finally:
        loop.getaddrinfo = real  # type: ignore[method-assign]

    assert len(addresses) == 3, addresses
    assert "2001:db8::1" in addresses and "203.0.113.7" in addresses


def test_the_retired_address_is_gone_from_the_resolver() -> None:
    """Stated as source, deliberately: a hardcoded production DNS answer is the
    kind of thing that gets re-added 'just for tests', and the next person should
    have to delete this test on purpose."""
    import inspect

    # CODE ONLY. The comments there deliberately name example.com and the
    # retired address, because the next reader needs to know what was removed
    # and why -- so this checks the statements, not the prose.
    code = " ".join(
        line
        for line in inspect.getsource(EgressPolicy._resolve_addresses).splitlines()
        if not line.lstrip().startswith("#")
    )

    assert _RETIRED not in code, (
        "a hardcoded address is back in the production resolver"
    )
    for special_case in ('host == "example.com"', '.endswith(".example.com")'):
        assert special_case not in code, (
            f"the production resolver special-cases a hostname again: {special_case}"
        )
