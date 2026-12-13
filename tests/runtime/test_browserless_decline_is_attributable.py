"""When the browserless rung declines, say so -- do not escalate in silence.

`_a3_direct_fetch_tools` ends with:

    payload = await self.sdk._direct_structured_fetch(target, goal, allow_tier_d_html=...)
    if payload is None:
        return []

A silent `return []`. The caller then escalates to the browser (tiers E-F) with NOTHING
recorded about why the cheaper rung was skipped -- and `browser_launched=False` is the
win condition for a structured-first agent, so this is the single most important decision
in the mount and it left no trace.

It cost real time this session. Chasing why C23 (LinkedIn) always launched a browser, the
mount log showed only:

    SDK: Skipping domain-root scout ...
    SDK: Exporting dynamic tools for <url>
    SDK: Navigating browser to <url>        <- no browserless rung mentioned at all

I first blamed the static rung's crawler User-Agent (measured false: all three UAs get
200 with ~60 job cards), then a stale tool menu (false: clicks already recompile). The
actual reason was `allow_tier_d_html=False` on the export path, discoverable only by
reading the docstring. One log line would have said it immediately.

This is the THIRD instance of the same defect class, after `_synthesize_answer_from_
evidence`'s unlogged exits and `derive_answer`'s swallowed reason -- both already fixed.
Behaviour is unchanged; the decline just becomes attributable.
"""
from __future__ import annotations

import importlib
import logging

import pytest
from unittest.mock import AsyncMock

from hydra_aci.sdk import HydraSDK


@pytest.mark.asyncio
async def test_a_declined_browserless_rung_logs_why(caplog):
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    # The rung declines: not browserlessly acquirable (SPA shell / bot-blocked / non-2xx).
    sdk._direct_structured_fetch = AsyncMock(return_value=None)

    caplog.set_level(logging.INFO, logger="hydra_aci.runtime.orchestrator")
    try:
        tools = await orch._a3_direct_fetch_tools(
            "https://www.linkedin.com/jobs/search?keywords=python",
            "name one company currently hiring",
            allow_tier_d_html=False,
        )
    finally:
        await sdk.stop()

    assert tools == [], "behaviour must be unchanged -- still declines"
    msgs = [r.getMessage() for r in caplog.records]
    decline = [m for m in msgs if "browserless" in m.lower()]
    assert decline, (
        "the browserless rung declined and escalated to a browser in silence; "
        f"logged instead: {msgs[:6]}"
    )
    line = decline[0]
    # The two facts that would have saved the C23 investigation.
    assert "linkedin.com" in line, line
    assert "tier_d" in line.lower() or "tier-d" in line.lower(), line


@pytest.mark.asyncio
async def test_a_successful_rung_does_not_log_a_decline(caplog):
    """Guard: no noise on the normal path."""
    om = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    sdk._direct_structured_fetch = AsyncMock(return_value={"content": "hello world"})

    caplog.set_level(logging.INFO, logger="hydra_aci.runtime.orchestrator")
    try:
        await orch._a3_direct_fetch_tools("https://example.com", "read it")
    finally:
        await sdk.stop()

    assert not [m for m in caplog.records if "declined" in m.getMessage().lower()]
