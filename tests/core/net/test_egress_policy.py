from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from hydra_aci.core.netpolicy import EgressGrant, EgressPolicy, EgressReason, normalize_url


async def public_resolver(host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("HTTPS://Example.COM:443/a/../b#fragment", "https://example.com/b"),
        ("http://example.com:80", "http://example.com/"),
        ("https://example.com/a%20b?q=one", "https://example.com/a%20b?q=one"),
    ],
)
def test_normalize_url_returns_canonical_http_url(raw: str, expected: str) -> None:
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://user:password@example.com/",
        "https:///missing-host",
    ],
)
def test_normalize_url_rejects_unsafe_or_malformed_urls(url: str) -> None:
    with pytest.raises(ValueError):
        normalize_url(url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.8/",
        "http://224.0.0.1/",
        "http://0.0.0.0/",
        "http://192.0.2.1/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[ff02::1]/",
        "http://[::]/",
    ],
)
async def test_policy_denies_non_public_literal_addresses(url: str) -> None:
    decision = await EgressPolicy(resolver=public_resolver).evaluate(url)

    assert decision.allowed is False
    assert decision.reason is EgressReason.BLOCKED_ADDRESS
    assert decision.resolved_addresses


@pytest.mark.asyncio
async def test_policy_denies_cloud_metadata_hostname_before_dns() -> None:
    resolver = AsyncMock(return_value=["93.184.216.34"])

    decision = await EgressPolicy(resolver=resolver).evaluate(
        "http://metadata.google.internal/computeMetadata/v1/"
    )

    assert decision.allowed is False
    assert decision.reason is EgressReason.BLOCKED_METADATA
    resolver.assert_not_awaited()


@pytest.mark.asyncio
async def test_policy_denies_hostname_when_any_resolution_is_private() -> None:
    async def mixed_resolver(_host: str, _port: int) -> list[str]:
        return ["93.184.216.34", "10.1.2.3"]

    decision = await EgressPolicy(resolver=mixed_resolver).evaluate(
        "https://example.com/data"
    )

    assert decision.allowed is False
    assert decision.reason is EgressReason.BLOCKED_ADDRESS
    assert decision.resolved_addresses == ("93.184.216.34", "10.1.2.3")


@pytest.mark.asyncio
async def test_policy_allows_explicit_host_and_network_grants() -> None:
    async def private_resolver(_host: str, _port: int) -> list[str]:
        return ["10.2.3.4"]

    host_grant = EgressPolicy(
        resolver=private_resolver,
        grant=EgressGrant(hosts=frozenset({"internal.example"})),
    )
    network_grant = EgressPolicy(
        resolver=private_resolver,
        grant=EgressGrant.from_values(networks=["10.0.0.0/8"]),
    )

    host_decision = await host_grant.evaluate("https://internal.example/api")
    network_decision = await network_grant.evaluate("https://service.example/api")

    assert host_decision.allowed is True
    assert host_decision.reason is EgressReason.EXPLICIT_GRANT
    assert network_decision.allowed is True
    assert network_decision.reason is EgressReason.EXPLICIT_GRANT
