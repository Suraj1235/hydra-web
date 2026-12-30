"""
Tests for hydra_aci.compliance — RobotsPolicy and RateLimiter.

All tests are self-contained: no real network calls are made.
The httpx fetch in RobotsPolicy is monkeypatched via pytest's monkeypatch
fixture or unittest.mock.patch.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hydra_aci.compliance import RateLimiter, RobotsPolicy
from hydra_aci.egress import EgressPolicy


@pytest.fixture(autouse=True)
def _public_addresses(monkeypatch):
    """No name is looked up either: some CI machines resolve api.github.com to a
    loopback address, which the egress policy refuses before the mocked fetch."""

    async def resolve(host, port, *, dns_timeout=5.0):
        return ("93.184.216.34",)

    monkeypatch.setattr(EgressPolicy, "_resolve_addresses", staticmethod(resolve))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_mock_response(status_code: int, text: str, headers: dict | None = None) -> MagicMock:
    """Return a mock httpx.Response-alike.

    ``headers`` defaults to a real empty dict (not an auto-speccing
    MagicMock attribute) so code under test can safely call
    ``response.headers.get(...)`` and get a real ``None`` for absent keys.
    """
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.headers = headers if headers is not None else {}
    return resp


def _robots_txt_deny_admin() -> str:
    """Minimal robots.txt that disallows /admin for all agents."""
    return "User-agent: *\nDisallow: /admin\n"


def _robots_txt_deny_all() -> str:
    """robots.txt that disallows everything for all agents."""
    return "User-agent: *\nDisallow: /\n"


def _robots_txt_allow_all() -> str:
    """robots.txt that explicitly allows everything."""
    return "User-agent: *\nAllow: /\n"


# ---------------------------------------------------------------------------
# RobotsPolicy — core allow/deny logic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_robots_policy_respect_false_always_allows():
    """When respect=False every URL is allowed without any fetch."""
    policy = RobotsPolicy(respect=False)
    # Should return True without touching the network
    assert await policy.allowed("https://example.com/admin") is True
    assert await policy.allowed("https://example.com/secret") is True


@pytest.mark.asyncio
async def test_robots_policy_allows_permitted_path():
    """Path not disallowed by robots.txt should return True."""
    mock_response = _make_mock_response(200, _robots_txt_deny_admin())

    async def mock_get(url, **_kwargs):
        return mock_response

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://example.com/public")

    assert result is True


@pytest.mark.asyncio
async def test_robots_policy_denies_disallowed_path():
    """Path explicitly disallowed in robots.txt should return False."""
    mock_response = _make_mock_response(200, _robots_txt_deny_admin())

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://example.com/admin")

    assert result is False


@pytest.mark.asyncio
async def test_robots_policy_disallow_all():
    """Robots.txt disallowing / blocks every path."""
    mock_response = _make_mock_response(200, _robots_txt_deny_all())

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://example.com/anything")

    assert result is False


@pytest.mark.asyncio
async def test_robots_policy_404_fails_open():
    """A 404 robots.txt response should allow all URLs (fail open)."""
    mock_response = _make_mock_response(404, "")

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://example.com/any/path")

    assert result is True


@pytest.mark.asyncio
async def test_robots_policy_403_denies_all():
    """HTTP 403 on robots.txt should be treated as disallow-all."""
    mock_response = _make_mock_response(403, "")

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://example.com/page")

    assert result is False


@pytest.mark.asyncio
async def test_robots_policy_403_with_retry_after_fails_open():
    """A 403 on robots.txt that carries a Retry-After header is a transient
    rate-limit response, not an authoritative robots disallow — must fail
    open (regression for real-world api.github.com/robots.txt: a shared-IP
    rate limit returned 403 with a rate-limit body/headers, and the old code
    misclassified that identically to a genuine 'Disallow: /', permanently
    blocking a legitimate structured-first API call for the whole process)."""
    mock_response = _make_mock_response(403, "API rate limit exceeded for 1.2.3.4", headers={"Retry-After": "60"})

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://api.github.com/repos/python/cpython")

    assert result is True


@pytest.mark.asyncio
async def test_robots_policy_403_with_ratelimit_remaining_zero_fails_open():
    """A 403 carrying the de-facto X-RateLimit-Remaining: 0 convention is
    also a transient quota signal, not a robots disallow — must fail open."""
    mock_response = _make_mock_response(
        403, "API rate limit exceeded", headers={"X-RateLimit-Remaining": "0"}
    )

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://api.github.com/repos/python/cpython")

    assert result is True


@pytest.mark.asyncio
async def test_robots_policy_403_cloudflare_challenge_fails_open():
    """P2.2: a 403 on robots.txt that is a Cloudflare anti-bot INTERSTITIAL
    (header signals server=cloudflare + cf-mitigated/cf-ray, or the 'Just a
    moment…' body) is a 'prove you're a browser' challenge, NOT an authoritative
    robots disallow -- must fail open (symmetric with the rate-limit fail-open),
    else the whole origin is cached disallow-all for the process."""
    # header-signal variant
    hdr = _make_mock_response(403, "Just a moment...",
                              headers={"Server": "cloudflare", "cf-mitigated": "challenge"})
    policy = RobotsPolicy(respect=True, user_agent="HydraACI")
    with patch("httpx.AsyncClient") as mock_client_cls:
        mc = AsyncMock()
        mc.get = AsyncMock(return_value=hdr)
        mc.__aenter__ = AsyncMock(return_value=mc)
        mc.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mc
        assert await policy.allowed("https://www.example.com/page") is True

    # body-marker variant (no cf headers, just the interstitial page)
    body = _make_mock_response(403, "<html><title>Just a moment...</title>"
                                    "<div class='cf-browser-verification'></div></html>")
    policy2 = RobotsPolicy(respect=True, user_agent="HydraACI")
    with patch("httpx.AsyncClient") as mock_client_cls:
        mc = AsyncMock()
        mc.get = AsyncMock(return_value=body)
        mc.__aenter__ = AsyncMock(return_value=mc)
        mc.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mc
        assert await policy2.allowed("https://www.example.com/page") is True


@pytest.mark.asyncio
async def test_robots_policy_403_genuine_disallow_still_denies():
    """Guard against over-broad fail-open: a plain 403 with NO rate-limit and NO
    Cloudflare-challenge signal is still treated as an authoritative disallow."""
    plain = _make_mock_response(403, "Forbidden")
    policy = RobotsPolicy(respect=True, user_agent="HydraACI")
    with patch("httpx.AsyncClient") as mock_client_cls:
        mc = AsyncMock()
        mc.get = AsyncMock(return_value=plain)
        mc.__aenter__ = AsyncMock(return_value=mc)
        mc.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mc
        assert await policy.allowed("https://www.example.com/page") is False


@pytest.mark.asyncio
async def test_robots_policy_403_rate_limited_does_not_poison_cache():
    """A rate-limited 403 must not be cached as a disallow-all for the
    origin: once the rate limit clears, a subsequent fetch should be able
    to see the real robots.txt (regression: the old code cached the
    synthesized 'Disallow: /' parser exactly like a real one, so a
    transient rate limit permanently blackholed the origin for the rest
    of the process)."""
    rate_limited = _make_mock_response(403, "rate limited", headers={"Retry-After": "1"})
    real_allow = _make_mock_response(200, _robots_txt_allow_all())

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=[rate_limited, real_allow])
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        first = await policy.allowed("https://api.github.com/repos/python/cpython")
        second = await policy.allowed("https://api.github.com/repos/python/cpython")

    assert first is True  # fail-open on the rate-limited attempt
    assert second is True  # real robots.txt (allow-all) fetched on retry
    assert mock_client.get.call_count == 2  # not cached — refetched


@pytest.mark.asyncio
async def test_robots_policy_fetch_error_fails_open():
    """Network errors during robots.txt fetch should allow the URL (fail open)."""
    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(side_effect=Exception("connection refused"))
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        result = await policy.allowed("https://example.com/page")

    assert result is True


@pytest.mark.asyncio
async def test_robots_policy_caches_per_origin():
    """robots.txt for a given origin should be fetched exactly once."""
    mock_response = _make_mock_response(200, _robots_txt_deny_admin())

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        await policy.allowed("https://example.com/public")
        await policy.allowed("https://example.com/other")

        # Only one GET should have been issued for the same origin
        assert mock_client.get.call_count == 1


@pytest.mark.asyncio
async def test_robots_policy_different_origins_fetched_separately():
    """Different origins each get their own robots.txt fetch."""
    mock_response = _make_mock_response(200, _robots_txt_allow_all())

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        await policy.allowed("https://site-a.com/page")
        await policy.allowed("https://site-b.com/page")

        # Two distinct origins → two GET calls
        assert mock_client.get.call_count == 2


@pytest.mark.asyncio
async def test_robots_policy_clear_cache():
    """clear_cache() forces a re-fetch on the next allowed() call."""
    mock_response = _make_mock_response(200, _robots_txt_deny_admin())

    policy = RobotsPolicy(respect=True, user_agent="HydraACI")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        await policy.allowed("https://example.com/public")
        assert mock_client.get.call_count == 1

        policy.clear_cache()

        await policy.allowed("https://example.com/public")
        # Must have fetched again after cache clear
        assert mock_client.get.call_count == 2


@pytest.mark.asyncio
async def test_robots_policy_custom_user_agent_respected():
    """A custom user_agent is passed to can_fetch lookups."""
    # Robots.txt that disallows /private for the custom agent only
    robots_body = "User-agent: CustomBot\nDisallow: /private\n"
    mock_response = _make_mock_response(200, robots_body)

    policy = RobotsPolicy(respect=True, user_agent="CustomBot")

    with patch("httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client_cls.return_value = mock_client

        # /private should be blocked for "CustomBot"
        assert await policy.allowed("https://example.com/private") is False
        # /public should be allowed
        assert await policy.allowed("https://example.com/public") is True


# ---------------------------------------------------------------------------
# RateLimiter — constructor validation
# ---------------------------------------------------------------------------


def test_rate_limiter_rejects_non_positive_rate():
    """RateLimiter must raise ValueError for rate_per_sec <= 0."""
    with pytest.raises(ValueError):
        RateLimiter(rate_per_sec=0.0)

    with pytest.raises(ValueError):
        RateLimiter(rate_per_sec=-1.0)


# ---------------------------------------------------------------------------
# RateLimiter — timing tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limiter_single_acquire_is_immediate():
    """The first acquire() on a fresh bucket should return without sleeping."""
    limiter = RateLimiter(rate_per_sec=1.0, per_domain=True, burst=1)

    start = time.monotonic()
    await limiter.acquire("example.com")
    elapsed = time.monotonic() - start

    # Should complete in well under 100 ms
    assert elapsed < 0.1, f"First acquire took too long: {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_rate_limiter_two_calls_are_spaced():
    """Two consecutive acquires at 1 rps must be at least ~1 s apart."""
    limiter = RateLimiter(rate_per_sec=1.0, per_domain=True, burst=1)

    start = time.monotonic()
    await limiter.acquire("example.com")
    await limiter.acquire("example.com")
    elapsed = time.monotonic() - start

    # The pair should take at least 0.9 s (generous lower bound to avoid flakiness)
    assert elapsed >= 0.9, f"Two 1-rps acquires took only {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_rate_limiter_spacing_high_rate():
    """At 10 rps consecutive acquires should each be ~0.1 s apart."""
    limiter = RateLimiter(rate_per_sec=10.0, per_domain=True, burst=1)

    start = time.monotonic()
    await limiter.acquire("fast.com")
    await limiter.acquire("fast.com")
    elapsed = time.monotonic() - start

    # Expect between 0.05 s and 0.5 s for the pair
    assert elapsed >= 0.05, f"Two 10-rps acquires took only {elapsed:.3f}s"
    assert elapsed < 0.5, f"Two 10-rps acquires took too long: {elapsed:.3f}s"


@pytest.mark.asyncio
async def test_rate_limiter_per_domain_false_shares_bucket():
    """With per_domain=False all keys share a single bucket."""
    limiter = RateLimiter(rate_per_sec=1.0, per_domain=False, burst=1)

    start = time.monotonic()
    await limiter.acquire("site-a.com")   # uses __global__ bucket
    await limiter.acquire("site-b.com")   # also uses __global__ bucket → must wait
    elapsed = time.monotonic() - start

    assert elapsed >= 0.9, (
        f"Shared-bucket acquires across different keys should be spaced: {elapsed:.3f}s"
    )


@pytest.mark.asyncio
async def test_rate_limiter_per_domain_true_independent_buckets():
    """With per_domain=True different keys do NOT block each other."""
    limiter = RateLimiter(rate_per_sec=1.0, per_domain=True, burst=1)

    start = time.monotonic()
    # Acquire for two distinct domains concurrently
    await asyncio.gather(
        limiter.acquire("site-a.com"),
        limiter.acquire("site-b.com"),
    )
    elapsed = time.monotonic() - start

    # Both should complete quickly (each has its own fresh bucket)
    assert elapsed < 0.3, (
        f"Independent-bucket acquires for different keys should be fast: {elapsed:.3f}s"
    )


@pytest.mark.asyncio
async def test_rate_limiter_burst_allows_initial_burst():
    """Burst > 1 allows that many immediate acquires before throttling."""
    burst = 3
    limiter = RateLimiter(rate_per_sec=1.0, per_domain=True, burst=burst)

    start = time.monotonic()
    for _ in range(burst):
        await limiter.acquire("burst.com")
    elapsed = time.monotonic() - start

    # All burst tokens should be consumed without significant delay
    assert elapsed < 0.3, (
        f"Burst of {burst} should complete quickly: {elapsed:.3f}s"
    )

    # The (burst + 1)-th acquire should block
    start = time.monotonic()
    await limiter.acquire("burst.com")
    wait = time.monotonic() - start

    assert wait >= 0.9, f"Post-burst acquire should wait: {wait:.3f}s"
