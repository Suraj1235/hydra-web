from __future__ import annotations

import pytest

from hydra_aci.challenges.models import ChallengeDescriptor, ChallengeKind
from hydra_aci.challenges.providers import JsonTaskProvider, NopechaProvider, ProviderSpec
from hydra_aci.challenges.payloads import UnsupportedChallenge


class Response:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


class Client:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = list(responses)
        self.posts: list[tuple[str, dict]] = []
        self.headers: list[dict | None] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def post(self, url: str, *, json: dict, headers: dict | None = None):
        self.posts.append((url, json))
        self.headers.append(headers)
        return Response(self.responses.pop(0))

    async def get(self, url: str, *, params: dict, headers: dict | None = None):
        self.posts.append((url, params))
        self.headers.append(headers)
        return Response(self.responses.pop(0))


@pytest.mark.asyncio
async def test_json_provider_compiles_creates_polls_and_returns_redacted_lease() -> None:
    client = Client(
        [
            {"errorId": 0, "taskId": "task-1"},
            {"errorId": 0, "status": "processing"},
            {
                "errorId": 0,
                "status": "ready",
                "solution": {"token": "TOKEN_CANARY", "userAgent": "UA_CANARY"},
            },
        ]
    )
    provider = JsonTaskProvider(
        ProviderSpec(
            name="anticaptcha",
            create_url="https://solver.test/createTask",
            result_url="https://solver.test/getTaskResult",
        ),
        client_factory=lambda **_kwargs: client,
        sleep=lambda _seconds: _completed(),
    )
    challenge = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login",
        site_key="0x-key",
        action="login",
        parameters={"cData": "opaque"},
    )

    lease = await provider.solve(challenge, "API_KEY_CANARY")

    assert lease is not None
    assert lease.public_dict()["value_names"] == ["token"]
    assert "TOKEN_CANARY" not in repr(lease)
    assert client.posts[0][1]["clientKey"] == "API_KEY_CANARY"
    assert client.posts[0][1]["task"]["cData"] == "opaque"
    assert client.posts[1][1] == {"clientKey": "API_KEY_CANARY", "taskId": "task-1"}


async def _completed() -> None:
    return None


@pytest.mark.asyncio
async def test_nopecha_provider_uses_token_protocol_and_returns_same_redacted_contract() -> None:
    client = Client(
        [
            {"data": "job-1"},
            {"error": 14, "message": "incomplete"},
            {"data": ["NOPE_TOKEN_CANARY"]},
        ]
    )
    provider = NopechaProvider(
        client_factory=lambda **_kwargs: client,
        sleep=lambda _seconds: _completed(),
    )
    challenge = ChallengeDescriptor(
        kind=ChallengeKind.HCAPTCHA,
        page_url="https://example.test/login",
        site_key="site-key",
    )

    lease = await provider.solve(challenge, "NOPE_KEY_CANARY")

    assert lease is not None
    assert lease.provider == "nopecha"
    assert lease.public_dict()["value_names"] == ["token"]
    assert "NOPE_TOKEN_CANARY" not in repr(lease)
    assert client.posts[0] == (
        "https://api.nopecha.com/v1/token/hcaptcha",
        {
        "url": "https://example.test/login",
        "sitekey": "site-key",
        },
    )
    assert client.posts[1] == (
        "https://api.nopecha.com/v1/token/hcaptcha",
        {"id": "job-1"},
    )
    assert client.headers[0] == {"Authorization": "Basic NOPE_KEY_CANARY"}
    assert client.headers[1] == {"Authorization": "Basic NOPE_KEY_CANARY"}
    assert "NOPE_KEY_CANARY" not in repr(client.posts)


@pytest.mark.asyncio
async def test_nopecha_turnstile_requires_and_reuses_the_browser_proxy() -> None:
    provider = NopechaProvider(
        client_factory=lambda **_kwargs: Client([]),
        sleep=lambda _seconds: _completed(),
    )
    challenge = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login",
        site_key="site-key",
    )

    with pytest.raises(UnsupportedChallenge, match="active browser proxy"):
        await provider.solve(challenge, "KEY_CANARY")

    client = Client([{"data": "job-2"}, {"data": "TOKEN_CANARY"}])
    provider = NopechaProvider(
        client_factory=lambda **_kwargs: client,
        sleep=lambda _seconds: _completed(),
    )

    lease = await provider.solve(
        challenge,
        "KEY_CANARY",
        proxy={"server": "http://user:pass@proxy.test:8080"},
    )

    assert lease is not None
    assert client.posts[0][1]["proxy"] == {
        "scheme": "http",
        "host": "proxy.test",
        "port": 8080,
        "username": "user",
        "password": "pass",
    }


def test_json_provider_preserves_managed_challenge_cookie_map_privately() -> None:
    values, user_agent = JsonTaskProvider._solution_values(
        {
            "cookies": {
                "cf_clearance": "CLEARANCE_CANARY",
                "session": "SESSION_CANARY",
            },
            "userAgent": "UA_CANARY",
        }
    )

    assert values == {
        "cookie:cf_clearance": "CLEARANCE_CANARY",
        "cookie:session": "SESSION_CANARY",
    }
    assert user_agent == "UA_CANARY"
