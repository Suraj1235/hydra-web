from __future__ import annotations

import pytest

from hydra_aci.challenges.models import ChallengeDescriptor, ChallengeKind
from hydra_aci.challenges.payloads import ProviderTaskCompiler, UnsupportedChallenge


@pytest.mark.parametrize(
    ("kind", "parameters", "expected_type"),
    [
        (ChallengeKind.RECAPTCHA_V2, {}, "RecaptchaV2TaskProxyless"),
        (ChallengeKind.RECAPTCHA_V3, {"minScore": 0.7}, "RecaptchaV3TaskProxyless"),
        (ChallengeKind.RECAPTCHA_ENTERPRISE_V2, {}, "RecaptchaV2EnterpriseTaskProxyless"),
        (ChallengeKind.RECAPTCHA_ENTERPRISE_V3, {"minScore": 0.7}, "RecaptchaV3EnterpriseTaskProxyless"),
        (ChallengeKind.HCAPTCHA, {"rqdata": "rq"}, "HCaptchaTaskProxyless"),
        (ChallengeKind.TURNSTILE, {"cData": "c", "chlPageData": "p"}, "TurnstileTaskProxyless"),
        (ChallengeKind.ARKOSE, {"blob": "blob"}, "FunCaptchaTaskProxyless"),
        (ChallengeKind.GEETEST_V3, {"gt": "gt", "challenge": "ch"}, "GeeTestTaskProxyless"),
        (ChallengeKind.GEETEST_V4, {"captchaId": "id"}, "GeeTestV4TaskProxyless"),
        (ChallengeKind.AWS_WAF, {"iv": "iv", "context": "ctx"}, "AmazonTaskProxyless"),
        (ChallengeKind.DATADOME, {"captchaUrl": "https://captcha.test/"}, "DataDomeSliderTask"),
        (ChallengeKind.IMAGE_TO_TEXT, {"body": "BASE64"}, "ImageToTextTask"),
    ],
)
def test_twocaptcha_v2_compiles_all_major_supported_task_families(
    kind: ChallengeKind,
    parameters: dict,
    expected_type: str,
) -> None:
    descriptor = ChallengeDescriptor(
        kind=kind,
        page_url="https://example.test/login",
        site_key="site-key",
        action="login",
        parameters=parameters,
    )

    task = ProviderTaskCompiler().compile("twocaptcha", descriptor)

    assert task["type"] == expected_type
    assert "clientKey" not in task
    assert "api_key" not in repr(task).lower()


def test_turnstile_preserves_action_cdata_and_page_data_for_provider() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login",
        site_key="0x-key",
        action="login",
        parameters={"cData": "opaque-cdata", "chlPageData": "opaque-page-data"},
    )

    task = ProviderTaskCompiler().compile("anticaptcha", descriptor)

    assert task == {
        "type": "TurnstileTaskProxyless",
        "websiteURL": "https://example.test/login",
        "websiteKey": "0x-key",
        "action": "login",
        "cData": "opaque-cdata",
        "chlPageData": "opaque-page-data",
    }


def test_proxy_required_challenge_fails_closed_without_proxy() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.DATADOME,
        page_url="https://example.test/login",
        parameters={"captchaUrl": "https://captcha.test/"},
        proxy_required=True,
    )

    with pytest.raises(UnsupportedChallenge, match="proxy"):
        ProviderTaskCompiler().compile("twocaptcha", descriptor)


def test_playwright_session_proxy_is_compiled_to_provider_proxy_fields() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.DATADOME,
        page_url="https://example.test/login",
        parameters={"captchaUrl": "https://captcha.test/"},
        proxy_required=True,
    )

    task = ProviderTaskCompiler().compile(
        "twocaptcha",
        descriptor,
        proxy={"server": "http://user:pass@proxy.test:8080"},
    )

    assert task["proxyType"] == "http"
    assert task["proxyAddress"] == "proxy.test"
    assert task["proxyPort"] == 8080
    assert task["proxyLogin"] == "user"
    assert task["proxyPassword"] == "pass"
    assert "server" not in task


def test_capsolver_datadome_uses_single_proxy_string_and_matching_user_agent() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.DATADOME,
        page_url="https://example.test/login",
        parameters={
            "captchaUrl": "https://captcha.test/?t=fe",
            "userAgent": "UA_CANARY",
        },
        proxy_required=True,
    )

    task = ProviderTaskCompiler().compile(
        "capsolver",
        descriptor,
        proxy={
            "server": "http://proxy.test:8080",
            "username": "user",
            "password": "pass",
        },
    )

    assert task["proxy"] == "http://user:pass@proxy.test:8080"
    assert task["userAgent"] == "UA_CANARY"
    assert "proxyAddress" not in task


def test_capsolver_standard_turnstile_keeps_supported_proxyless_task_shape() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login",
        site_key="0x-key",
    )

    task = ProviderTaskCompiler().compile(
        "capsolver",
        descriptor,
        proxy={"server": "http://proxy.test:8080"},
    )

    assert task["type"] == "AntiTurnstileTaskProxyLess"
    assert "proxy" not in task
    assert "proxyAddress" not in task


def test_capsolver_managed_cloudflare_reuses_proxy_user_agent_and_html() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.CLOUDFLARE_MANAGED,
        page_url="https://example.test/protected?ray=private",
        parameters={"userAgent": "UA_CANARY", "html": "<html>challenge</html>"},
        proxy_required=True,
    )

    task = ProviderTaskCompiler().compile(
        "capsolver",
        descriptor,
        proxy={"server": "http://proxy.test:8080"},
    )

    assert task == {
        "type": "AntiCloudflareTask",
        "websiteURL": "https://example.test/protected?ray=private",
        "userAgent": "UA_CANARY",
        "html": "<html>challenge</html>",
        "proxy": "http://proxy.test:8080",
    }


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        (
            "capsolver",
            {
                "type": "AntiTurnstileTaskProxyLess",
                "metadata": {"action": "login", "cdata": "opaque-cdata"},
            },
        ),
        (
            "capmonster",
            {
                "type": "TurnstileTask",
                "pageAction": "login",
                "data": "opaque-cdata",
                "pageData": "opaque-page-data",
            },
        ),
        (
            "twocaptcha",
            {
                "type": "TurnstileTaskProxyless",
                "action": "login",
                "data": "opaque-cdata",
                "pagedata": "opaque-page-data",
            },
        ),
        (
            "anticaptcha",
            {
                "type": "TurnstileTaskProxyless",
                "action": "login",
                "cData": "opaque-cdata",
                "chlPageData": "opaque-page-data",
            },
        ),
    ],
)
def test_turnstile_payload_is_compiled_for_each_vendor(provider, expected) -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login",
        site_key="0x-key",
        action="login",
        parameters={"cData": "opaque-cdata", "chlPageData": "opaque-page-data"},
    )

    task = ProviderTaskCompiler().compile(provider, descriptor)

    for name, value in expected.items():
        assert task[name] == value


def test_private_provider_url_keeps_required_query_but_public_view_redacts_it() -> None:
    descriptor = ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login?ray=RAY_CANARY&token=TOKEN_CANARY",
        site_key="0x-key",
    )

    task = ProviderTaskCompiler().compile("twocaptcha", descriptor)

    assert task["websiteURL"].endswith("?ray=RAY_CANARY&token=TOKEN_CANARY")
    assert descriptor.public_dict()["page_url"] == "https://example.test/login"
    assert "RAY_CANARY" not in repr(descriptor)
    assert "TOKEN_CANARY" not in repr(descriptor)
