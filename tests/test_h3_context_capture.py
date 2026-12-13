"""Task 4 / plan.md Section 2A.4 (Playwright): context-wide H3 network
capture and identity-correlated request/response pairing.

Confirmed gap this closes (code-review finding, Task 4 pass): H3's
``NetworkSniffer.attach(page)`` only ever registered listeners on the single
Playwright ``Page`` object handed to it (head3_sniffer.py's old
``attach(self, page)``). Any request made by a POPUP, a new tab opened via
``target="_blank"``, or another page created under the same
``BrowserContext`` was invisible to H3 -- this file did not exist and
``head3_sniffer.py`` had never been touched to add context-wide capture, per
plan.md's Playwright bullet: "Install BrowserContext.route egress guards
before creating the first page ... Replace H3's URL/method stack pairing
with context request, response, requestfinished, and requestfailed events
correlated through the actual request object."

This suite pins:

 1. ``NetworkSniffer.attach_context(context)`` -- the new explicit primitive
    -- observes traffic from MULTIPLE pages/popups sharing one context.
 2. ``NetworkSniffer.attach(page)`` transparently upgrades to context-wide
    capture ONLY when ``page.context`` is a genuine
    ``playwright.async_api.BrowserContext`` (verified via ``isinstance``,
    never duck-typing) -- so every existing ``unittest.mock.Mock``-based
    sniffer test (whose attribute access auto-vivifies a truthy-looking
    ``.context.on``) keeps attaching to the page exactly as before.
 3. Request/response pairing is now correlated by the actual Playwright
    request OBJECT identity rather than a (url, method, most-recent) text
    match -- required once one sniffer legitimately observes multiple pages
    at once, since two pages hitting the identical (method, url)
    concurrently is then an ordinary cross-tab occurrence, not a rare
    same-page race.

No Playwright/real-browser dependency: uses the existing hermetic
``tests/probe/xhr_fixture.py`` doubles (``FakePage``, ``FakeRequest``,
``FakeResponse``) plus a small local ``FakeContext`` double that mirrors the
same ``.on(event, handler)`` surface a real ``BrowserContext`` exposes.
"""
from __future__ import annotations

from typing import Any, Dict
from unittest import mock

import pytest

from hydra_aci.heads.head3_sniffer import NetworkSniffer
from tests.probe.xhr_fixture import FakePage, FakeRequest, FakeResponse


class FakeContext:
    """Minimal BrowserContext double: only the ``.on(event, handler)``
    surface ``NetworkSniffer.attach_context`` reads, matching real
    Playwright's ``BrowserContext.on("request"/"response", ...)`` API.
    Deliberately NOT an instance of ``playwright.async_api.BrowserContext``,
    so it also serves to prove ``attach()``'s isinstance guard does not
    (and must not) auto-upgrade for an arbitrary test double -- only
    ``attach_context()`` called explicitly exercises this double.
    """

    def __init__(self) -> None:
        self._listeners: Dict[str, Any] = {}

    def on(self, event_name: str, handler: Any) -> None:
        self._listeners[event_name] = handler

    async def fire_request(self, request: FakeRequest) -> None:
        handler = self._listeners.get("request")
        if handler is not None:
            await handler(request)

    async def fire_response(self, response: FakeResponse) -> None:
        handler = self._listeners.get("response")
        if handler is not None:
            await handler(response)


@pytest.mark.asyncio
async def test_attach_context_captures_traffic_from_two_different_pages():
    """Two distinct pages sharing ONE context both get observed once the
    sniffer is attached at the context level -- the "popup/new tab" case a
    page-scoped attach() can never see."""
    sniffer = NetworkSniffer()
    context = FakeContext()
    sniffer.attach_context(context)

    req_a = FakeRequest("GET", "https://spa.example/api/a")
    resp_a = FakeResponse(req_a, body={"page": "a"})
    req_b = FakeRequest("GET", "https://spa.example/api/b")
    resp_b = FakeResponse(req_b, body={"page": "b"})

    await context.fire_request(req_a)
    await context.fire_response(resp_a)
    await context.fire_request(req_b)
    await context.fire_response(resp_b)

    urls = {call["url"] for call in sniffer.get_endpoints()}
    assert urls == {"https://spa.example/api/a", "https://spa.example/api/b"}


@pytest.mark.asyncio
async def test_attach_upgrades_to_context_for_a_real_playwright_context():
    """attach(page) must transparently upgrade to context-wide capture when
    page.context is a genuine playwright.async_api.BrowserContext -- proven
    here by attaching a real BrowserContext CLASS spec'd Mock (so
    isinstance() succeeds) and firing the event through the CONTEXT's
    registered listener rather than the page's."""
    from playwright.async_api import BrowserContext as RealBrowserContext

    sniffer = NetworkSniffer()
    context = mock.create_autospec(RealBrowserContext, instance=True)
    listeners: Dict[str, Any] = {}
    context.on.side_effect = lambda name, handler: listeners.__setitem__(name, handler)
    page = FakePage()
    page.context = context

    sniffer.attach(page)

    context.on.assert_any_call("request", sniffer._handle_request)
    context.on.assert_any_call("response", sniffer._handle_response)

    request = FakeRequest("GET", "https://spa.example/api/context-routed")
    response = FakeResponse(request, body={"ok": True})
    await listeners["request"](request)
    await listeners["response"](response)

    urls = {call["url"] for call in sniffer.get_endpoints()}
    assert "https://spa.example/api/context-routed" in urls


@pytest.mark.asyncio
async def test_attach_does_not_upgrade_for_a_bare_mock_page():
    """Regression (the exact hazard the isinstance guard exists for):
    unittest.mock.Mock() auto-vivifies ANY attribute access, so a bare
    ``mock.Mock()`` page's ``.context`` and ``.context.on`` both look truthy
    and callable. attach() must NOT treat that as a real context -- it must
    keep attaching to the page itself, exactly like the pre-existing
    test_case_026_sniffer_attach in tests/test_hydra_cases.py asserts."""
    sniffer = NetworkSniffer()
    mock_page = mock.Mock()

    sniffer.attach(mock_page)

    mock_page.on.assert_any_call("request", sniffer._handle_request)
    mock_page.on.assert_any_call("response", sniffer._handle_response)
    # The auto-vivified mock_page.context must never have been subscribed.
    mock_page.context.on.assert_not_called()


@pytest.mark.asyncio
async def test_attach_falls_back_to_page_scope_without_a_context():
    """Regression: existing bare FakePage doubles (no .context attribute --
    the shape every other probe/xhr test in this repo already uses) must
    keep working exactly as before."""
    sniffer = NetworkSniffer()
    page = FakePage()
    sniffer.attach(page)

    await page.fire_get_json("https://spa.example/api/products", {"items": []})

    urls = {call["url"] for call in sniffer.get_endpoints()}
    assert urls == {"https://spa.example/api/products"}


@pytest.mark.asyncio
async def test_concurrent_same_endpoint_on_two_pages_does_not_cross_pair():
    """Two DIFFERENT pages/requests in the same context call the identical
    (method, url) concurrently, with responses arriving in the OPPOSITE
    order from requests (resp_a first, even though req_a was issued first
    and req_b was issued second). The previous "most-recent (url, method)
    with response=None" stack heuristic pairs strictly by push/pop order and
    gets this backwards: resp_a would be matched to req_b's pending call
    (the most recently pushed unmatched entry), and resp_b would then be
    matched to req_a's call -- a silent cross-page swap. Distinct response
    body SHAPES (different field names, not just values) make the swap
    observable through the inferred body_schema even after schema inference
    discards the literal payload. Identity-based pairing must get this
    right regardless of arrival order.
    """
    sniffer = NetworkSniffer()
    context = FakeContext()
    sniffer.attach_context(context)

    req_a = FakeRequest("GET", "https://spa.example/api/shared")
    req_b = FakeRequest("GET", "https://spa.example/api/shared")

    # Both requests observed first (both pending), THEN responses arrive
    # with resp_a (the FIRST request's response) resolving first.
    await context.fire_request(req_a)
    await context.fire_request(req_b)

    resp_a = FakeResponse(req_a, body={"marker_a": True})
    await context.fire_response(resp_a)

    resp_b = FakeResponse(req_b, body={"marker_b": True})
    await context.fire_response(resp_b)

    # Requests are appended in issue order regardless of response arrival
    # order, so index 0 is always req_a's call and index 1 is req_b's.
    assert sniffer.intercepted_calls[0]["url"] == "https://spa.example/api/shared"
    assert sniffer.intercepted_calls[1]["url"] == "https://spa.example/api/shared"
    assert sniffer.intercepted_calls[0]["response"]["body_schema"] == {"marker_a": "bool"}
    assert sniffer.intercepted_calls[1]["response"]["body_schema"] == {"marker_b": "bool"}


def test_get_endpoints_never_exposes_the_internal_request_object():
    """The internal ``_request_obj`` correlation handle must never leak
    through the public ``get_endpoints()`` read path (used by probe.py and
    capability compilation) -- it is not JSON-serializable and is not part
    of any public output shape."""
    sniffer = NetworkSniffer()
    sniffer.intercepted_calls.append(
        {
            "url": "https://a.example/api",
            "path": "/api",
            "method": "GET",
            "headers": {},
            "post_data": None,
            "response": None,
            "_request_obj": object(),
        }
    )
    endpoints = sniffer.get_endpoints()
    assert len(endpoints) == 1
    assert "_request_obj" not in endpoints[0]
