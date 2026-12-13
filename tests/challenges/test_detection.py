from __future__ import annotations

import pytest

from hydra_aci.challenges.detector import ChallengeDetector
from hydra_aci.challenges.models import ChallengeKind


class SnapshotPage:
    def __init__(self, snapshot: dict) -> None:
        self.url = snapshot.get("url", "https://example.test/")
        self.snapshot = snapshot

    async def evaluate(self, _script: str):
        return self.snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [
        ({"signals": ["recaptcha-v2"], "siteKey": "v2"}, ChallengeKind.RECAPTCHA_V2),
        (
            {"signals": ["recaptcha-v3", "recaptcha-enterprise"], "siteKey": "v3", "action": "login"},
            ChallengeKind.RECAPTCHA_ENTERPRISE_V3,
        ),
        ({"signals": ["hcaptcha"], "siteKey": "hc", "rqdata": "private"}, ChallengeKind.HCAPTCHA),
        (
            {"signals": ["turnstile"], "siteKey": "ts", "cData": "c", "chlPageData": "p"},
            ChallengeKind.TURNSTILE,
        ),
        ({"signals": ["arkose"], "publicKey": "pk", "blob": "blob"}, ChallengeKind.ARKOSE),
        ({"signals": ["geetest-v3"], "gt": "gt", "challenge": "challenge"}, ChallengeKind.GEETEST_V3),
        ({"signals": ["geetest-v4"], "captchaId": "id"}, ChallengeKind.GEETEST_V4),
        ({"signals": ["aws-waf"], "websiteKey": "key", "iv": "iv"}, ChallengeKind.AWS_WAF),
        ({"signals": ["datadome"], "captchaUrl": "https://geo.captcha-delivery.com/captcha"}, ChallengeKind.DATADOME),
        ({"signals": ["cloudflare-managed"]}, ChallengeKind.CLOUDFLARE_MANAGED),
        ({"signals": ["image-captcha"], "imageSelector": "#captcha"}, ChallengeKind.IMAGE_TO_TEXT),
        ({"signals": ["webauthn"]}, ChallengeKind.WEBAUTHN),
        ({"signals": ["mfa-totp"]}, ChallengeKind.MFA_TOTP),
        ({"signals": ["3d-secure"]}, ChallengeKind.THREE_DS),
    ],
)
async def test_detector_classifies_major_challenge_families(snapshot: dict, expected: ChallengeKind) -> None:
    snapshot = {"url": "https://example.test/login?secret=canary", **snapshot}

    descriptor = await ChallengeDetector().describe(SnapshotPage(snapshot))

    assert descriptor is not None
    assert descriptor.kind is expected
    assert descriptor.page_url == "https://example.test/login"


@pytest.mark.asyncio
async def test_detector_returns_none_for_clear_page() -> None:
    descriptor = await ChallengeDetector().describe(
        SnapshotPage({"url": "https://example.test/", "signals": []})
    )

    assert descriptor is None


def test_managed_cloudflare_takes_precedence_over_embedded_turnstile() -> None:
    descriptor = ChallengeDetector.from_snapshot(
        {
            "url": "https://example.test/protected?ray=private",
            "signals": ["turnstile", "cloudflare-managed"],
            "userAgent": "UA_CANARY",
            "html": "<title>Just a moment...</title>",
        }
    )

    assert descriptor is not None
    assert descriptor.kind is ChallengeKind.CLOUDFLARE_MANAGED
    assert descriptor.proxy_required is True
    assert descriptor.parameters["userAgent"] == "UA_CANARY"
    assert descriptor.parameters["html"] == "<title>Just a moment...</title>"
    assert "Just a moment" not in repr(descriptor)


def test_detector_preserves_vendor_parameters_privately() -> None:
    descriptor = ChallengeDetector.from_snapshot(
        {
            "url": "https://example.test/login",
            "signals": ["aws-waf"],
            "websiteKey": "key",
            "iv": "iv",
            "context": "context",
            "challengeScript": "https://captcha.aws/challenge.js",
            "captchaScript": "https://captcha.aws/captcha.js",
            "userAgent": "UA_CANARY",
        }
    )

    assert descriptor is not None
    assert descriptor.parameters["challengeScript"].endswith("challenge.js")
    assert descriptor.parameters["captchaScript"].endswith("captcha.js")
    assert descriptor.parameters["userAgent"] == "UA_CANARY"


@pytest.mark.asyncio
async def test_detector_captures_image_captcha_body_for_solver_without_persisting_it() -> None:
    class Image:
        async def screenshot(self) -> bytes:
            return b"PNG-CANARY"

    class Page(SnapshotPage):
        async def query_selector(self, selector: str):
            assert selector == "#captcha"
            return Image()

    descriptor = await ChallengeDetector().describe(
        Page(
            {
                "url": "https://example.test/login",
                "signals": ["image-captcha"],
                "imageSelector": "#captcha",
            }
        )
    )

    assert descriptor is not None
    assert descriptor.parameters["body"] == "UE5HLUNBTkFSWQ=="
    assert "UE5HLUNBTkFSWQ==" not in repr(descriptor)
