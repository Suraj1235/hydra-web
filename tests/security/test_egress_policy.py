from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.egress import (
    DEFAULT_USER_AGENT,
    EgressDenied,
    EgressGrant,
    EgressPolicy,
    EgressReason,
    normalize_url,
)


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


class FakeResponse:
    def __init__(self, status_code: int, location: str | None = None) -> None:
        self.status_code = status_code
        self.headers = {"location": location} if location else {}
        self.text = "ok"


class RedirectingClient:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def request(self, _method: str, url: str, **_kwargs: object) -> FakeResponse:
        self.calls.append(url)
        if len(self.calls) == 1:
            return FakeResponse(302, "https://127.0.0.1/admin")
        return FakeResponse(200)


@pytest.mark.asyncio
async def test_request_revalidates_each_redirect_target() -> None:
    client = RedirectingClient()
    policy = EgressPolicy(resolver=public_resolver)

    with pytest.raises(EgressDenied) as exc_info:
        await policy.request(client, "GET", "https://example.com/start")

    assert exc_info.value.decision.reason is EgressReason.BLOCKED_ADDRESS
    assert client.calls == ["https://93.184.216.34/start"]


class HeaderCapturingClient:
    """A fake httpx-like client that just records the headers it was sent.

    Models the LIVE F-08/F-10 failure: the structured httpx rung sending
    no identifying User-Agent at all, which UA-gated hosts (GitHub API,
    Wikipedia/WMF) 403 -- forcing an unwarranted escalation to the browser
    rung. These tests pin that ``EgressPolicy`` now injects a default
    User-Agent (and never clobbers a caller-supplied one) at the single
    shared header-building point in ``_request_tracked``.
    """

    def __init__(self) -> None:
        self.headers_seen: list[dict[str, str]] = []

    async def request(self, _method: str, _url: str, **kwargs: object) -> FakeResponse:
        self.headers_seen.append(dict(kwargs.get("headers") or {}))  # type: ignore[arg-type]
        return FakeResponse(200)


@pytest.mark.asyncio
async def test_request_injects_default_user_agent_when_caller_omits_one() -> None:
    client = HeaderCapturingClient()
    policy = EgressPolicy(resolver=public_resolver)

    await policy.request(client, "GET", "https://example.com/")

    assert client.headers_seen[0]["User-Agent"] == DEFAULT_USER_AGENT


@pytest.mark.asyncio
async def test_request_preserves_caller_supplied_user_agent() -> None:
    client = HeaderCapturingClient()
    policy = EgressPolicy(resolver=public_resolver)

    await policy.request(
        client, "GET", "https://example.com/", headers={"User-Agent": "Custom/9.0"}
    )

    assert client.headers_seen[0]["User-Agent"] == "Custom/9.0"


@pytest.mark.asyncio
async def test_request_treats_user_agent_header_case_insensitively() -> None:
    client = HeaderCapturingClient()
    policy = EgressPolicy(resolver=public_resolver)

    await policy.request(
        client, "GET", "https://example.com/", headers={"user-agent": "Lowercase/1.0"}
    )

    seen = client.headers_seen[0]
    assert seen.get("user-agent") == "Lowercase/1.0"
    assert "User-Agent" not in seen


@pytest.mark.asyncio
async def test_policy_configured_user_agent_overrides_the_default() -> None:
    client = HeaderCapturingClient()
    policy = EgressPolicy(resolver=public_resolver, user_agent="HydraFoo/2.0")

    await policy.request(client, "GET", "https://example.com/")

    assert client.headers_seen[0]["User-Agent"] == "HydraFoo/2.0"


@pytest.mark.asyncio
async def test_action_executor_returns_typed_egress_denial_without_request() -> None:
    client = SimpleNamespace(
        is_closed=False,
        request=AsyncMock(),
        get=AsyncMock(),
    )
    sdk = SimpleNamespace(config=None, egress_policy=EgressPolicy(resolver=public_resolver))
    executor = ActionExecutor(sdk)
    executor._get_http_client = AsyncMock(return_value=client)

    result = await executor._api_call(
        {"method": "GET", "url": "http://127.0.0.1/private"},
        {},
    )

    assert result["success"] is False
    assert result["policy"]["type"] == "egress"
    assert result["policy"]["reason"] == EgressReason.BLOCKED_ADDRESS.value
    client.request.assert_not_awaited()
    client.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_mcp_http_is_denied_before_initialize_request() -> None:
    client = SimpleNamespace(
        is_closed=False,
        request=AsyncMock(),
        get=AsyncMock(),
    )
    sdk = SimpleNamespace(config=None, egress_policy=EgressPolicy(resolver=public_resolver))
    executor = ActionExecutor(sdk)
    executor._get_http_client = AsyncMock(return_value=client)

    result = await executor._mcp_call(
        {
            "url": "http://169.254.169.254/mcp",
            "mcp_tool": "read_metadata",
            "mcp_transport": "streamable-http",
        },
        {},
    )

    assert result["success"] is False
    assert result["policy"]["type"] == "egress"
    assert result["policy"]["reason"] == EgressReason.BLOCKED_ADDRESS.value
    client.request.assert_not_awaited()
