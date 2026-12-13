from __future__ import annotations

import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import hydra_aci.egress as egress_module
from hydra_aci.compliance import RobotsPolicy
from hydra_aci.egress import (
    DEFAULT_USER_AGENT,
    EgressDecision,
    EgressDenied,
    EgressPolicy,
    EgressReason,
)
from hydra_aci.heads.head1_scout import ProtocolScout
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.action_executor import ActionExecutor


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class RecordingClient:
    def __init__(self, responses: list[object] | None = None) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.responses = list(responses or [SimpleNamespace(status_code=200, headers={})])

    async def request(self, method: str, url: str, **kwargs: object) -> object:
        self.calls.append((method, url, kwargs))
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_python_request_uses_validated_ip_without_second_dns_lookup() -> None:
    resolutions = 0

    async def rebinding_resolver(_host: str, _port: int) -> list[str]:
        nonlocal resolutions
        resolutions += 1
        return ["93.184.216.34"] if resolutions == 1 else ["127.0.0.1"]

    client = RecordingClient()
    await EgressPolicy(resolver=rebinding_resolver).request(
        client, "GET", "https://service.example/data"
    )

    method, wire_url, kwargs = client.calls[0]
    assert method == "GET"
    assert wire_url == "https://93.184.216.34/data"
    assert kwargs["headers"] == {
        "Host": "service.example",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    assert kwargs["extensions"] == {"sni_hostname": "service.example"}
    assert resolutions == 1


@pytest.mark.asyncio
async def test_shared_http_client_does_not_inherit_proxy_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    captured: dict[str, object] = {}

    class RecordingAsyncClient:
        is_closed = False

        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", RecordingAsyncClient)
    executor = ActionExecutor(SimpleNamespace(config=None, egress_policy=EgressPolicy()))

    await executor._get_http_client()

    assert captured["trust_env"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "address", "wire_url", "host"),
    [
        ("http://93.184.216.34:8080/a", "93.184.216.34", "http://93.184.216.34:8080/a", "93.184.216.34:8080"),
        ("http://[2606:4700:4700::1111]:8080/a", "2606:4700:4700::1111", "http://[2606:4700:4700::1111]:8080/a", "[2606:4700:4700::1111]:8080"),
    ],
)
async def test_python_request_pins_ipv4_and_ipv6_literals(
    url: str, address: str, wire_url: str, host: str
) -> None:
    client = RecordingClient()
    policy = EgressPolicy(grant=None)

    await policy.request(client, "GET", url)

    assert client.calls[0][1] == wire_url
    assert client.calls[0][2]["headers"] == {
        "Host": host,
        "User-Agent": DEFAULT_USER_AGENT,
    }
    assert address in client.calls[0][1]


@pytest.mark.asyncio
async def test_cross_origin_redirect_strips_origin_bound_headers() -> None:
    client = RecordingClient(
        [
            SimpleNamespace(status_code=302, headers={"location": "https://other.example/end"}),
            SimpleNamespace(status_code=200, headers={}),
        ]
    )
    policy = EgressPolicy(resolver=public_resolver)

    await policy.request(
        client,
        "GET",
        "https://service.example/start",
        headers={
            "Authorization": "Bearer secret",
            "Cookie": "sid=secret",
            "Proxy-Authorization": "Basic secret",
            "X-Api-Key": "secret",
            "Accept": "application/json",
        },
        origin_bound_headers={"X-Api-Key"},
    )

    second_headers = client.calls[1][2]["headers"]
    assert second_headers == {
        "Accept": "application/json",
        "Host": "other.example",
        "User-Agent": DEFAULT_USER_AGENT,
    }


@pytest.mark.asyncio
async def test_https_redirect_downgrade_is_denied_before_second_request() -> None:
    client = RecordingClient(
        [SimpleNamespace(status_code=302, headers={"location": "http://other.example/end"})]
    )

    with pytest.raises(EgressDenied) as exc_info:
        await EgressPolicy(resolver=public_resolver).request(
            client, "GET", "https://service.example/start"
        )

    assert exc_info.value.decision.reason is EgressReason.TLS_DOWNGRADE
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_cross_origin_mutation_redirect_requires_explicit_policy() -> None:
    client = RecordingClient(
        [SimpleNamespace(status_code=307, headers={"location": "https://other.example/end"})]
    )

    with pytest.raises(EgressDenied) as exc_info:
        await EgressPolicy(resolver=public_resolver).request(
            client, "POST", "https://service.example/start", content=b"mutation"
        )

    assert exc_info.value.decision.reason is EgressReason.CROSS_ORIGIN_MUTATION_REDIRECT
    assert len(client.calls) == 1


class StaticScoutPolicy(EgressPolicy):
    def __init__(self) -> None:
        super().__init__(resolver=public_resolver)
        self.urls: list[str] = []

    async def fetch(self, method: str, url: str, **_kwargs: object) -> object:
        await self.require(url)
        self.urls.append(url)
        return SimpleNamespace(status_code=404, headers={}, body=b"", url=url)


@pytest.mark.asyncio
async def test_head1_uses_egress_service_instead_of_raw_urllib(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = StaticScoutPolicy()

    def forbidden_urlopen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("H1 bypassed authoritative egress")

    monkeypatch.setattr(urllib.request, "urlopen", forbidden_urlopen)
    await ProtocolScout(egress_policy=policy).scout("https://example.com")

    assert policy.urls
    assert all(url.startswith("https://example.com") for url in policy.urls)


class FakeRoute:
    def __init__(self) -> None:
        self.aborted = False
        self.continued = False

    async def abort(self, _reason: str = "blockedbyclient") -> None:
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


class FakePage:
    def __init__(self, *, peer_ip: str = "93.184.216.34") -> None:
        self.peer_ip = peer_ip
        self.goto = AsyncMock(side_effect=self._goto)
        self.route_handler = None

    async def route(self, pattern: str, handler: object) -> None:
        assert pattern == "**/*"
        self.route_handler = handler

    async def _goto(self, url: str) -> object:
        return SimpleNamespace(
            url=url,
            server_addr=AsyncMock(return_value={"ipAddress": self.peer_ip}),
        )


@pytest.mark.asyncio
async def test_head5_denies_private_main_navigation_before_goto() -> None:
    page = FakePage()
    camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))

    with pytest.raises(EgressDenied):
        await camouflage.human_navigate(page, "http://127.0.0.1/admin")

    page.goto.assert_not_awaited()


@pytest.mark.asyncio
async def test_head5_aborts_private_browser_subresource() -> None:
    page = FakePage()
    camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))
    await camouflage.human_navigate(page, "https://example.com")
    route = FakeRoute()
    request = SimpleNamespace(url="http://169.254.169.254/latest/meta-data")

    await page.route_handler(route, request)

    assert route.aborted is True
    assert route.continued is False


@pytest.mark.asyncio
async def test_head5_reports_peer_ip_mismatch_as_indeterminate() -> None:
    page = FakePage(peer_ip="127.0.0.1")
    camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))

    indeterminate = getattr(egress_module, "EgressIndeterminate", RuntimeError)
    with pytest.raises(indeterminate) as exc_info:
        await camouflage.human_navigate(page, "https://example.com")

    assert exc_info.value.decision.reason is EgressReason.PEER_MISMATCH


class DenyingRobotsPolicy(EgressPolicy):
    async def request(self, *_args: object, **_kwargs: object) -> object:
        raise EgressDenied(
            EgressDecision(
                False,
                EgressReason.BLOCKED_ADDRESS,
                "http://127.0.0.1/robots.txt",
                detail="private target",
            )
        )


@pytest.mark.asyncio
async def test_robots_policy_does_not_fail_open_on_egress_denial() -> None:
    robots = RobotsPolicy(egress_policy=DenyingRobotsPolicy())

    # Must NOT fail open (return True). The egress/SSRF denial is now re-raised
    # (instead of being disguised as a robots "Disallow: /") so the caller can
    # report the real cause + the HYDRA_EGRESS_ALLOW_HOSTS remediation.
    with pytest.raises(EgressDenied) as exc_info:
        await robots.allowed("http://127.0.0.1/private")
    assert exc_info.value.decision.reason is EgressReason.BLOCKED_ADDRESS
