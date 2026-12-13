"""Red tests for Task 12 (H8 live web memory) read-time freshness/liveness.

Covers the contract declared in ``hydra_aci/memory/freshness.py``:
- FreshnessChecker.check_liveness() never reports fresh=True purely from a
  cached generation's own stored fingerprint.
- Conditional-probe revalidation via ETag / Last-Modified.
- Source-typed TTL resolution (openapi/graphql long, observed_xhr/dom short).
- revalidate=False opt-out is reported honestly (not as a live match).

Task 12 Wave 1 (Agent Fresh): FreshnessChecker.check_liveness is implemented;
all tests below are live (no more skip marks).
"""
import time

import pytest

from hydra_aci.memory.freshness import (
    DEFAULT_SOURCE_TTL_SECONDS,
    CachedValidators,
    FreshnessChecker,
    FreshnessPolicy,
    FreshnessVerdict,
    SourceType,
)


class _FakeHttpProbe:
    """Test double satisfying the `_HttpProbe` protocol shape."""

    def __init__(self, response: dict):
        self._response = response
        self.calls = []

    async def conditional_get(self, url, *, etag=None, last_modified=None):
        self.calls.append({"url": url, "etag": etag, "last_modified": last_modified})
        return self._response


def test_source_ttl_defaults_are_ordered_long_lived_over_observed():
    """OpenAPI/GraphQL (versioned contracts) get longer TTLs than
    observed_xhr/dom (structural, can change on any deploy)."""
    assert DEFAULT_SOURCE_TTL_SECONDS[SourceType.OPENAPI.value] > DEFAULT_SOURCE_TTL_SECONDS[SourceType.OBSERVED_XHR.value]
    assert DEFAULT_SOURCE_TTL_SECONDS[SourceType.GRAPHQL.value] > DEFAULT_SOURCE_TTL_SECONDS[SourceType.DOM.value]


def test_freshness_policy_resolves_source_type_default_ttl():
    policy = FreshnessPolicy(source_type=SourceType.OPENAPI.value, observed_at=time.time())
    assert policy.resolved_max_age_seconds() == DEFAULT_SOURCE_TTL_SECONDS[SourceType.OPENAPI.value]


def test_freshness_policy_explicit_override_wins_over_source_default():
    policy = FreshnessPolicy(source_type=SourceType.OPENAPI.value, max_age_seconds=42)
    assert policy.resolved_max_age_seconds() == 42


def test_freshness_policy_never_observed_is_always_expired():
    policy = FreshnessPolicy(observed_at=None)
    assert policy.is_expired() is True


@pytest.mark.asyncio
async def test_check_liveness_never_returns_fresh_from_stored_fingerprint_alone():
    """Hard invariant: passing back the exact CachedValidators that were
    stored must NOT by itself produce fresh=True without a live probe."""
    checker = FreshnessChecker(http_probe=None)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time())
    verdict = await checker.check_liveness("https://example.com/api", validators)
    assert isinstance(verdict, FreshnessVerdict)
    # Even though validators "match themselves", no probe ran -> must not be
    # reported as a live-confirmed fresh result.
    assert verdict.reason != "live_match"


@pytest.mark.asyncio
async def test_check_liveness_304_reports_fresh_via_etag():
    probe = _FakeHttpProbe({"status": 304, "etag": '"abc123"', "last_modified": None})
    checker = FreshnessChecker(http_probe=probe)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time() - 10_000)
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time() - 10_000)
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is True
    assert verdict.reason == "not_modified_304"
    assert verdict.revalidated_via == "etag"
    assert len(probe.calls) == 1


@pytest.mark.asyncio
async def test_check_liveness_changed_etag_reports_stale():
    probe = _FakeHttpProbe({"status": 200, "etag": '"different"', "last_modified": None})
    checker = FreshnessChecker(http_probe=probe)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time() - 10_000)
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time() - 10_000)
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is False
    assert verdict.reason == "etag_mismatch"
    assert verdict.new_validators is not None
    assert verdict.new_validators.etag == '"different"'


@pytest.mark.asyncio
async def test_check_liveness_probe_failure_fails_closed():
    class _RaisingProbe:
        async def conditional_get(self, url, *, etag=None, last_modified=None):
            raise ConnectionError("boom")

    checker = FreshnessChecker(http_probe=_RaisingProbe())
    validators = CachedValidators(etag='"abc123"', checked_at=time.time() - 10_000)
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time() - 10_000)
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is False
    assert verdict.reason == "probe_failed"


@pytest.mark.asyncio
async def test_check_liveness_revalidate_disabled_is_reported_honestly():
    checker = FreshnessChecker(http_probe=None)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time())
    policy = FreshnessPolicy(observed_at=time.time(), revalidate=False)
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is True
    assert verdict.reason == "revalidate_disabled"
    assert verdict.reason != "live_match"


@pytest.mark.asyncio
async def test_check_liveness_ttl_within_window_skips_probe_reports_via_ttl():
    """Within the TTL window, no network round-trip should happen at all —
    but the verdict must say it took the TTL shortcut, not that it live-
    confirmed a match."""
    probe = _FakeHttpProbe({"status": 304, "etag": '"abc123"', "last_modified": None})
    checker = FreshnessChecker(http_probe=probe)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time())
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time())
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is True
    assert verdict.reason == "ttl_not_expired_no_probe_needed"
    assert verdict.reason != "live_match"
    assert verdict.revalidated_via is None
    assert len(probe.calls) == 0


@pytest.mark.asyncio
async def test_check_liveness_ttl_expired_triggers_probe():
    """Once the TTL window has elapsed, revalidate=True must actually
    contact the live source rather than trust the cache further."""
    probe = _FakeHttpProbe({"status": 304, "etag": '"abc123"', "last_modified": None})
    checker = FreshnessChecker(http_probe=probe)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time() - 10_000)
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time() - 10_000)
    assert policy.is_expired() is True
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert len(probe.calls) == 1
    assert verdict.fresh is True
    assert verdict.reason == "not_modified_304"


@pytest.mark.asyncio
async def test_check_liveness_last_modified_fallback_when_no_etag():
    """When no ETag is cached, the checker falls back to If-Modified-Since
    using Last-Modified, per the documented preference order."""
    probe = _FakeHttpProbe({"status": 304, "etag": None, "last_modified": "Wed, 01 Jan 2026 00:00:00 GMT"})
    checker = FreshnessChecker(http_probe=probe)
    validators = CachedValidators(last_modified="Wed, 01 Jan 2026 00:00:00 GMT", checked_at=time.time() - 10_000)
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time() - 10_000)
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is True
    assert verdict.reason == "not_modified_304"
    assert verdict.revalidated_via == "last_modified"
    assert probe.calls[0]["etag"] is None
    assert probe.calls[0]["last_modified"] == "Wed, 01 Jan 2026 00:00:00 GMT"


@pytest.mark.asyncio
async def test_check_liveness_no_probe_configured_fails_closed():
    """Expired TTL but no transport wired up: must fail closed, never
    silently report fresh."""
    checker = FreshnessChecker(http_probe=None)
    validators = CachedValidators(etag='"abc123"', checked_at=time.time() - 10_000)
    policy = FreshnessPolicy(source_type=SourceType.DOM.value, observed_at=time.time() - 10_000)
    verdict = await checker.check_liveness("https://example.com/", validators, policy=policy)
    assert verdict.fresh is False
    assert verdict.reason == "no_probe_configured"
