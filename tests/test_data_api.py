"""
tests/test_data_api.py

Tests for the canonical unified data API added to HydraSDK:
    - scrape()   returns markdown + links  (Head 2 + JS link harvesting)
    - crawl()    respects limit and same_domain constraint
    - extract()  with a Pydantic model delegates to export_to_pydantic
    - run()      loops up to max_steps and stops when policy signals done

All tests mock the kernel / enclave / page objects using the same patterns
established in tests/test_sdk.py and tests/test_sdk_hardening.py.
"""

import asyncio
import sys
import types
import unittest.mock as mock

import pytest

from hydra_aci.sdk import HydraSDK
from hydra_aci.runtime.route import FallbackReason


@pytest.fixture(autouse=True)
def _isolate_replay(monkeypatch):
    """Disable Head 8 trace replay for these unit tests.

    sdk.run() reads/writes the persistent Knowledge Archive when replay is
    enabled (the default). These tests exercise the LIVE planning loop on a
    fixed domain (example.com), so without isolation a prior run's logged trace
    would make a later run take the replay fast-path — making the suite
    order-dependent. HYDRA_ENABLE_REPLAY=0 makes run() deterministic and
    prevents any writes to the shared db.
    """
    monkeypatch.setenv("HYDRA_ENABLE_REPLAY", "0")

    async def governed_navigation_stub(_sdk, _page, _session_id, full_url, load_state="networkidle"):
        session = _sdk.kernel.sessions.get(_session_id, {})
        context = session.get("execution_context") if isinstance(session, dict) else None
        if context is not None:
            context.mark_head("H5", "enforced", detail="navigate")
        return {"success": True, "url": full_url, "load_state": load_state}

    # These data-plane unit tests exercise extraction/planning behavior. H5's
    # navigation and peer-verification contract has dedicated adversarial tests.
    monkeypatch.setattr(HydraSDK, "_execute_browser_navigation", governed_navigation_stub)


@pytest.fixture(autouse=True)
def _disable_fetch_ladder_network(monkeypatch):
    """Task 13: this file's scrape()/extract() tests were written (and mock
    the kernel/enclave/page) entirely around the *browser* path, using
    "https://example.com" purely as a stand-in domain -- they never expected
    a live network call. HydraSDK.scrape()/extract() now try a
    structured-first fetch-ladder fast path before the browser, which issues
    a real (SSRF-safe) HTTP GET. Since example.com is a real, publicly
    reachable host, that fast path would actually run against the live
    internet here, silently bypassing every mocked assertion below (and,
    empirically, costing 10-20s per call on this network when the fetch
    ultimately fails open). Force every ladder rung that would issue a live
    request to report "no network" so these tests stay exactly on the
    browser path they were written for -- real fetch-ladder rung behavior is
    covered end-to-end against a local ReferenceApp server in
    tests/test_data_fetch_ladder.py and tests/test_data_plane_silver.py.
    """
    from hydra_aci.data.fetch_ladder import FetchLadder

    async def _no_network(self, url, sdk):
        return None

    monkeypatch.setattr(FetchLadder, "_fetch_raw_uncached", _no_network)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_page_mock(
    content: str = "<html><body>hello</body></html>",
    title: str = "Test Page",
    links: list = None,
    axtree_snapshot: dict = None,
):
    """Return a fully-wired AsyncMock that stands in for a Playwright Page."""
    page = mock.AsyncMock()
    page.url = "https://example.com"
    page.content.return_value = content
    page.title.return_value = title

    # accessibility.snapshot used by AXTreeCompiler.compile_tree
    page.accessibility = mock.AsyncMock()
    page.accessibility.snapshot.return_value = axtree_snapshot or {
        "role": "RootWebArea",
        "name": title,
        "children": [{"role": "heading", "name": "Hello"}],
    }

    # evaluate() is called by:
    #   - link harvesting  (returns list of hrefs)
    #   - metadata JS      (returns dict)
    #   - JS_EXTRACT_CONTENT (returns string)
    #   - JS_SEMANTIC_EXTRACT (returns dict)
    default_links = links if links is not None else ["https://example.com/page1"]

    async def _evaluate(expr, *args):
        # Link-harvesting expression contains 'a[href]'
        if isinstance(expr, str) and "a[href]" in expr:
            return default_links
        # Metadata JS contains 'og:title'
        if isinstance(expr, str) and "og:title" in expr:
            return {
                "description": "Test description",
                "og_title": "",
                "og_description": "",
                "canonical": "",
                "language": "en",
            }
        # JS_EXTRACT_CONTENT / JS_SEMANTIC_EXTRACT
        if args:
            # JS_SEMANTIC_EXTRACT receives a list of queries
            queries = args[0] if args else []
            return {q: f"value_for_{q}" for q in queries}
        return content

    page.evaluate = _evaluate
    return page


def _make_session(page):
    """Return a minimal session dict with a mock enclave."""
    enclave = mock.AsyncMock()
    enclave.start.return_value = page
    return {"enclave": enclave}


# ---------------------------------------------------------------------------
# 1.  scrape() — returns markdown and links
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_scrape_returns_markdown_and_links():
    """scrape() must include 'markdown' and 'links' keys in the result."""
    sdk = HydraSDK()

    mock_page = _make_page_mock(links=["https://example.com/about", "https://example.com/contact"])
    session_mock = _make_session(mock_page)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        result = await sdk.scrape("https://example.com", formats=("markdown", "links"))

    assert "markdown" in result, "scrape result must contain 'markdown'"
    assert "links" in result, "scrape result must contain 'links'"
    assert isinstance(result["markdown"], str)
    assert isinstance(result["links"], list)
    assert len(result["links"]) == 2
    assert result["cache_hit"] is False
    assert result["url"] == "https://example.com"


@pytest.mark.asyncio
async def test_scrape_returns_metadata():
    """scrape() with formats=('metadata',) must return a metadata dict with title."""
    sdk = HydraSDK()

    mock_page = _make_page_mock(title="My Title")
    session_mock = _make_session(mock_page)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        result = await sdk.scrape("https://example.com", formats=("metadata",))

    assert "metadata" in result
    assert result["metadata"]["title"] == "My Title"


@pytest.mark.asyncio
async def test_scrape_returns_html_when_requested():
    """scrape() with formats=('html',) must return the raw HTML string."""
    sdk = HydraSDK()

    raw_html = "<html><body><p>Hello</p></body></html>"
    mock_page = _make_page_mock(content=raw_html)
    session_mock = _make_session(mock_page)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        result = await sdk.scrape("https://example.com", formats=("html",))

    assert "html" in result
    assert result["html"] == raw_html


@pytest.mark.asyncio
async def test_scrape_omits_unrequested_formats():
    """Keys not listed in formats must be absent from the result."""
    sdk = HydraSDK()

    mock_page = _make_page_mock()
    session_mock = _make_session(mock_page)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        result = await sdk.scrape("https://example.com", formats=("markdown",))

    assert "markdown" in result
    assert "links" not in result
    assert "metadata" not in result
    assert "html" not in result


# ---------------------------------------------------------------------------
# 2.  crawl() — respects limit and same_domain
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_authenticated_scrape_uses_h6_cookies():
    """scrape(authenticated=True) must enter the H6 credential-signer path."""
    sdk = HydraSDK()

    mock_page = _make_page_mock(content="<html><body>private</body></html>")
    session_mock = _make_session(mock_page)
    calls = []

    class FakeSigner:
        def sign_headers(self, url):
            calls.append(("sign_headers", url))
            return {"Cookie": "sid=canary-session-secret"}

        def redacted_metadata(self):
            return {"credential_count": 1, "header_names": ["Cookie"]}

        def redact(self, value):
            return value

    def fake_use_credentials(scope, callback):
        calls.append(("use_credentials", scope))
        return callback(FakeSigner())

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True), \
         mock.patch.object(sdk.vault, "use_credentials", side_effect=fake_use_credentials):

        result = await sdk.scrape(
            "https://example.com/private",
            formats=("html",),
            authenticated=True,
        )

    assert ("sign_headers", "https://example.com/private") in calls
    assert calls[0][0] == "use_credentials"
    assert result["auth"] == {
        "authenticated": True,
        "source": "H6",
        "credential_count": 1,
        "header_names": ["Cookie"],
    }


@pytest.mark.asyncio
async def test_authenticated_scrape_never_exposes_cookie_to_caller():
    """Raw credential values must not appear in authenticated scrape output."""
    sdk = HydraSDK()

    raw_html = "<html><body>token=canary-session-secret</body></html>"
    mock_page = _make_page_mock(content=raw_html)
    session_mock = _make_session(mock_page)

    class FakeSigner:
        def sign_headers(self, url):
            return {"Cookie": "sid=canary-session-secret"}

        def redacted_metadata(self):
            return {"credential_count": 1, "header_names": ["Cookie"]}

        def redact(self, value):
            if isinstance(value, dict):
                return {k: self.redact(v) for k, v in value.items()}
            if isinstance(value, list):
                return [self.redact(v) for v in value]
            if isinstance(value, str):
                return value.replace("canary-session-secret", "[REDACTED]")
            return value

    def fake_use_credentials(scope, callback):
        return callback(FakeSigner())

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True), \
         mock.patch.object(sdk.vault, "use_credentials", side_effect=fake_use_credentials):

        result = await sdk.scrape(
            "https://example.com/private",
            formats=("html",),
            authenticated=True,
        )

    assert "canary-session-secret" not in repr(result)
    assert result["html"] == "<html><body>token=[REDACTED]</body></html>"


@pytest.mark.asyncio
async def test_crawl_respects_limit():
    """crawl() must not return more pages than *limit* even if more links exist."""
    sdk = HydraSDK()

    # Each scraped page will discover 5 child links, all on the same domain.
    child_links = [f"https://example.com/page{i}" for i in range(5)]

    # scrape() calls _with_page internally; patch at the sdk level so every
    # call to scrape() returns a controlled dict.
    call_count = [0]

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        call_count[0] += 1
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": child_links,
        }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value={"sitemaps": []}):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            results = await sdk.crawl(
                "https://example.com",
                limit=3,
                max_depth=2,
                same_domain=True,
                formats=("markdown", "links"),
            )

    assert len(results) <= 3, f"Expected at most 3 results, got {len(results)}"


@pytest.mark.asyncio
async def test_authenticated_crawl_respects_compliance_gates():
    """crawl(authenticated=True) must keep robots/rate gates before scraping."""
    sdk = HydraSDK()
    scraped = []

    async def fake_scrape(target, formats=("markdown",), cdp_url=None, authenticated=False):
        scraped.append((target, authenticated))
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": [],
        }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value={"sitemap_urls": []}):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=False) as allowed, \
             mock.patch.object(RateLimiter, "acquire", return_value=None) as acquire:

            results = await sdk.crawl(
                "https://example.com",
                limit=1,
                max_depth=0,
                authenticated=True,
            )

    assert results == []
    allowed.assert_called_once()
    acquire.assert_not_called()
    assert scraped == []


@pytest.mark.asyncio
async def test_crawl_same_domain_filters_external_links():
    """crawl() with same_domain=True must not follow links to other domains."""
    sdk = HydraSDK()

    seed_links = [
        "https://example.com/internal",
        "https://other.com/external",   # must be excluded
    ]

    scraped_urls = []

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        scraped_urls.append(target)
        # Seed page returns both links; child pages return none
        returned_links = seed_links if target == "https://example.com" else []
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": returned_links,
        }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value={"sitemaps": []}):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            await sdk.crawl(
                "https://example.com",
                limit=10,
                max_depth=1,
                same_domain=True,
                formats=("markdown", "links"),
            )

    # The external URL must not appear in scraped_urls
    for url in scraped_urls:
        assert "other.com" not in url, f"External domain was visited: {url}"

    # The internal URL must have been visited
    assert any("example.com/internal" in u for u in scraped_urls)


@pytest.mark.asyncio
async def test_crawl_seeds_parsed_sitemap_urls_not_sitemap_xml():
    """crawl() should enqueue parsed sitemap page URLs, not the XML manifest."""
    sdk = HydraSDK()
    scraped_urls = []

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        scraped_urls.append(target)
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": [],
        }

    scout_result = {
        "sitemaps": ["https://example.com/sitemap.xml"],
        "sitemap_urls": [
            "https://example.com/products",
            "https://example.com/docs",
        ],
    }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value=scout_result):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            await sdk.crawl(
                "https://example.com",
                limit=3,
                max_depth=0,
                same_domain=True,
                formats=("markdown",),
            )

    assert "https://example.com/sitemap.xml" not in scraped_urls
    assert "https://example.com/products" in scraped_urls
    assert "https://example.com/docs" in scraped_urls


@pytest.mark.asyncio
async def test_crawl_bare_domain_uses_normalized_seed_domain():
    """crawl("example.com") should treat example.com as the same-domain seed."""
    sdk = HydraSDK()

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        links = ["https://example.com/internal"] if target == "https://example.com" else []
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": links,
        }

    scout_result = {
        "sitemaps": [],
        "sitemap_urls": ["https://example.com/from-sitemap"],
    }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value=scout_result):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            results = await sdk.crawl(
                "example.com",
                limit=3,
                max_depth=1,
                same_domain=True,
                formats=("markdown", "links"),
            )

    urls = [result["url"] for result in results]
    assert "https://example.com" in urls
    assert "https://example.com/from-sitemap" in urls


@pytest.mark.asyncio
async def test_crawl_depth_zero_scrapes_only_seed():
    """crawl() with max_depth=0 must only scrape the seed URL."""
    sdk = HydraSDK()

    scraped_urls = []

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        scraped_urls.append(target)
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": ["https://example.com/child"],
        }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value={"sitemaps": []}):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            results = await sdk.crawl(
                "https://example.com",
                limit=10,
                max_depth=0,
                same_domain=True,
                formats=("markdown", "links"),
            )

    # Only the seed should be scraped; no children since depth cap is 0
    assert len(results) == 1
    assert results[0]["url"] == "https://example.com"


# ---------------------------------------------------------------------------
# 3.  extract() with a Pydantic model delegates to export_to_pydantic
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_pydantic_delegates_to_export_to_pydantic():
    """extract(target, PydanticModel) must call export_to_pydantic."""
    sdk = HydraSDK()

    # Inject a minimal pydantic mock into sys.modules so the isinstance check
    # in extract() finds the right BaseModel.
    mock_pydantic_mod = types.ModuleType("pydantic")

    class FakeBaseModel:
        model_fields = {"name": None, "price": None}

        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)

    mock_pydantic_mod.BaseModel = FakeBaseModel
    sys.modules["pydantic"] = mock_pydantic_mod

    try:
        class Product(FakeBaseModel):
            pass

        expected_instance = Product(name="Widget", price="$10")

        with mock.patch.object(
            sdk, "export_to_pydantic", return_value=expected_instance
        ) as mock_export:
            result = await sdk.extract("https://example.com", Product)

        mock_export.assert_called_once_with("https://example.com", Product)
        assert result is expected_instance
    finally:
        del sys.modules["pydantic"]


@pytest.mark.asyncio
async def test_extract_dict_schema_uses_agentql_when_prompt_given():
    """extract(target, dict_schema, prompt=...) must call agentql_query."""
    sdk = HydraSDK()

    # Ensure pydantic is not importable for this test
    pydantic_backup = sys.modules.pop("pydantic", None)
    try:
        schema = {
            "type": "object",
            "properties": {"title": {}, "price": {}},
        }
        expected = {"title": "value_for_title", "price": "value_for_price"}

        with mock.patch.object(sdk, "agentql_query", return_value=expected) as mock_aq:
            result = await sdk.extract(
                "https://example.com", schema, prompt="find product info"
            )

        mock_aq.assert_called_once()
        assert result == expected
    finally:
        if pydantic_backup is not None:
            sys.modules["pydantic"] = pydantic_backup


@pytest.mark.asyncio
async def test_extract_invalid_schema_raises_type_error():
    """extract() with an unsupported schema type must raise TypeError."""
    sdk = HydraSDK()

    pydantic_backup = sys.modules.pop("pydantic", None)
    try:
        with pytest.raises(TypeError, match="pydantic BaseModel subclass or a dict"):
            await sdk.extract("https://example.com", "not_a_schema")
    finally:
        if pydantic_backup is not None:
            sys.modules["pydantic"] = pydantic_backup


# ---------------------------------------------------------------------------
# 4.  run() — loops up to max_steps; stops when policy signals done
# ---------------------------------------------------------------------------

def _make_run_session(page):
    """Session dict with an enclave whose page attribute equals *page*."""
    enclave = mock.AsyncMock()
    enclave.start.return_value = page
    enclave.page = page
    return {"enclave": enclave}


def _configure_orchestrated_run(sdk, tool_name="dummy_tool", *, browser=False):
    capability_id = f"cap_{tool_name}"
    sdk.orchestrator.mount = mock.AsyncMock(
        return_value={
            "session_id": "run-session",
            "status": "mounted",
            "tools": [{"name": tool_name}],
            "capabilities": [
                {
                    "capability_id": capability_id,
                    "name": tool_name,
                    "input_schema": {"type": "object", "properties": {}, "required": []},
                    "side_effect": "read_only",
                }
            ],
            "route_plan": {
                "primary": {
                    "capability_id": capability_id,
                    "capability_name": tool_name,
                },
                "fallbacks": [],
            },
            "browser_launched": browser,
        }
    )
    sdk.orchestrator.call_tool = mock.AsyncMock(
        return_value={
            "status": "completed",
            "verification": {"status": "passed", "passed": True},
            "trace": [{"tool": tool_name, "status": "success"}],
        }
    )
    sdk.orchestrator.close = mock.AsyncMock(
        return_value={
            "status": "closed",
            "execution_context": {
                "terminal": True,
                "kernel_state": "teardown",
                "session_open": False,
                "browser_launched": browser,
            },
        }
    )


@pytest.mark.asyncio
async def test_run_stops_when_policy_signals_done():
    """run() must stop immediately when policy returns ('done', {})."""
    sdk = HydraSDK()

    mock_page = _make_page_mock()
    session_mock = _make_run_session(mock_page)

    # Policy that always signals done on first call
    call_log = []

    def done_policy(goal, tools, history):
        call_log.append(len(history))
        return ("done", {})

    mock_tree = {
        "simplified": {"role": "RootWebArea", "children": []},
        "fingerprint": "fp_run",
    }

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True), \
         mock.patch.object(sdk.kernel, "transition_state", return_value=None), \
         mock.patch.object(sdk.scout, "scout", return_value={"api_found": False, "fallback_tools": []}), \
         mock.patch.object(sdk.compiler, "compile_tree", return_value=mock_tree), \
         mock.patch.object(sdk.compiler, "to_markdown", return_value=""), \
         mock.patch.object(sdk.schema_engine, "compile_schema", return_value=[]):

        session_mock["jit_tools"] = []
        sdk.kernel.sessions[list(sdk.kernel.sessions.keys())[0] if sdk.kernel.sessions else "run-test"] = session_mock

        with mock.patch("uuid.uuid4", return_value="run-test-done"):
            sdk.kernel.sessions["run-test-done"] = session_mock
            result = await sdk.run(
                goal="do something",
                target="https://example.com",
                max_steps=10,
                policy=done_policy,
            )

    assert result["steps"] == 0
    assert result["status"] in ("no_tools_executed", "completed")
    assert result["trace"] == []
    assert len(call_log) == 1  # policy was called exactly once


@pytest.mark.asyncio
async def test_run_respects_max_steps():
    """run() must not execute more than max_steps tool calls."""
    sdk = HydraSDK()
    _configure_orchestrated_run(sdk)

    step_counter = [0]

    def counting_policy(goal, tools, history):
        step_counter[0] += 1
        # Never signals done — will run until max_steps. dummy_tool is an
        # unclassified tool (no read/query meta.action), so the repeated-read
        # guard (scoped to _REPEATED_READ_GUARD_ACTIONS) does NOT intercept this
        # identical-args loop -- every turn reaches call_tool, so steps ==
        # len(trace) == await_count == max_steps holds. (A real read tool
        # re-issued identically IS still collapsed; that is covered by
        # test_repeated_identical_read_is_guarded_not_looped_forever.)
        return ("dummy_tool", {})

    result = await sdk.run(
        goal="keep going",
        target="https://example.com",
        max_steps=3,
        policy=counting_policy,
    )

    assert result["steps"] == 3
    assert result["status"] == "max_steps_reached"
    assert len(result["trace"]) == 3
    assert sdk.orchestrator.call_tool.await_count == 3


@pytest.mark.asyncio
async def test_agent_loop_bounds_a_hung_step_and_returns_partial_progress():
    """A single tool call that never returns must not consume the whole run.

    Heavy-SPA browser stability: one browser action (a navigation that never
    settles, an actionability wait behind an overlay, a huge-DOM evaluate, or a
    dying browser whose calls hang instead of raising) could block far longer
    than any single step should. Without a per-step wall-clock bound that one
    step starves the remaining step budget and the caller's OUTER wall-clock
    (e.g. the live driver's asyncio.wait_for) cancels the whole run at ZERO
    recorded steps. The per-step watchdog must record a typed, recoverable
    failed step and let the loop proceed, so the run always returns bounded
    partial progress instead of hanging to a 0-step timeout.
    """
    sdk = HydraSDK()
    _configure_orchestrated_run(sdk)
    # Tighten the per-step watchdog so the test is fast and deterministic.
    object.__setattr__(sdk.config, "agent_step_timeout_seconds", 0.2)

    async def _hang(*args, **kwargs):
        await asyncio.sleep(30)  # never completes within the 0.2s watchdog
        return {"status": "completed", "trace": []}

    sdk.orchestrator.call_tool = mock.AsyncMock(side_effect=_hang)

    def always_pick(goal, tools, history):
        return ("dummy_tool", {})

    # The whole run MUST finish well under max_steps * per-call sleep (3*30s):
    # if the watchdog is absent this wait_for itself times out (the bug repro).
    result = await asyncio.wait_for(
        sdk.run(
            goal="keep going",
            target="https://example.com",
            max_steps=3,
            policy=always_pick,
        ),
        timeout=10,
    )

    assert result["steps"] >= 1
    reasons = [r.get("fallback_reason") for r in result["results"]]
    assert FallbackReason.BUDGET_EXHAUSTED.value in reasons
    # Every recorded step is a failed (timed-out) step, so the run is NOT a
    # verified success -- it reports honestly as a budget/step-exhausted run.
    assert result["status"] in ("max_steps_reached", "failed")


@pytest.mark.asyncio
async def test_run_policy_none_uses_mounted_execution_plan():
    """run() with policy=None consumes the canonical planner primary route."""
    sdk = HydraSDK()
    _configure_orchestrated_run(sdk, "planned_tool")

    with mock.patch.object(sdk.archive, "search_tools") as search_tools:
        result = await sdk.run(
            goal="find content",
            target="https://example.com",
            max_steps=5,
            policy=None,
        )

    assert result["steps"] == 1
    assert result["trace"][0]["tool"] == "planned_tool"
    search_tools.assert_not_called()


@pytest.mark.asyncio
async def test_run_returns_trace_dict_shape():
    """run() result must always contain session_id, status, steps, trace."""
    sdk = HydraSDK()
    _configure_orchestrated_run(sdk, browser=True)

    result = await sdk.run(
        goal="any goal",
        target="https://example.com",
        max_steps=1,
        policy=lambda g, t, h: None,
    )

    assert "session_id" in result
    assert "status" in result
    assert "steps" in result
    assert "trace" in result
    assert isinstance(result["trace"], list)
    assert isinstance(result["steps"], int)
    assert result["execution_context"]["browser_launched"] is True
    assert result["execution_context"]["terminal"] is True
    assert result["execution_context"]["kernel_state"] == "teardown"
    assert result["execution_context"]["session_open"] is False


# ---------------------------------------------------------------------------
# 5.  crawl() — C-F3 concurrency parameter (backward-compat + parallel path)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_crawl_concurrency_param_accepted():
    """crawl() must accept concurrency=N without error (C-F3 backward compat)."""
    sdk = HydraSDK()

    scraped_urls = []

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        scraped_urls.append(target)
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": [],
        }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value={"sitemaps": []}):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            results = await sdk.crawl(
                "https://example.com",
                limit=1,
                max_depth=0,
                concurrency=3,
            )

    assert len(results) == 1
    assert results[0]["url"] == "https://example.com"


@pytest.mark.asyncio
async def test_crawl_concurrency_1_matches_serial_behavior():
    """crawl(concurrency=1) must produce the same pages as the serial BFS."""
    sdk = HydraSDK()

    child_links = ["https://example.com/a", "https://example.com/b"]

    async def fake_scrape(target, formats=("markdown",), cdp_url=None):
        links = child_links if target == "https://example.com" else []
        return {
            "url": target,
            "cache_hit": False,
            "markdown": "# page",
            "links": links,
        }

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape), \
         mock.patch.object(sdk.scout, "scout", return_value={"sitemaps": []}):

        from hydra_aci.compliance import RobotsPolicy, RateLimiter
        with mock.patch.object(RobotsPolicy, "allowed", return_value=True), \
             mock.patch.object(RateLimiter, "acquire", return_value=None):

            results = await sdk.crawl(
                "https://example.com",
                limit=10,
                max_depth=1,
                concurrency=1,
                formats=("markdown", "links"),
            )

    urls = [r["url"] for r in results]
    assert "https://example.com" in urls
    # Both children should be crawled
    assert "https://example.com/a" in urls
    assert "https://example.com/b" in urls


# ---------------------------------------------------------------------------
# 6.  run() — C-B3 LLM policy: no-key path uses heuristic (gate test)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_no_llm_key_still_uses_deterministic_planner(monkeypatch):
    """Planner-driven run does not require an LLM key."""
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    sdk = HydraSDK()
    _configure_orchestrated_run(sdk, "planned_no_llm_tool")

    with mock.patch.object(sdk.archive, "search_tools") as search_tools:
        result = await sdk.run(
            goal="extract content",
            target="https://example.com",
            max_steps=5,
            policy=None,
        )

    assert result["steps"] == 1
    search_tools.assert_not_called()


# ---------------------------------------------------------------------------
# 7.  extract() — C-F6 LLM gate: no-key falls back to heuristic
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_extract_dict_schema_no_llm_key_uses_heuristic(monkeypatch):
    """extract(dict_schema) with no LLM key must use agentql_query (C-F6 gate)."""
    for key in ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "HYDRA_LLM_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    # Ensure pydantic is not available so dict path is taken
    pydantic_backup = sys.modules.pop("pydantic", None)
    try:
        sdk = HydraSDK()

        schema = {"type": "object", "properties": {"title": {}, "price": {}}}
        expected = {"title": "value_for_title", "price": "value_for_price"}

        with mock.patch.object(sdk, "agentql_query", return_value=expected) as mock_aq:
            result = await sdk.extract(
                "https://example.com", schema, prompt="find product info"
            )

        mock_aq.assert_called_once()
        assert result == expected
    finally:
        if pydantic_backup is not None:
            sys.modules["pydantic"] = pydantic_backup


@pytest.mark.asyncio
async def test_authenticated_extract_uses_authenticated_scrape(monkeypatch):
    """extract(authenticated=True) must reuse authenticated scrape in LLM mode."""
    import hydra_aci.llm_policy as llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: True)
    monkeypatch.setattr(llm_policy, "_call_llm", lambda prompt: '{"title": "Private"}')
    monkeypatch.setattr(llm_policy, "_extract_json", lambda raw: {"title": "Private"})

    sdk = HydraSDK()
    scrape_calls = []

    async def fake_scrape(target, formats=("markdown",), cdp_url=None, authenticated=False):
        scrape_calls.append(
            {
                "target": target,
                "formats": formats,
                "authenticated": authenticated,
            }
        )
        return {"markdown": "Private page content", "prose": "Private page content"}

    schema = {"type": "object", "properties": {"title": {}}}

    with mock.patch.object(sdk, "scrape", side_effect=fake_scrape):
        result = await sdk.extract(
            "https://example.com/private",
            schema,
            authenticated=True,
        )

    assert result == {"title": "Private"}
    # extract() feeds the LLM the markdown rendering (not the lossy prose pass)
    # so structured content (list/card items) survives; still authenticated.
    assert scrape_calls == [
        {
            "target": "https://example.com/private",
            "formats": ("markdown",),
            "authenticated": True,
        }
    ]
