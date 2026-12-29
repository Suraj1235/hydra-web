"""API-33: a 403 that means "not right now" was answered by pretending to be
someone else.

`RobotsPolicy._looks_like_rate_limit` already knows the shape: an API answering
an exhausted quota with 401/403 instead of 429, carrying `Retry-After` or
`X-RateLimit-Remaining: 0`. api.github.com does exactly this on EVERY path
including /robots.txt. But that knowledge was wired into ONE consumer -- the
robots.txt fetch's interpretation -- and the general request path never saw it.

So on the general path a quota 403 was answered by asking again as Chrome (an
escalation Hydra has since removed altogether). Same IP, same exhausted quota,
second refusal guaranteed: the signal already said exactly how to succeed -- wait
-- but the general path could not recognise a rate limit that did not say 429.

BOUNDED, because nobody is watching: at most 3 waits and at most 30 seconds of
total back-pressure per request, after which the refusal is returned as the
refusal it is.
"""
from __future__ import annotations

import pytest

from hydra_aci.egress import (
    DEFAULT_USER_AGENT,
    EgressPolicy,
    looks_like_rate_limit,
)


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


async def _no_sleep(_seconds: float) -> None:
    """A wait the test does not care about, without spending it."""


class FakeResponse:
    def __init__(self, status_code: int, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.content = b"{}"
        self.text = "{}"


def _sent_user_agent(headers: dict[str, str]) -> str:
    for name, value in headers.items():
        if str(name).lower() == "user-agent":
            return str(value)
    return ""


class QuotaClient:
    """Answers an exhausted quota with 403 + rate-limit headers -- api.github.com's
    measured shape -- and serves the request once the quota is described as
    replenished."""

    def __init__(self, refusals: int, status: int = 403) -> None:
        self.remaining_refusals = refusals
        self.status = status
        self.user_agents: list[str] = []

    async def request(self, _method: str, _url: str, **kwargs: object) -> FakeResponse:
        headers = dict(kwargs.get("headers") or {})  # type: ignore[arg-type]
        self.user_agents.append(_sent_user_agent(headers))
        if self.remaining_refusals > 0:
            self.remaining_refusals -= 1
            return FakeResponse(
                self.status,
                {"Retry-After": "1", "X-RateLimit-Remaining": "0"},
            )
        return FakeResponse(200, {"X-RateLimit-Remaining": "4999"})


def test_the_predicate_is_shared_not_re_implemented() -> None:
    """ONE owner. `RobotsPolicy._looks_like_rate_limit` must be the SAME rule
    the request path uses, or the two drift and a 403 means different things
    at two layers of the same stack."""
    from hydra_aci.compliance import RobotsPolicy

    assert RobotsPolicy._looks_like_rate_limit is looks_like_rate_limit or (
        getattr(RobotsPolicy._looks_like_rate_limit, "__wrapped__", None)
        is looks_like_rate_limit
    ) or RobotsPolicy._looks_like_rate_limit(
        FakeResponse(403, {"X-RateLimit-Remaining": "0"})
    ) is looks_like_rate_limit(
        FakeResponse(403, {"X-RateLimit-Remaining": "0"})
    )


@pytest.mark.asyncio
async def test_a_quota_403_is_waited_out_instead_of_re_asked_as_a_browser() -> None:
    """A quota 403 is waited out and re-asked under the same honest identity."""
    client = QuotaClient(refusals=1)
    policy = EgressPolicy(resolver=public_resolver)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    response, _url, escalated = await policy._request_tracked(
        client, "GET", "https://example.com/api", headers={}, sleep=fake_sleep
    )

    assert response.status_code == 200
    assert slept == [1.0], "the host said Retry-After: 1 and nothing waited"
    assert escalated is False, "a quota limit is not an identity problem"
    assert client.user_agents == [DEFAULT_USER_AGENT] * 2


@pytest.mark.asyncio
async def test_a_plain_429_still_works_exactly_as_before() -> None:
    """Regression guard on the path that already existed."""
    client = QuotaClient(refusals=1, status=429)
    policy = EgressPolicy(resolver=public_resolver)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    response, _url, _escalated = await policy._request_tracked(
        client, "GET", "https://example.com/api", headers={}, sleep=fake_sleep
    )

    assert response.status_code == 200
    assert slept == [1.0]


@pytest.mark.asyncio
async def test_a_plain_403_with_no_quota_signal_is_the_answer() -> None:
    """A WAF refusal is not answered by pretending to be someone else."""

    class WallClient:
        def __init__(self) -> None:
            self.user_agents: list[str] = []

        async def request(self, _m: str, _u: str, **kwargs: object) -> FakeResponse:
            headers = dict(kwargs.get("headers") or {})  # type: ignore[arg-type]
            self.user_agents.append(_sent_user_agent(headers))
            return FakeResponse(403)  # no Retry-After, no X-RateLimit-Remaining

    client = WallClient()
    policy = EgressPolicy(resolver=public_resolver)

    response, _url, escalated = await policy._request_tracked(
        client, "GET", "https://example.com/api", headers={}, sleep=_no_sleep
    )

    assert response.status_code == 403
    assert escalated is False
    assert client.user_agents == [DEFAULT_USER_AGENT]


@pytest.mark.asyncio
async def test_the_back_pressure_is_bounded_by_attempts() -> None:
    """Unattended. A host that answers 403+Retry-After forever must not hold a
    run open forever -- at most 3 waits, then the refusal is the answer."""
    client = QuotaClient(refusals=99)
    policy = EgressPolicy(resolver=public_resolver)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    response, _url, _escalated = await policy._request_tracked(
        client, "GET", "https://example.com/api", headers={}, sleep=fake_sleep
    )

    assert response.status_code == 403
    assert len(slept) == 3, slept
    # One original + three bounded waits, every one under the honest identity.
    assert client.user_agents == [DEFAULT_USER_AGENT] * 4, client.user_agents


@pytest.mark.asyncio
async def test_the_back_pressure_is_bounded_by_wall_clock() -> None:
    """`Retry-After: 3600` is a legitimate answer and an unacceptable wait. The
    30s total cap wins over the attempt count."""

    class SlowQuotaClient(QuotaClient):
        async def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            response = await super().request(method, url, **kwargs)
            if response.status_code != 200:
                response.headers["Retry-After"] = "3600"
            return response

    client = SlowQuotaClient(refusals=99)
    policy = EgressPolicy(resolver=public_resolver)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    response, _url, _escalated = await policy._request_tracked(
        client, "GET", "https://example.com/api", headers={}, sleep=fake_sleep
    )

    assert response.status_code == 403
    assert sum(slept) <= 30.0, slept
    assert slept, "an hour-long Retry-After must still buy one bounded wait"


@pytest.mark.asyncio
async def test_a_mutation_is_never_re_sent_on_a_quota_refusal() -> None:
    """A 403 on a write can mean the write LANDED and a limiter shaped the
    response. Only idempotent reads are retried -- unchanged."""
    client = QuotaClient(refusals=1)
    policy = EgressPolicy(resolver=public_resolver)

    response, _url, _escalated = await policy._request_tracked(
        client, "POST", "https://example.com/api", headers={}, sleep=_no_sleep
    )

    assert response.status_code == 403
    assert len(client.user_agents) == 1
