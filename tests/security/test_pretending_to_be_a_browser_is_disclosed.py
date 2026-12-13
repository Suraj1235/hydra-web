"""TRUST-32. Hydra sometimes stops identifying itself honestly, and said nothing.

`_request_tracked` sends the honest bot User-Agent first and, when a host
refuses it, asks again as Chrome (54284eb / the Treasury measurement). That
retry is real and it works -- MEASURED LIVE this session, same second, same box:

    https://data.sec.gov/api/xbrl/...     honest=403   browser=200
    https://en.wikipedia.org/wiki/...     honest=200   browser=403

...but `escalated` was a local variable in `_request_tracked` that died at the
`return`. No consumer -- not `EgressResponse`, not `Provenance`, not a run
artifact -- could tell that the bytes it is about to quote were obtained by
Hydra claiming to be a browser it is not. An identity swap is exactly the kind
of silent transformation `truncated` was added for: the mechanism is fine, the
silence is the defect.

So `ua_escalated` sits beside `truncated` and means one precise thing: THE BODY
YOU ARE HOLDING WAS FETCHED UNDER THE BROWSER IDENTITY. A refusal that survives
the escalation is reported as the honest response it is (that response really
was obtained honestly), so the flag never claims a disguise that did not stick.
"""
from __future__ import annotations

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder
from hydra_aci.egress import (
    BROWSER_ESCALATION_USER_AGENT,
    EgressPolicy,
    EgressResponse,
)


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class FakeResponse:
    def __init__(self, status_code: int, body: bytes = b"ok") -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {"content-type": "text/plain"}
        self.content = body
        self.text = body.decode()


def _sent_user_agent(headers: dict[str, str]) -> str:
    for name, value in headers.items():
        if str(name).lower() == "user-agent":
            return str(value)
    return ""


class WafClient:
    """Refuses a bot-shaped User-Agent, serves a browser one."""

    def __init__(self, refusal_status: int = 403, browser_status: int = 200) -> None:
        self.refusal_status = refusal_status
        self.browser_status = browser_status
        self.user_agents: list[str] = []

    async def request(self, _method: str, _url: str, **kwargs: object) -> FakeResponse:
        headers = dict(kwargs.get("headers") or {})  # type: ignore[arg-type]
        agent = _sent_user_agent(headers)
        self.user_agents.append(agent)
        browserish = "Chrome" in agent and "compatible" not in agent
        if browserish:
            return FakeResponse(self.browser_status, b"the real content")
        return FakeResponse(self.refusal_status, b"<html>refused</html>")


class OpenClient:
    """Serves everyone, including the honest identity."""

    def __init__(self) -> None:
        self.user_agents: list[str] = []

    async def request(self, _method: str, _url: str, **kwargs: object) -> FakeResponse:
        headers = dict(kwargs.get("headers") or {})  # type: ignore[arg-type]
        self.user_agents.append(_sent_user_agent(headers))
        return FakeResponse(200, b"the real content")


def _fetch_client(client: object):
    """A stand-in for `httpx.AsyncClient(...)` as `EgressPolicy.fetch` uses it."""

    class _Ctx:
        async def __aenter__(self):
            return client

        async def __aexit__(self, *_exc):
            return False

    return _Ctx()


@pytest.mark.asyncio
async def test_egress_ua_escalation_surfaced(monkeypatch: pytest.MonkeyPatch) -> None:
    """THE DEFECT. A host 403s the honest UA and 200s Chrome; the caller gets
    the content and no way at all to know whose name it was fetched under."""
    import httpx

    client = WafClient()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: _fetch_client(client))
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.fetch("GET", "https://example.com/api")

    assert response.status_code == 200
    assert client.user_agents[-1] == BROWSER_ESCALATION_USER_AGENT
    assert response.ua_escalated is True, "the disguise is not disclosed"


@pytest.mark.asyncio
async def test_an_honest_fetch_is_not_reported_as_a_disguise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flag has to report truth in BOTH directions, or it is a constant.
    en.wikipedia.org serves our honest UA a 200 (and 403s Chrome), so the
    common case must read False."""
    import httpx

    client = OpenClient()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: _fetch_client(client))
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.fetch("GET", "https://example.com/")

    assert response.status_code == 200
    assert len(client.user_agents) == 1, "no escalation should have been needed"
    assert response.ua_escalated is False


@pytest.mark.asyncio
async def test_a_disguise_that_did_not_stick_is_not_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """www.bls.gov 403s every UA measured. The escalation is attempted, the
    honest refusal is what comes back -- and that response really was obtained
    honestly, so claiming a browser identity for it would be a second lie."""
    import httpx

    client = WafClient(refusal_status=503, browser_status=403)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: _fetch_client(client))
    policy = EgressPolicy(resolver=public_resolver)

    response = await policy.fetch("GET", "https://example.com/api")

    assert response.status_code == 503
    assert len(client.user_agents) == 2, "the escalation was attempted"
    assert response.ua_escalated is False


def test_the_flag_defaults_off_for_every_existing_construction() -> None:
    """`EgressResponse` is constructed in several places; the field is additive
    exactly as `truncated` was."""
    plain = EgressResponse(status_code=200, headers={}, body=b"abc", url="u")
    assert plain.ua_escalated is False


def test_provenance_carries_the_identity_the_bytes_came_under() -> None:
    """A run artifact quoting this content has to be able to say how it was
    obtained -- that is the whole point of `Provenance`."""
    response = EgressResponse(
        status_code=200,
        headers={"content-type": "text/plain"},
        body=b"hello world, this is the real content of the page",
        url="https://example.com/data.txt",
        ua_escalated=True,
    )

    result = FetchLadder()._structured_text_result(response, "text/plain")

    assert result.provenance.ua_escalated is True
    assert result.provenance.as_dict()["ua_escalated"] is True
