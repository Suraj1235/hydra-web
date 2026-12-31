"""A #fragment never takes part in an egress decision: it is not sent on the wire."""

from __future__ import annotations

import pytest

from hydra_aci.core.netpolicy import EgressPolicy


@pytest.mark.asyncio
async def test_the_egress_decision_still_ignores_the_fragment() -> None:
    """THE OTHER BOUND. The policy must keep deciding on the defragged URL -- a
    fragment is never sent on the wire, so it must not become part of any
    security decision or of what gets cached/compared."""
    policy = EgressPolicy()

    with_fragment = await policy.evaluate("https://example.com/doc#design-philosophy")
    without = await policy.evaluate("https://example.com/doc")

    assert with_fragment.url == without.url
    assert "#" not in with_fragment.url
