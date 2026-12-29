"""The read-time freshness probe is a fetch, so it obeys egress policy.

It used a plain client with redirects on: a cached URL (or a redirect from it)
could reach loopback and other addresses every other fetch refuses.
"""

from __future__ import annotations

import pytest

from hydra_aci.egress import EgressDenied, EgressGrant, EgressPolicy
from hydra_aci.memory.freshness import (
    CachedValidators,
    FreshnessChecker,
    FreshnessPolicy,
    HttpxConditionalProbe,
)

from .loopback import recorder, to_loopback


@pytest.mark.asyncio
async def test_the_default_probe_never_reaches_loopback() -> None:
    with recorder() as server:
        with pytest.raises(EgressDenied):
            await HttpxConditionalProbe().conditional_get(f"http://127.0.0.1:{server.port}/admin")
        verdict = await FreshnessChecker(http_probe=HttpxConditionalProbe()).check_liveness(
            f"http://127.0.0.1:{server.port}/admin",
            CachedValidators(etag='"v1"'),
            policy=FreshnessPolicy(observed_at=0.0),
        )

    assert (verdict.fresh, verdict.reason) == (False, "probe_failed")
    assert server.requests == []


@pytest.mark.asyncio
async def test_a_redirect_from_the_probe_is_checked_too() -> None:
    # public.test is granted; the literal loopback address it redirects to is not.
    policy = EgressPolicy(resolver=to_loopback, grant=EgressGrant.from_values(hosts=["public.test"]))
    with recorder() as internal:
        location = f"http://127.0.0.1:{internal.port}/admin"
        with recorder(lambda _e: (302, {"Location": location}, b"")) as public:
            probe = HttpxConditionalProbe(egress_policy_source=lambda: policy)
            with pytest.raises(EgressDenied):
                await probe.conditional_get(f"http://public.test:{public.port}/page")

    assert len(public.requests) == 1
    assert internal.requests == []


@pytest.mark.asyncio
async def test_an_allowed_probe_still_validates() -> None:
    policy = EgressPolicy(resolver=to_loopback, grant=EgressGrant.from_values(hosts=["site.test"]))
    with recorder(lambda _e: (304, {"ETag": '"v1"'}, b"")) as server:
        probe = HttpxConditionalProbe(egress_policy_source=lambda: policy)
        result = await probe.conditional_get(f"http://site.test:{server.port}/", etag='"v1"')

    assert result == {"status": 304, "etag": '"v1"', "last_modified": None}
    assert server.requests[0]["method"] == "HEAD"
    assert server.requests[0]["headers"]["if-none-match"] == '"v1"'
