"""Tests for the Head 7 captcha-solver provider chain (Task: best-in-class solvers).

Verifies:
  * Each NEW provider (_solve_capmonster / _solve_anticaptcha / _solve_nopecha)
    parses a mocked success token from its own JSON API shape and routes the
    token through the single injection boundary (_inject_solution), NOT via a
    direct page write from the solver.
  * _try_auto_solve builds a provider chain in the configured order and FALLS
    BACK to the next provider when an earlier one returns no token.
  * An operator's config.captcha_provider preference is tried first.
  * No configured key -> honest failure (no solver invoked).

Uses a monkeypatched httpx.AsyncClient (same approach as
tests/test_head7_services.py) so no network is touched.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import hydra_aci.heads.head7_router as router_module
from hydra_aci.heads.head7_router import HitlRouter


class JsonResponse:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class RecordingClient:
    """Fake httpx.AsyncClient that replays queued responses and records URLs."""

    def __init__(self, *, posts=(), gets=()):
        self.posts = list(posts)
        self.gets = list(gets)
        self.post_urls = []
        self.get_urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, *args, **kwargs):
        self.post_urls.append(url)
        value = self.posts.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    async def get(self, url, *args, **kwargs):
        self.get_urls.append(url)
        value = self.gets.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class Page:
    url = "https://example.com/login"

    def __init__(self, *, site_key="site-key"):
        self.site_key = site_key
        self.evaluations = []

    async def evaluate(self, expression, arg=None):
        self.evaluations.append((expression, arg))
        return self.site_key


def _install_client(monkeypatch, client) -> RecordingClient:
    monkeypatch.setattr(router_module.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(router_module.asyncio, "sleep", AsyncMock())
    return client


# ---------------------------------------------------------------------------
# Per-provider mocked-token parsing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_capmonster_parses_success_token_and_routes_through_injection(monkeypatch):
    router = HitlRouter()
    page = Page()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)

    client = _install_client(
        monkeypatch,
        RecordingClient(posts=[
            JsonResponse({"errorId": 0, "taskId": "cm-1"}),
            JsonResponse({"status": "ready", "solution": {"gRecaptchaResponse": "CM_TOKEN"}}),
        ]),
    )

    assert await router._solve_capmonster("cm-key", "recaptcha", page) is True
    inject.assert_awaited_once_with(page, "recaptcha", "CM_TOKEN")
    # Hit the CapMonster host, not some other provider's.
    assert all("capmonster.cloud" in u for u in client.post_urls)


@pytest.mark.asyncio
async def test_anticaptcha_parses_success_token_and_routes_through_injection(monkeypatch):
    router = HitlRouter()
    page = Page()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)

    client = _install_client(
        monkeypatch,
        RecordingClient(posts=[
            JsonResponse({"errorId": 0, "taskId": "ac-1"}),
            JsonResponse({"status": "ready", "solution": {"token": "AC_TOKEN"}}),
        ]),
    )

    assert await router._solve_anticaptcha("ac-key", "turnstile", page) is True
    inject.assert_awaited_once_with(page, "turnstile", "AC_TOKEN")
    assert all("anti-captcha.com" in u for u in client.post_urls)


@pytest.mark.asyncio
async def test_nopecha_parses_success_token_and_routes_through_injection(monkeypatch):
    router = HitlRouter()
    page = Page()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)

    client = _install_client(
        monkeypatch,
        RecordingClient(
            posts=[JsonResponse({"data": "job-123"})],
            gets=[
                JsonResponse({"error": 14, "message": "Incomplete job"}),
                JsonResponse({"data": ["NOPE_TOKEN"]}),
            ],
        ),
    )

    assert await router._solve_nopecha("nope-key", "hcaptcha", page) is True
    inject.assert_awaited_once_with(page, "hcaptcha", "NOPE_TOKEN")
    assert all("nopecha.com" in u for u in client.post_urls + client.get_urls)


# ---------------------------------------------------------------------------
# Honest failures (no fabricated success)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_capmonster_create_error_is_honest_failure(monkeypatch):
    router = HitlRouter()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)
    _install_client(monkeypatch, RecordingClient(posts=[JsonResponse({"errorId": 1, "errorDescription": "bad key"})]))
    assert await router._solve_capmonster("cm-key", "recaptcha", Page()) is False
    inject.assert_not_awaited()


@pytest.mark.asyncio
async def test_nopecha_terminal_error_is_honest_failure(monkeypatch):
    router = HitlRouter()
    _install_client(monkeypatch, RecordingClient(posts=[JsonResponse({"error": 3, "message": "invalid key"})]))
    assert await router._solve_nopecha("nope-key", "recaptcha", Page()) is False


@pytest.mark.asyncio
async def test_solver_does_not_write_to_page_directly(monkeypatch):
    """A solved token must reach _inject_solution; the solver itself must not
    touch the page beyond the read-only sitekey evaluate."""
    router = HitlRouter()
    page = Page()
    inject = AsyncMock()
    monkeypatch.setattr(router, "_inject_solution", inject)
    _install_client(
        monkeypatch,
        RecordingClient(posts=[
            JsonResponse({"errorId": 0, "taskId": "cm-1"}),
            JsonResponse({"status": "ready", "solution": {"gRecaptchaResponse": "TOK"}}),
        ]),
    )
    assert await router._solve_capmonster("cm-key", "recaptcha", page) is True
    inject.assert_awaited_once()
    # The only page.evaluate the solver performs is the read-only sitekey probe.
    assert len(page.evaluations) == 1


# ---------------------------------------------------------------------------
# Provider chain: ordering, fallback, preference, no-key
# ---------------------------------------------------------------------------

def _all_keys_config(**overrides):
    base = dict(
        capsolver_api_key="cap",
        capmonster_api_key="cm",
        anticaptcha_api_key="ac",
        twocaptcha_api_key="two",
        nopecha_api_key="nope",
        captcha_provider=None,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_chain_default_order_and_fallback(monkeypatch):
    """Default order capsolver->capmonster->anticaptcha->twocaptcha->nopecha;
    the chain falls back past providers that return no token."""
    router = HitlRouter()
    calls = []

    def _stub(name, result):
        async def _solver(key, challenge_type, page):
            calls.append(name)
            return result
        return _solver

    monkeypatch.setattr(router, "_solve_capsolver", _stub("capsolver", False))
    monkeypatch.setattr(router, "_solve_capmonster", _stub("capmonster", False))
    monkeypatch.setattr(router, "_solve_anticaptcha", _stub("anticaptcha", True))
    monkeypatch.setattr(router, "_solve_twocaptcha", _stub("twocaptcha", True))
    monkeypatch.setattr(router, "_solve_nopecha", _stub("nopecha", True))

    result = await router._try_auto_solve("recaptcha", _all_keys_config(), Page())
    assert result is True
    # Stops at the first success (anticaptcha); later providers never tried.
    assert calls == ["capsolver", "capmonster", "anticaptcha"]


@pytest.mark.asyncio
async def test_chain_respects_operator_preference(monkeypatch):
    """config.captcha_provider is promoted to the front of the chain."""
    router = HitlRouter()
    calls = []

    def _stub(name, result):
        async def _solver(key, challenge_type, page):
            calls.append(name)
            return result
        return _solver

    for name in ("capsolver", "capmonster", "anticaptcha", "twocaptcha"):
        monkeypatch.setattr(router, f"_solve_{name}", _stub(name, False))
    monkeypatch.setattr(router, "_solve_nopecha", _stub("nopecha", True))

    result = await router._try_auto_solve(
        "recaptcha", _all_keys_config(captcha_provider="nopecha"), Page()
    )
    assert result is True
    # nopecha tried FIRST despite being last in the default order.
    assert calls[0] == "nopecha"


@pytest.mark.asyncio
async def test_chain_skips_providers_without_keys(monkeypatch):
    """Only providers with a key present are tried; a SimpleNamespace missing
    the newer attrs must not raise (getattr default None)."""
    router = HitlRouter()
    calls = []

    def _stub(name, result):
        async def _solver(key, challenge_type, page):
            calls.append(name)
            return result
        return _solver

    for name in ("capsolver", "capmonster", "anticaptcha", "twocaptcha", "nopecha"):
        monkeypatch.setattr(router, f"_solve_{name}", _stub(name, name == "twocaptcha"))

    # Legacy-shaped config: only capsolver + twocaptcha attrs exist.
    config = SimpleNamespace(capsolver_api_key=None, twocaptcha_api_key="two")
    result = await router._try_auto_solve("hcaptcha", config, Page())
    assert result is True
    assert calls == ["twocaptcha"]


@pytest.mark.asyncio
async def test_no_key_is_honest_failure(monkeypatch):
    """With no configured keys, _try_auto_solve returns False and calls nothing."""
    router = HitlRouter()

    async def _boom(*args, **kwargs):
        raise AssertionError("no solver should be invoked without a key")

    for name in ("capsolver", "capmonster", "anticaptcha", "twocaptcha", "nopecha"):
        monkeypatch.setattr(router, f"_solve_{name}", _boom)

    config = SimpleNamespace(
        capsolver_api_key=None,
        capmonster_api_key=None,
        anticaptcha_api_key=None,
        twocaptcha_api_key=None,
        nopecha_api_key=None,
        captcha_provider=None,
    )
    assert await router._try_auto_solve("recaptcha", config, Page()) is False


@pytest.mark.asyncio
async def test_chain_falls_back_when_provider_raises(monkeypatch):
    """A provider that raises is treated as a failure; the chain continues."""
    router = HitlRouter()
    calls = []

    async def _raiser(key, challenge_type, page):
        calls.append("capsolver")
        raise RuntimeError("offline")

    async def _ok(key, challenge_type, page):
        calls.append("capmonster")
        return True

    monkeypatch.setattr(router, "_solve_capsolver", _raiser)
    monkeypatch.setattr(router, "_solve_capmonster", _ok)

    config = SimpleNamespace(capsolver_api_key="cap", capmonster_api_key="cm")
    assert await router._try_auto_solve("recaptcha", config, Page()) is True
    assert calls == ["capsolver", "capmonster"]


@pytest.mark.asyncio
async def test_httpx_unavailable_short_circuits(monkeypatch):
    router = HitlRouter()
    monkeypatch.setattr(router_module, "HTTPX_AVAILABLE", False)
    assert await router._try_auto_solve("recaptcha", _all_keys_config(), Page()) is False
