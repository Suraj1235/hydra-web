"""A site's refusal is its answer; Hydra does not ask again as someone else.

Hydra used to re-send a refused read (403 or 5xx) under a Chrome User-Agent.
That hides who is asking from the site that just said no. The retry is removed:
the honest identity goes once, and the refusal is returned as it is.
"""

from __future__ import annotations

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder
from hydra_aci.egress import DEFAULT_USER_AGENT, EgressPolicy, EgressResponse


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class RefusingClient:
    """Refuses bot-shaped agents and would serve a browser one."""

    def __init__(self, status: int) -> None:
        self.status = status
        self.user_agents: list[str] = []

    async def request(self, _method: str, _url: str, **kwargs: object) -> object:
        headers = dict(kwargs.get("headers") or {})  # type: ignore[arg-type]
        agent = next((str(v) for k, v in headers.items() if str(k).lower() == "user-agent"), "")
        self.user_agents.append(agent)
        browser = "Chrome" in agent and "compatible" not in agent
        return type(
            "Response",
            (),
            {"status_code": 200 if browser else self.status, "headers": {}, "content": b"no", "text": "no"},
        )()


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [403, 404, 500, 502, 503])
@pytest.mark.parametrize("agent", [None, "Hydra-ActionExecutor/2.0", "Hydra/1.0"])
async def test_a_refused_read_is_sent_once_under_the_callers_identity(
    refusal: int, agent: str | None
) -> None:
    client = RefusingClient(refusal)
    policy = EgressPolicy(resolver=public_resolver)
    headers = {"user-agent": agent} if agent else {}

    response = await policy.request(client, "GET", "https://example.com/api", headers=headers)

    assert response.status_code == refusal
    assert client.user_agents == [agent or DEFAULT_USER_AGENT]


@pytest.mark.asyncio
async def test_fetch_reports_the_refusal_and_no_disguise(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    client = RefusingClient(403)

    class _Ctx:
        async def __aenter__(self) -> RefusingClient:
            return client

        async def __aexit__(self, *_exc: object) -> bool:
            return False

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: _Ctx())

    response = await EgressPolicy(resolver=public_resolver).fetch("GET", "https://example.com/api")

    assert response.status_code == 403
    assert response.ua_escalated is False
    assert client.user_agents == [DEFAULT_USER_AGENT]


def test_provenance_still_carries_the_flag_stored_results_use() -> None:
    """Older results may carry ``ua_escalated=True``; the field stays readable."""
    response = EgressResponse(
        status_code=200,
        headers={"content-type": "text/plain"},
        body=b"hello world, this is the real content of the page",
        url="https://example.com/data.txt",
        ua_escalated=True,
    )

    result = FetchLadder()._structured_text_result(response, "text/plain")

    assert result.provenance.as_dict()["ua_escalated"] is True
