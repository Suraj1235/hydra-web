"""A WARM structured mount duplicated the direct-fetch tool (live-reproduced).

`_mount_impl`'s read-goal enrichment fires when EVERY structured tool the scout
compiled is `static_data_query`, on the reasoning that those are thin embedded
app-data (JSON-LD / inline app state) which routinely omits the page's own prose
answer -- so it also fetches the literal target's full page content (the C4 gap).

But the full-page direct-fetch tool it ADDS is itself `static_data_query`. So once
that tool is in the warm cache, a second mount of the same target sees "all
static_data_query", fires the gate again, re-fetches the SAME url, and appends a
byte-identical second copy of a tool it already had.

LIVE REPRODUCTION on a cold url (rfc-editor.org/rfc/rfc9110.html, browser=False
both times):
    1st mount: tools=2  direct_fetch_data=1
    2nd mount: tools=3  direct_fetch_data=2
It is warm-cache-dependent, which is why a cold single mount never showed it --
and why it hits repeat visits and back-to-back board runs, the common case.

Three real consequences, not cosmetic:
  1. Duplicate function names are rejected outright by native tool-calling APIs
     (the Kimi API route), while the keyless route merely wastes the slot.
  2. `meta.app_data` embeds the WHOLE page payload, so this duplicates the single
     largest tool in the menu and eats the H4 token budget twice.
  3. It re-issues a network fetch for a url whose content is already in hand.

Root cause is the gate, not the list: it cannot distinguish "thin embedded
app-data" from "the full-page fetch I already did", because both carry the same
action. The distinguishing marker is `meta.app_data_type == "direct_fetch"` plus
`meta.app_data_url`, which the producer already stamps. Fixed by not re-fetching a
target already represented by a direct-fetch tool -- so the enrichment keeps
firing for genuinely-thin embedded app-data, which is the case it exists for.
"""
from __future__ import annotations

import importlib
from collections import Counter
from unittest.mock import AsyncMock

import pytest

from hydra_aci.sdk import HydraSDK

TARGET = "https://warm.example/doc"


def _direct_fetch_tool(url: str = TARGET) -> dict:
    """The shape `_a3_direct_fetch_tools` produces (and therefore the shape the
    warm cache hands back on the NEXT mount)."""
    return {
        "name": "direct_fetch_data",
        "description": f"Read the full browserless content of {url} to help accomplish this goal: explore.",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "static_data_query",
            "app_data_type": "direct_fetch",
            "app_data_name": url,
            "app_data_url": url,
            "app_data": "PAYLOAD",
        },
    }


def _thin_embedded_tool() -> dict:
    """Genuinely-thin embedded app data (JSON-LD / inline state) -- NOT a direct
    fetch. This is the case the enrichment exists to rescue, so it must keep
    firing here."""
    return {
        "name": "app_data_json_ld",
        "description": "Query the page's embedded JSON-LD product data",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "static_data_query",
            "app_data_type": "json_ld",
            "app_data_name": "json_ld",
            "app_data": '{"@type":"Product"}',
        },
    }


async def _mount_with_cached(cached: list[dict]):
    """Drive a STRUCTURED mount whose warm cache returns *cached*."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)
    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    sdk._check_cache = AsyncMock(return_value=cached)
    # The enrichment re-fetch: returns a tool identical to the warm-cache one,
    # exactly as the live re-fetch of an unchanged url does.
    orchestrator._a3_direct_fetch_tools = AsyncMock(return_value=[_direct_fetch_tool()])
    try:
        result = await orchestrator.mount(TARGET, goal="what does this say", probe="off")
        return result, orchestrator
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_warm_direct_fetch_is_not_duplicated():
    result, orchestrator = await _mount_with_cached([_direct_fetch_tool()])

    names = Counter(t.get("name") for t in (result.get("tools") or []))
    assert names["direct_fetch_data"] == 1, (
        f"the warm direct-fetch tool was duplicated: {dict(names)} -- a duplicate "
        "function name is rejected by native tool-calling APIs and embeds the "
        "whole page payload twice"
    )


@pytest.mark.asyncio
async def test_warm_direct_fetch_is_re_acquired_exactly_once():
    """CONTRACT CHANGED (deliberately): the cached content is NOT "in hand".

    A direct-fetch tool embeds one page's entire text in meta.app_data -- it is a
    SNAPSHOT, not a capability -- so reusing it replays whatever that page looked
    like when cached and bypasses every freshness/quality check a live fetch runs.
    Live: kayak.co.in cached an un-rendered React shell; after _looks_like_spa was
    fixed to reject that shell, mounts STILL returned 1 tool and no browser because
    the snapshot satisfied the structured rung first. A fresh archive gave 71 tools.

    This test previously asserted the fetch must NOT be re-issued, which is the
    latency win that caused the staleness. What still holds, and is asserted here:
    it is re-acquired EXACTLY once (no duplicate fetch), and the sibling tests keep
    guarding no-duplicate-tool and no-browser-escalation."""
    result, orchestrator = await _mount_with_cached([_direct_fetch_tool()])

    assert orchestrator._a3_direct_fetch_tools.await_count == 1, (
        "the stale snapshot must be replaced by exactly one live fetch"
    )
    assert result.get("browser_launched") is False, (
        "re-acquiring a static page must not escalate to a browser"
    )


@pytest.mark.asyncio
async def test_enrichment_still_fires_for_thin_embedded_app_data():
    """Guard the narrowing from over-firing. This is the C4 case the block was
    written for -- embedded JSON-LD that omits the page's prose answer -- and it
    must still gain the full-page content."""
    result, orchestrator = await _mount_with_cached([_thin_embedded_tool()])

    orchestrator._a3_direct_fetch_tools.assert_awaited()
    names = {t.get("name") for t in (result.get("tools") or [])}
    assert "direct_fetch_data" in names, "thin embedded app-data lost its full-page enrichment"
    assert "app_data_json_ld" in names, "the embedded tool must REMAIN (purely additive)"


@pytest.mark.asyncio
async def test_enrichment_fires_for_a_direct_fetch_of_a_DIFFERENT_url():
    """The skip is scoped to THIS target: a cached direct-fetch of some other url
    says nothing about whether this one has been fetched. (Post-fix the stale
    entry is dropped first, so the fetch now comes from the `mounted is None`
    direct-fetch rung rather than the enrichment block -- either way the target's
    own content must be acquired.)"""
    other = _direct_fetch_tool("https://warm.example/OTHER-PAGE")
    _result, orchestrator = await _mount_with_cached([other])

    orchestrator._a3_direct_fetch_tools.assert_awaited()


# ---------------------------------------------------------------------------
# A DIFFERENT page's direct-fetch tool served under the same name (correctness)
# ---------------------------------------------------------------------------


def _direct_fetch_urls(result) -> list:
    return [
        (t.get("meta") or {}).get("app_data_url")
        for t in (result.get("tools") or [])
        if t.get("name") == "direct_fetch_data"
    ]


@pytest.mark.asyncio
async def test_a_cached_direct_fetch_of_another_page_is_not_served_for_this_target():
    """The structured cache is keyed by DOMAIN, but a direct-fetch tool is
    URL-specific: it embeds ONE page's full text in `meta.app_data`. So mounting
    /b inherits /a's cached full-page tool -- under the SAME tool name.

    LIVE: a cold mount of rfc-editor.org/rfc/rfc9112.html came back carrying
        direct_fetch_data | url .../rfc9110.html | app_data 808,003 chars
        direct_fetch_data | url .../rfc9112.html | app_data 175,810 chars
    That is a correctness hazard, not a cost one: 808KB of the WRONG document is
    presented as this page's content, so the driver can answer about 9112 out of
    9110's text. The duplicate name also makes the second unaddressable and is
    rejected outright by native tool-calling APIs.

    `_structured_tools` already documents this netloc-keying hazard for browser
    mounts ("a browser mount of one path can overwrite the domain's cached
    tools"); it applies to direct-fetch tools too, and there it was silent.
    """
    stale = _direct_fetch_tool("https://warm.example/SOME-OTHER-PAGE")
    result, _orchestrator = await _mount_with_cached([stale])

    urls = _direct_fetch_urls(result)
    assert "https://warm.example/SOME-OTHER-PAGE" not in urls, (
        f"another page's full-page tool was served for {TARGET}: {urls}"
    )
    assert urls == [TARGET], f"expected exactly this target's direct fetch, got {urls}"


@pytest.mark.asyncio
async def test_dropping_the_stale_tool_still_mounts_structurally():
    """Dropping the only cached tool empties `structured_tools`, which must NOT
    fall through to a browser: the `mounted is None` direct-fetch rung still
    acquires the target browserlessly. Guards the fix against trading a
    correctness bug for a browser-escalation regression."""
    stale = _direct_fetch_tool("https://warm.example/SOME-OTHER-PAGE")
    result, _orchestrator = await _mount_with_cached([stale])

    assert result.get("browser_launched") is False, "escalated to a browser"
    assert "direct_fetch_data" in {t.get("name") for t in (result.get("tools") or [])}


@pytest.mark.asyncio
async def test_domain_level_structured_tools_are_kept():
    """Only direct-fetch tools are url-specific. A cached API/embedded tool is
    legitimately domain-level and must survive -- the narrowing must not evict
    the warm cache wholesale."""
    result, _orchestrator = await _mount_with_cached([_thin_embedded_tool()])

    assert "app_data_json_ld" in {t.get("name") for t in (result.get("tools") or [])}
