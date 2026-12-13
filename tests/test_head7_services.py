from __future__ import annotations

from types import SimpleNamespace
from typing import Dict
from unittest.mock import AsyncMock, Mock

import pytest

import hydra_aci.heads.head7_router as router_module
from hydra_aci.heads.head7_router import HitlRouter


class JsonResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class TextResponse:
    def __init__(self, text: str):
        self.text = text


class Client:
    def __init__(self, *, posts=(), gets=()):
        self.posts = list(posts)
        self.gets = list(gets)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, *args, **kwargs):
        value = self.posts.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    async def get(self, *args, **kwargs):
        value = self.gets.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class Page:
    url = "https://example.com/login"

    def __init__(self, selectors=None, *, site_key="site-key"):
        self.selectors = selectors or {}
        self.site_key = site_key
        self.evaluations = []
        self.fills = []

    async def evaluate(self, expression, arg=None):
        self.evaluations.append((expression, arg))
        return self.site_key

    async def query_selector(self, selector):
        return self.selectors.get(selector)

    async def fill(self, selector, value):
        self.fills.append((selector, value))


def _client(monkeypatch, client: Client) -> None:
    monkeypatch.setattr(router_module.httpx, "AsyncClient", lambda **kwargs: client)


@pytest.mark.asyncio
async def test_auto_solver_selection_and_missing_dependency(monkeypatch) -> None:
    router = HitlRouter()
    config = SimpleNamespace(capsolver_api_key="cap", twocaptcha_api_key="two")
    monkeypatch.setattr(router_module, "HTTPX_AVAILABLE", False)
    assert await router._try_auto_solve("recaptcha", config, Page()) is False

    monkeypatch.setattr(router_module, "HTTPX_AVAILABLE", True)
    cap = AsyncMock(return_value=True)
    two = AsyncMock(return_value=True)
    monkeypatch.setattr(router, "_solve_capsolver", cap)
    monkeypatch.setattr(router, "_solve_twocaptcha", two)
    assert await router._try_auto_solve("recaptcha", config, Page()) is True
    cap.assert_awaited_once()
    config.capsolver_api_key = None
    assert await router._try_auto_solve("hcaptcha", config, Page()) is True
    two.assert_awaited_once()
    config.twocaptcha_api_key = None
    assert await router._try_auto_solve("turnstile", config, Page()) is False


@pytest.mark.asyncio
async def test_capsolver_success_and_failure_states(monkeypatch) -> None:
    router = HitlRouter()
    page = Page()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)
    monkeypatch.setattr(router_module.asyncio, "sleep", AsyncMock())

    _client(monkeypatch, Client(posts=[JsonResponse({"errorId": 1, "errorDescription": "bad"})]))
    assert await router._solve_capsolver("key", "recaptcha", page) is False

    _client(monkeypatch, Client(posts=[JsonResponse({"errorId": 0})]))
    assert await router._solve_capsolver("key", "recaptcha", page) is False

    _client(
        monkeypatch,
        Client(posts=[JsonResponse({"errorId": 0, "taskId": "1"}), JsonResponse({"status": "ready", "solution": {"token": "solved"}})]),
    )
    assert await router._solve_capsolver("key", "turnstile", page) is True
    # H7 forwards the DOM-write intent to _inject_solution (which delegates to
    # Head 5); the per-call camouflage is threaded through as a kwarg.
    inject.assert_awaited_with(page, "turnstile", "solved", camouflage=None)

    _client(
        monkeypatch,
        Client(posts=[JsonResponse({"errorId": 0, "taskId": "1"}), JsonResponse({"status": "failed"})]),
    )
    assert await router._solve_capsolver("key", "hcaptcha", page) is False

    processing = [JsonResponse({"status": "processing"}) for _ in range(30)]
    _client(monkeypatch, Client(posts=[JsonResponse({"errorId": 0, "taskId": "1"}), *processing]))
    assert await router._solve_capsolver("key", "unknown", None) is False

    _client(monkeypatch, Client(posts=[RuntimeError("offline")]))
    assert await router._solve_capsolver("key", "recaptcha", page) is False


@pytest.mark.asyncio
async def test_twocaptcha_success_and_failure_states(monkeypatch) -> None:
    router = HitlRouter()
    page = Page()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)
    monkeypatch.setattr(router_module.asyncio, "sleep", AsyncMock())

    _client(monkeypatch, Client(posts=[TextResponse("ERROR_BAD_KEY")]))
    assert await router._solve_twocaptcha("key", "recaptcha", page) is False

    _client(monkeypatch, Client(posts=[TextResponse("OK|1")], gets=[TextResponse("OK|token")]))
    assert await router._solve_twocaptcha("key", "hcaptcha", page) is True
    inject.assert_awaited_with(page, "hcaptcha", "token", camouflage=None)

    _client(
        monkeypatch,
        Client(posts=[TextResponse("OK|1")], gets=[TextResponse("CAPCHA_NOT_READY"), TextResponse("ERROR")]),
    )
    assert await router._solve_twocaptcha("key", "turnstile", page) is False

    _client(
        monkeypatch,
        Client(posts=[TextResponse("OK|1")], gets=[TextResponse("CAPCHA_NOT_READY") for _ in range(30)]),
    )
    assert await router._solve_twocaptcha("key", "unknown", None) is False

    _client(monkeypatch, Client(posts=[RuntimeError("offline")]))
    assert await router._solve_twocaptcha("key", "recaptcha", page) is False


@pytest.mark.asyncio
async def test_resolution_pipeline_covers_auto_totp_human_and_escalation(monkeypatch) -> None:
    page = Page()
    allowed = SimpleNamespace(is_capability_allowed=lambda domain: True)
    denied = SimpleNamespace(is_capability_allowed=lambda domain: False)

    router = HitlRouter(interactive=True)
    monkeypatch.setattr(router, "_try_auto_solve", AsyncMock(return_value=True))
    assert await router.resolve_challenge(page, "recaptcha", allowed) is True

    monkeypatch.setattr(router, "_try_auto_solve", AsyncMock(return_value=False))
    monkeypatch.setattr(router, "_try_totp", AsyncMock(return_value=True))
    assert await router.resolve_challenge(page, "mfa", allowed) is True

    prompt = AsyncMock(side_effect=[True, False, True])
    monkeypatch.setattr(router, "_prompt_human", prompt)
    assert await router.resolve_challenge(page, "3d_secure", denied) is True
    assert await router.resolve_challenge(page, "3d_secure", denied) is True

    router.interactive = False
    assert await router.resolve_challenge(page, "turnstile", denied) is False


@pytest.mark.asyncio
async def test_totp_injection_paths(monkeypatch) -> None:
    router = HitlRouter()
    empty_vault = SimpleNamespace(get_secret=Mock(side_effect=KeyError("no secret")))
    assert await router._try_totp(Page(), SimpleNamespace(), vault=empty_vault) is False

    input_element = SimpleNamespace(fill=AsyncMock())
    submit_element = SimpleNamespace(click=AsyncMock())
    page = Page(
        {
            "input[name='otp']": input_element,
            "button[type='submit']": submit_element,
        }
    )
    monkeypatch.setattr(router, "generate_totp", lambda secret: "123456")
    vault = SimpleNamespace(get_secret=Mock(return_value="SECRET"))
    # H7 locates the elements but delegates the fill + submit to Head 5; the
    # SimpleNamespace elements are forwarded to the camouflage seam untouched.
    cam = AsyncMock()
    assert await router._try_totp(page, SimpleNamespace(), vault=vault, camouflage=cam) is True
    cam.human_type.assert_awaited_once_with(input_element, "123456", is_secret=True)
    cam.human_move_and_click.assert_awaited_once_with(page, element=submit_element)
    input_element.fill.assert_not_awaited()
    submit_element.click.assert_not_awaited()
    vault.get_secret.assert_called()

    monkeypatch.setattr(router, "generate_totp", Mock(side_effect=ValueError("bad secret")))
    bad_vault = SimpleNamespace(get_secret=Mock(return_value="BAD"))
    assert await router._try_totp(Page(), SimpleNamespace(), vault=bad_vault, camouflage=AsyncMock()) is False


@pytest.mark.asyncio
async def test_totp_sources_secret_from_head6_vault(tmp_path, monkeypatch) -> None:
    """The TOTP seed must live in Head 6, never in config or the environment.

    This is the Task 9 boundary fix: ``_try_totp`` used to read
    ``config.totp_secret`` or ``os.environ['HYDRA_TOTP_SECRET']`` directly.
    It must now resolve the seed from a real ``SecurityVault`` via a
    domain-scoped ``get_secret`` lookup.
    """
    from hydra_aci.heads.head6_vault import SecurityVault

    vault = SecurityVault(storage_path=str(tmp_path / "vault.json"))
    vault.set_secret(
        "totp:example.com",
        "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
        domain="example.com",
    )

    input_element = SimpleNamespace(fill=AsyncMock())
    page = Page({"input[name='otp']": input_element})
    router = HitlRouter()
    config = SimpleNamespace()  # no totp_secret attribute at all

    captured: Dict[str, str] = {}

    def _fake_generate(secret, **kwargs):
        captured["secret"] = secret
        return "654321"

    monkeypatch.setattr(router, "generate_totp", _fake_generate)

    cam = AsyncMock()
    assert await router._try_totp(page, config, vault=vault, camouflage=cam) is True
    assert captured["secret"] == "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    # The generated code is typed via Head 5's human_type (is_secret=True),
    # never a raw element.fill in H7.
    cam.human_type.assert_awaited_once_with(input_element, "654321", is_secret=True)
    input_element.fill.assert_not_awaited()
    assert not hasattr(config, "totp_secret")


@pytest.mark.asyncio
async def test_totp_ignores_config_attr_and_environment(monkeypatch) -> None:
    """No vault available -> fail closed; never fall back to config/env secrets."""
    monkeypatch.setenv("HYDRA_TOTP_SECRET", "SHOULD_NOT_BE_USED")
    router = HitlRouter()
    config = SimpleNamespace(totp_secret="SHOULD_ALSO_NOT_BE_USED")

    assert await router._try_totp(Page(), config) is False


@pytest.mark.asyncio
async def test_totp_uses_router_bound_vault_when_not_passed_explicitly(monkeypatch) -> None:
    """A vault bound at ``HitlRouter(vault=...)`` construction is honored."""
    vault = SimpleNamespace(get_secret=Mock(return_value="BOUND_SECRET"))
    cam = AsyncMock()
    router = HitlRouter(vault=vault, camouflage=cam)
    input_element = SimpleNamespace(fill=AsyncMock())
    page = Page({"input[name='otp']": input_element})
    monkeypatch.setattr(router, "generate_totp", lambda secret: "111222")

    # Both the router-bound vault AND the router-bound camouflage are honored
    # when neither is passed explicitly to _try_totp.
    assert await router._try_totp(page, SimpleNamespace()) is True
    cam.human_type.assert_awaited_once_with(input_element, "111222", is_secret=True)
    input_element.fill.assert_not_awaited()


def test_totp_matches_rfc_vector(monkeypatch) -> None:
    import time

    monkeypatch.setattr(time, "time", lambda: 59)
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert HitlRouter().generate_totp(secret, digits=8) == "94287082"


@pytest.mark.asyncio
async def test_vnc_lifecycle() -> None:
    router = HitlRouter(vnc_proxy_url="https://vnc.example/base/")
    assert await router.start_vnc_proxy("session") == {"vnc_url": "https://vnc.example/base/session"}
    assert await router.stop_vnc_proxy("session") is True
    assert await HitlRouter().start_vnc_proxy("session") == {"vnc_url": None}


# --- WS6.4: Cloudflare managed interstitial wait-and-recheck ------------------

@pytest.mark.asyncio
async def test_cloudflare_self_clear_returns_true_when_interstitial_clears():
    router = HitlRouter()
    calls = {"n": 0}

    class _Page:
        async def evaluate(self, js):
            calls["n"] += 1
            return calls["n"] < 3  # blocking on polls 1-2, cleared on 3

    assert await router._await_cloudflare_self_clear(_Page(), attempts=5, interval=0) is True


@pytest.mark.asyncio
async def test_cloudflare_self_clear_returns_false_when_interstitial_persists():
    router = HitlRouter()

    class _Page:
        async def evaluate(self, js):
            return True  # never clears

    assert await router._await_cloudflare_self_clear(_Page(), attempts=3, interval=0) is False


@pytest.mark.asyncio
async def test_resolve_challenge_waits_out_cloudflare_managed_without_escalating():
    """A cloudflare-managed interstitial that self-clears resolves by WAITING --
    no solver run, no HITL escalation."""
    router = HitlRouter()
    # If it escalated, these would be invoked; make them explode to prove they aren't.
    router._prompt_human = AsyncMock(side_effect=AssertionError("must not escalate to HITL"))

    class _Page:
        url = "https://protected.example"

        async def evaluate(self, js):
            return False  # interstitial already cleared on the first poll

    resolved = await router.resolve_challenge(_Page(), "cloudflare-managed", config=None)
    assert resolved is True
