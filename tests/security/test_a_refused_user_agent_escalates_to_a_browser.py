"""Hydra identified itself honestly, was refused, and never tried again.

MEASURED on the Treasury fiscal-data API, deterministic 3/3 in both
directions, same second, same box:

    User-Agent sent                                    result
    --------------------------------------------      ------------------
    Mozilla/5.0 (compatible; HydraACI/1.0; +...)       500 text/html 39k
    Hydra-ActionExecutor/2.0                           500 text/html 39k
    (no User-Agent header at all)                      200 application/json
    every UA in the camouflage fingerprint pool        200 application/json

DNS pinning was ruled out first: the IP-pinned wire URL with `Host:` + SNI
returns 200 with a browser UA and 500 with ours, so the pinning is innocent
and the User-Agent is the entire cause. The response is a WAF refusal dressed
as a 500 -- a 39k HTML error page where JSON was asked for.

The blast radius, swept over ten popular read targets: only one host taxes us
this way. But the sweep also found the inverse -- **en.wikipedia.org serves
our bot UA a 200 and a Chrome UA a 403** -- so swapping the default globally
would break a far more common target than it fixes. The honest default has to
stay, and the escalation has to be conditional on actually being refused.

It also showed why the one escalation that already existed never helped: the
403-retry string (`compatible; HydraACI-Fetcher/1.0`) is the same bot token as
the default with a different product name, and it scored identically to the
default on all ten hosts -- 500/500, 403/403, 404/404, 200/200. Retrying a
refused bot UA with another bot UA is a no-op.

So: identify honestly first, and only when a host refuses that identity, ask
again as a browser. Both refused call sites -- the ladder's
`DEFAULT_USER_AGENT` and the executor's `Hydra-ActionExecutor/2.0` -- funnel
through `_request_tracked`, which is where the UA is injected, so the class is
fixed once at the choke point rather than per call site.
"""
from __future__ import annotations

import pytest

from hydra_aci.egress import (
    BROWSER_ESCALATION_USER_AGENT,
    DEFAULT_USER_AGENT,
    EgressPolicy,
)


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.text = "ok" if status_code < 400 else "<html>refused</html>"


def _sent_user_agent(headers: dict[str, str]) -> str:
    for name, value in headers.items():
        if str(name).lower() == "user-agent":
            return str(value)
    return ""


class WafClient:
    """Refuses any bot-shaped User-Agent, serves a browser one.

    Models the measured Treasury behaviour: the refusal is keyed on WHO is
    asking, not on the URL, the method, or the moment.
    """

    def __init__(self, refusal_status: int = 500, browser_status: int = 200) -> None:
        self.refusal_status = refusal_status
        self.browser_status = browser_status
        self.user_agents: list[str] = []

    async def request(self, _method: str, _url: str, **kwargs: object) -> FakeResponse:
        headers = dict(kwargs.get("headers") or {})  # type: ignore[arg-type]
        agent = _sent_user_agent(headers)
        self.user_agents.append(agent)
        looks_like_a_browser = "Chrome" in agent or "Firefox" in agent or "Safari" in agent
        if looks_like_a_browser and "compatible" not in agent:
            return FakeResponse(self.browser_status)
        return FakeResponse(self.refusal_status)


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [500, 502, 503, 403])
async def test_a_refused_read_is_asked_again_as_a_browser(refusal: int) -> None:
    """THE DEFECT. 500 is the measured Treasury shape; 403 is the older
    UA-gated shape that the near-duplicate bot retry was meant to cover."""
    client = WafClient(refusal_status=refusal)
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.request(client, "GET", "https://example.com/api")

    assert response.status_code == 200, client.user_agents
    assert len(client.user_agents) == 2, "one honest attempt, one escalation"
    assert client.user_agents[0] == DEFAULT_USER_AGENT
    assert client.user_agents[1] == BROWSER_ESCALATION_USER_AGENT


@pytest.mark.asyncio
async def test_the_escalation_is_a_browser_not_another_bot_string() -> None:
    """Why the existing 403 retry never changed an outcome on any of the ten
    hosts swept: `compatible; HydraACI-Fetcher/1.0` is the default wearing a
    different product name. A WAF keying on `compatible;` refuses both."""
    assert "compatible" not in BROWSER_ESCALATION_USER_AGENT
    assert "Hydra" not in BROWSER_ESCALATION_USER_AGENT
    assert "Chrome/" in BROWSER_ESCALATION_USER_AGENT
    assert BROWSER_ESCALATION_USER_AGENT != DEFAULT_USER_AGENT


@pytest.mark.asyncio
async def test_a_host_that_already_serves_us_is_never_asked_twice() -> None:
    """en.wikipedia.org 200s our bot UA and 403s a Chrome UA. Escalating
    unconditionally would lose the more common target to fix the rarer one, so
    the honest identity must stand whenever it is accepted."""
    client = WafClient(refusal_status=500)
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.request(
        client, "GET", "https://example.com/", headers={"User-Agent": "Chrome/141 Safari"}
    )

    assert response.status_code == 200
    assert client.user_agents == ["Chrome/141 Safari"], "no second request"


@pytest.mark.asyncio
async def test_the_executors_own_user_agent_is_escalated_too() -> None:
    """The live OB10 failure came from the executor's api path, which supplies
    `Hydra-ActionExecutor/2.0` rather than the egress default. A fix keyed on
    the default string alone would leave that call site still refused."""
    client = WafClient(refusal_status=500)
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.request(
        client,
        "GET",
        "https://example.com/api",
        headers={"User-Agent": "Hydra-ActionExecutor/2.0"},
    )

    assert response.status_code == 200
    assert client.user_agents == [
        "Hydra-ActionExecutor/2.0",
        BROWSER_ESCALATION_USER_AGENT,
    ]


@pytest.mark.asyncio
async def test_a_lowercase_user_agent_header_is_replaced_not_duplicated() -> None:
    """`_request_tracked` preserves a caller's header casing, so the
    escalation must overwrite whatever casing is there instead of adding a
    second, conflicting User-Agent."""
    client = WafClient(refusal_status=500)
    policy = EgressPolicy(resolver=public_resolver)

    captured: list[dict[str, str]] = []
    original = client.request

    async def recording(method: str, url: str, **kwargs: object) -> FakeResponse:
        captured.append(dict(kwargs.get("headers") or {}))  # type: ignore[arg-type]
        return await original(method, url, **kwargs)

    client.request = recording  # type: ignore[method-assign]

    await policy.request(
        client, "GET", "https://example.com/api", headers={"user-agent": "Hydra/1.0"}
    )

    retry_headers = captured[1]
    agents = [n for n in retry_headers if str(n).lower() == "user-agent"]
    assert len(agents) == 1, retry_headers
    assert retry_headers[agents[0]] == BROWSER_ESCALATION_USER_AGENT


@pytest.mark.asyncio
async def test_a_refusal_that_survives_the_escalation_returns_the_original() -> None:
    """www.bls.gov and www.sec.gov 403 every UA measured. When the escalation
    is refused too, the caller must see the real first outcome rather than a
    second, differently-wrong one."""
    client = WafClient(refusal_status=503, browser_status=403)
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.request(client, "GET", "https://example.com/api")

    assert response.status_code == 503, "the original refusal, not the retry's"
    assert len(client.user_agents) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_a_mutation_is_never_silently_re_sent(method: str) -> None:
    """A 500 on a write may mean the write LANDED and the response was lost.
    Re-sending it under a different name would double-submit. Only safe,
    idempotent reads may be retried."""
    client = WafClient(refusal_status=500)
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.request(client, method, "https://example.com/api")

    assert response.status_code == 500
    assert len(client.user_agents) == 1, "a mutation must be sent exactly once"


@pytest.mark.asyncio
async def test_a_client_error_that_is_not_a_refusal_is_left_alone() -> None:
    """404 and 410 are answers, not walls -- api.github.com returned 404 to
    all three UAs in the sweep. Retrying them buys nothing and doubles the
    request count on every genuinely-missing page."""
    client = WafClient(refusal_status=404)
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.request(client, "GET", "https://example.com/missing")

    assert response.status_code == 404
    assert len(client.user_agents) == 1
