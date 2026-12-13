from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.challenges.models import (
    ChallengeDescriptor,
    ChallengeKind,
    SolutionMaterial,
)
from hydra_aci.heads.head5_camouflage import BiometricCamouflage


class Context:
    def __init__(self) -> None:
        self.cookies: list[dict] = []

    async def add_cookies(self, cookies: list[dict]) -> None:
        self.cookies.extend(cookies)


class Page:
    def __init__(self) -> None:
        self.url = "https://example.test/login"
        self.context = Context()
        self.evaluations: list[tuple[str, object]] = []

    async def evaluate(self, script: str, arg=None):
        self.evaluations.append((script, arg))
        return True

    async def query_selector(self, _selector: str):
        return SimpleNamespace()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "values"),
    [
        (ChallengeKind.RECAPTCHA_V3, {"token": "r"}),
        (ChallengeKind.HCAPTCHA, {"token": "h"}),
        (ChallengeKind.TURNSTILE, {"token": "t"}),
        (ChallengeKind.ARKOSE, {"token": "a"}),
        (
            ChallengeKind.GEETEST_V3,
            {"geetest_challenge": "c", "geetest_validate": "v", "geetest_seccode": "s"},
        ),
        (ChallengeKind.GEETEST_V4, {"captcha_id": "id", "lot_number": "lot", "pass_token": "pass"}),
    ],
)
async def test_h5_applies_token_and_multifield_solutions(kind, values) -> None:
    page = Page()
    descriptor = ChallengeDescriptor(kind=kind, page_url=page.url, site_key="key")

    applied = await BiometricCamouflage().apply_challenge_solution(
        page, descriptor, SolutionMaterial(values)
    )

    assert applied is True
    assert page.evaluations


@pytest.mark.asyncio
async def test_h5_applies_session_bound_cookie_solution_without_logging_value(caplog) -> None:
    page = Page()
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.DATADOME,
        page_url=page.url,
        proxy_required=True,
    )

    applied = await BiometricCamouflage().apply_challenge_solution(
        page,
        descriptor,
        SolutionMaterial({"cookie": "datadome=COOKIE_CANARY"}, "UA_CANARY"),
    )

    assert applied is True
    assert page.context.cookies == [
        {"name": "datadome", "value": "COOKIE_CANARY", "domain": "example.test", "path": "/"}
    ]
    assert "COOKIE_CANARY" not in caplog.text
    assert "UA_CANARY" not in caplog.text


@pytest.mark.asyncio
async def test_h5_applies_every_managed_challenge_cookie() -> None:
    page = Page()
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.CLOUDFLARE_MANAGED,
        page_url=page.url,
        proxy_required=True,
    )

    applied = await BiometricCamouflage().apply_challenge_solution(
        page,
        descriptor,
        SolutionMaterial(
            {
                "cookie:cf_clearance": "CLEARANCE_CANARY",
                "cookie:session": "SESSION_CANARY",
            },
            "UA_CANARY",
        ),
    )

    assert applied is True
    assert page.context.cookies == [
        {
            "name": "cf_clearance",
            "value": "CLEARANCE_CANARY",
            "domain": "example.test",
            "path": "/",
        },
        {
            "name": "session",
            "value": "SESSION_CANARY",
            "domain": "example.test",
            "path": "/",
        },
    ]


@pytest.mark.asyncio
async def test_h5_does_not_claim_token_applied_when_dom_acknowledges_nothing() -> None:
    class EmptyPage(Page):
        async def evaluate(self, script: str, arg=None):
            self.evaluations.append((script, arg))
            return False

    page = EmptyPage()
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url=page.url,
        site_key="key",
    )

    applied = await BiometricCamouflage().apply_challenge_solution(
        page, descriptor, SolutionMaterial({"token": "TOKEN_CANARY"})
    )

    assert applied is False


@pytest.mark.asyncio
async def test_h5_does_not_claim_multifield_applied_without_existing_sdk_fields() -> None:
    class EmptyPage(Page):
        async def evaluate(self, script: str, arg=None):
            self.evaluations.append((script, arg))
            return False

    page = EmptyPage()
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.GEETEST_V4,
        page_url=page.url,
    )

    applied = await BiometricCamouflage().apply_challenge_solution(
        page, descriptor, SolutionMaterial({"lot_number": "LOT_CANARY"})
    )

    assert applied is False
