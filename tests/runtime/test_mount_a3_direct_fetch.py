"""§2A.1a tier A3: mount() must resolve an explicit, directly-fetchable
structured target (JSON / XML / RSS) with a single browserless GET instead of
conceding to a full browser session.

Regression for the plan.md §2A.1a line-364 divergence (invariant 13): the H1
scout only probes fixed well-known paths at the *domain root* and the H8 cache
is keyed by domain, so an explicit API/JSON/XML/RSS *path* that is itself a
directly-fetchable structured resource used to compile zero structured tools
and launch a browser. These tests model the LIVE failure hermetically (the
fetch ladder's single HTTP GET is stubbed; no network, no browser).
"""

import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime.fsm import LifecycleState
from hydra_aci.sdk import HydraSDK


class _FakeResponse:
    """The minimal duck-typed shape ``FetchLadder._from_api`` /
    ``_from_static`` read off a live httpx response."""

    def __init__(self, *, text: str, content_type: str, url: str, status: int = 200):
        self.text = text
        self.headers = {"content-type": content_type}
        self.url = url
        self.status_code = status


def _stub_ladder_get(sdk: HydraSDK, response: _FakeResponse | None) -> None:
    """Replace the single live GET the ladder's api/static rungs share so the
    real rungs run against *response* with no network."""
    ladder = sdk._get_fetch_ladder()

    async def _fake_get_raw(url, _sdk, shared):  # noqa: ANN001 - test stub
        return response

    ladder._get_raw = _fake_get_raw  # type: ignore[assignment]


@pytest.mark.asyncio
async def test_mount_json_target_stays_browserless_and_exposes_static_data_query():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)

    # Scout finds no domain-root spec and there is no warm cache: the only way
    # this can stay structured-first is the A3 direct-fetch of the literal
    # target. The browser fallback must never run.
    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    sdk._mount_legacy = AsyncMock(
        side_effect=AssertionError("A3-fetchable JSON target must not launch a browser")
    )
    _stub_ladder_get(
        sdk,
        _FakeResponse(
            text='{"products": [{"name": "Hydra Stand", "price": 42}]}',
            content_type="application/json",
            url="https://api.example.com/v1/products.json",
        ),
    )

    try:
        result = await orchestrator.mount(
            "https://api.example.com/v1/products.json",
            goal="list products",
            probe="off",
        )

        session_id = result["session_id"]
        assert result["status"] == "mounted"
        assert result["browser_launched"] is False
        sdk._mount_legacy.assert_not_awaited()

        # A working static_data_query capability was compiled from the fetched
        # JSON -- reachable through the normal call path, no browser.
        tools = result.get("tools") or []
        static_tools = [
            tool
            for tool in tools
            if str((tool.get("meta") or {}).get("action") or "") == "static_data_query"
        ]
        assert static_tools, f"expected a static_data_query tool, got {tools!r}"
        assert static_tools[0]["meta"]["app_data"] == {
            "products": [{"name": "Hydra Stand", "price": 42}]
        }

        runtime = sdk.kernel.sessions[session_id]["runtime"]
        assert runtime.snapshot().state is LifecycleState.READY
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_rss_target_stays_browserless_via_structured_text_rung():
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)

    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    sdk._mount_legacy = AsyncMock(
        side_effect=AssertionError("A3-fetchable RSS target must not launch a browser")
    )
    rss = "<rss><channel><item><title>Post One</title></item></channel></rss>"
    _stub_ladder_get(
        sdk,
        _FakeResponse(
            text=rss,
            content_type="application/rss+xml",
            url="https://feeds.example.com/latest.rss",
        ),
    )

    try:
        result = await orchestrator.mount(
            "https://feeds.example.com/latest.rss",
            goal="list latest posts",
            probe="off",
        )

        assert result["status"] == "mounted"
        assert result["browser_launched"] is False
        sdk._mount_legacy.assert_not_awaited()
        static_tools = [
            tool
            for tool in (result.get("tools") or [])
            if str((tool.get("meta") or {}).get("action") or "") == "static_data_query"
        ]
        assert static_tools, "expected a static_data_query tool for the RSS target"
        assert static_tools[0]["meta"]["app_data"] == rss
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_real_html_action_goal_falls_back_to_browser():
    """A real-HTML page under an *action* goal is tier D: the direct fetch
    must NOT synthesize a read-only tool from it, because the goal needs a
    browser to interact (fill/submit), so mount() concedes to the browser
    fallback. The discriminator is goal-sufficiency (read vs action), not
    HTML-ness -- see ``_goal_requires_browser_action`` and §2A.1a (a read goal
    on the same static content is served browserless, tier D)."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)

    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    sdk._mount_legacy = AsyncMock(
        return_value={
            "session_id": "browser-session",
            "target": "https://shop.example/contact",
            "status": "mounted",
            "browser_launched": True,
            "capabilities": [],
            "route_plan": {},
        }
    )
    _stub_ladder_get(
        sdk,
        _FakeResponse(
            text=(
                "<html><body><h1>Contact us</h1>"
                "<p>Use the form below to reach our support team. We usually "
                "reply within one business day. Please include your account "
                "email and a short description of the problem so we can help "
                "you as quickly as possible.</p>"
                "<form><input name='email'><textarea name='message'></textarea>"
                "<button type='submit'>Send</button></form></body></html>"
            ),
            content_type="text/html; charset=utf-8",
            url="https://shop.example/contact",
        ),
    )

    try:
        result = await orchestrator.mount(
            "https://shop.example/contact",
            goal="submit the contact form",
            probe="off",
        )

        assert result["session_id"] == "browser-session"
        assert result["browser_launched"] is True
        sdk._mount_legacy.assert_awaited_once()
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_read_goal_enriches_thin_jsonld_with_full_page_markdown():
    """§2A.1a read-goal enrichment (the C4 fabrication root cause). When the
    domain-root scout compiles ONLY thin embedded app-data (JSON-LD -- a
    schema.org subset that omits the page's own prose answer), mount() must
    ALSO surface the literal target's full browserless page content (tier-D
    markdown) so the planner can ground the answer in the prose instead of an
    app-data payload that lacks it.

    Models python.org: the JSON-LD is WebSite metadata with no version, but the
    page prose says the latest release is 3.14.6. Before this fix the JSON-LD
    mount succeeded first and the full-page markdown (with the version) was
    never fetched, so the answer had to be fabricated. The mount must stay
    browserless and expose BOTH the JSON-LD tool and a ``direct_fetch`` tool
    whose content contains the answer."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)

    jsonld_tool = {
        "name": "app_data_json_ld",
        "description": "Query embedded JSON-LD",
        "parameters": {"type": "object", "properties": {}},
        "meta": {
            "action": "static_data_query",
            "app_data_type": "json_ld",
            "app_data_name": "ld+json",
            "app_data_url": "https://www.python.org/",
            # schema.org WebSite metadata -- deliberately has NO version.
            "app_data": {
                "@type": "WebSite",
                "name": "Python.org",
                "url": "https://www.python.org/",
            },
        },
    }
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [jsonld_tool]}, None)
    )
    sdk._mount_legacy = AsyncMock(
        side_effect=AssertionError("a read goal with a fetchable target must stay browserless")
    )
    page = (
        "<html><head><title>Welcome to Python.org</title></head><body>"
        "<h1>Python</h1>"
        "<p>Python is a programming language that lets you work quickly and "
        "integrate systems more effectively.</p>"
        "<div class='download-widget'><p>Download the latest version for "
        "Windows. The latest stable release is Python 3.14.6, published for "
        "download today.</p></div>"
        "<p>Python source code and installers are available for download for "
        "all versions across many operating systems and platforms.</p>"
        "</body></html>"
    )
    _stub_ladder_get(
        sdk,
        _FakeResponse(
            text=page,
            content_type="text/html; charset=utf-8",
            url="https://www.python.org/",
        ),
    )

    try:
        result = await orchestrator.mount(
            "https://www.python.org/",
            goal="what is the latest version of Python",
            probe="off",
        )

        assert result["status"] == "mounted"
        assert result["browser_launched"] is False
        sdk._mount_legacy.assert_not_awaited()

        tools = result.get("tools") or []
        # The thin JSON-LD tool is preserved (additive, not replaced)...
        assert any(
            (t.get("meta") or {}).get("app_data_type") == "json_ld" for t in tools
        ), f"expected the JSON-LD tool to be preserved, got {tools!r}"
        # ...and the full-page markdown (with the version prose) is surfaced too.
        direct = [
            t
            for t in tools
            if (t.get("meta") or {}).get("app_data_type") == "direct_fetch"
        ]
        assert direct, f"expected a direct_fetch full-page tool, got {tools!r}"
        app_data = direct[0]["meta"]["app_data"]
        assert isinstance(app_data, str)
        assert "3.14.6" in app_data
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_read_goal_does_not_enrich_when_real_api_resolved():
    """The read-goal enrichment is gated to the embedded-ONLY case: when the
    scout resolved a real API/spec route (``api_call``), that is authoritative
    and the extra tier-D page fetch must NOT run (no redundant fetch, no
    second tool). Guards the C1/C2/C3 API-read path against the enrichment."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)

    api_tool = {
        "name": "get_repo",
        "description": "Fetch a repository via the REST API",
        "parameters": {"type": "object", "properties": {}},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://api.example.com/repos/x",
        },
    }
    sdk._scout = AsyncMock(
        return_value=({"api_found": True, "fallback_tools": [api_tool]}, None)
    )
    # If the enrichment fired it would call the ladder GET; make that an error
    # so the test fails loudly if the api_call route is wrongly enriched.
    _stub_ladder_get(sdk, None)
    fetch_calls = {"n": 0}
    original = sdk._direct_structured_fetch

    async def _counting_fetch(*a, **k):  # noqa: ANN002, ANN003 - test stub
        fetch_calls["n"] += 1
        return await original(*a, **k)

    sdk._direct_structured_fetch = _counting_fetch  # type: ignore[assignment]

    try:
        result = await orchestrator.mount(
            "https://api.example.com/repos/x",
            goal="get the star count",
            probe="off",
        )
        assert result["status"] == "mounted"
        assert result["browser_launched"] is False
        assert fetch_calls["n"] == 0, "api_call route must not trigger tier-D enrichment"
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()


@pytest.mark.asyncio
async def test_mount_real_html_read_goal_stays_browserless_tier_d():
    """§2A.1a tier D: a real, server-rendered HTML page (Wikipedia/MDN/docs)
    under a *read* goal is served browserless as markdown -- the browser
    (tier E/F) is the last resort, so reading static content that the fetch
    ladder already returned cleanly must NOT launch one. ``_from_static`` has
    already rejected JS/SPA shells (``_looks_like_spa``), so the content here
    is genuine; the read goal makes it goal-sufficient without a browser.

    This is the C7 (MDN) / C8 (Wikipedia) canonical path: reconciles the
    plan.md line-373 'A3 = structured only' wording with §2A.1a's tier-D
    static-HTML rung by discriminating on goal-sufficiency (read vs action),
    not on whether the body is HTML."""
    orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")
    sdk = HydraSDK()
    orchestrator = orchestrator_module.RuntimeOrchestrator(sdk)

    sdk._scout = AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))
    sdk._mount_legacy = AsyncMock(
        side_effect=AssertionError(
            "a read goal on real static HTML must be served browserless (tier D)"
        )
    )
    article = (
        "<html><head><title>Soviet Union</title></head><body>"
        "<h1>Dissolution of the Soviet Union</h1>"
        "<p>The dissolution of the Soviet Union was the process of internal "
        "disintegration that occurred in the country. It formally ceased to "
        "exist on 26 December 1991, when a declaration acknowledged the "
        "independence of the former Soviet republics.</p>"
        "<p>The process began in 1985 and accelerated through a series of "
        "reforms. By late 1991, several republics had already declared their "
        "sovereignty, and the central government was no longer able to hold "
        "the union together.</p>"
        "</body></html>"
    )
    _stub_ladder_get(
        sdk,
        _FakeResponse(
            text=article,
            content_type="text/html; charset=utf-8",
            url="https://en.wikipedia.org/wiki/Soviet_Union",
        ),
    )

    try:
        result = await orchestrator.mount(
            "https://en.wikipedia.org/wiki/Soviet_Union",
            goal="what year did the Soviet Union formally cease to exist",
            probe="off",
        )

        session_id = result["session_id"]
        assert result["status"] == "mounted"
        assert result["browser_launched"] is False
        sdk._mount_legacy.assert_not_awaited()

        tools = result.get("tools") or []
        static_tools = [
            tool
            for tool in tools
            if str((tool.get("meta") or {}).get("action") or "") == "static_data_query"
        ]
        assert static_tools, f"expected a tier-D static_data_query tool, got {tools!r}"
        app_data = static_tools[0]["meta"]["app_data"]
        assert isinstance(app_data, str)
        assert "1991" in app_data

        runtime = sdk.kernel.sessions[session_id]["runtime"]
        assert runtime.snapshot().state is LifecycleState.READY
    finally:
        for session_id in tuple(sdk.kernel.sessions):
            await sdk.kernel.delete_session(session_id)
        await sdk.stop()
