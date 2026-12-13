"""
tests/test_data_plane_fidelity_fixes.py — regression tests for the
"data-plane fidelity" bug hunt against real public sites
(toscrape.com, scrapethissite.com, public JSON/RSS APIs):

    BUG #2 (poisoned links/provenance): ``EgressPolicy.fetch()`` (and
    everything downstream: ``Provenance.source_url``, the fetch ladder's
    markdown link resolution) must carry the LOGICAL (hostname) url the
    caller validated, never the DNS-pinned wire url the request was
    physically sent to. The pin itself (SSRF defense) must stay.

    BUG #3 (crawl never expands): a direct consequence of #2 -- once links
    carry the hostname, ``HydraSDK.crawl``'s ``_same_domain`` filter
    matches and the BFS frontier actually grows.

    BUG #4(a) (SPA loading-shell detection): ``FetchLadder._looks_like_spa``
    must also recognize an AJAX-loading placeholder shell (a loading/
    spinner marker element alongside an empty designated data-mount
    container) as a SPA, even when surrounding chrome (nav/footer) pushes
    the raw visible-text length past the original near-empty threshold.

    BUG #4(b) (browser must wait for delayed content): the browser rung's
    render-wait helper is bounded and best-effort.

    BUG #5 (wasteful browser for bare JSON/XML/RSS): the static rung must
    serve a non-HTML structured/text response (JSON/XML/RSS/Atom/plain)
    browserless instead of falling through to a browser launch.

All tests are hermetic: no real network call is made. Non-literal-IP
hostnames are used with an injected ``AddressResolver`` (never real DNS)
so the DNS-pinning behavior BUG #2 is about is actually exercised (a
literal-IP host, like the ``127.0.0.1`` used by the pre-existing
``tests/test_data_fetch_ladder.py``/``tests/test_data_plane_silver.py``
loopback fixtures, never shows this bug: the "pinned" address and the
logical host are the same string, so the bug is invisible there).
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.data.fetch_ladder import FetchLadder
from hydra_aci.egress import EgressPolicy
from hydra_aci.sdk import HydraSDK


# ---------------------------------------------------------------------------
# Shared fakes: a fake httpx response/client that never touches the network.
# ---------------------------------------------------------------------------


class _FakeResponse:
    """An httpx.Response-alike whose ``.url`` reflects the WIRE url the
    request was actually sent to (a DNS-pinned IP) -- exactly like real
    httpx would report, so the fix must not rely on this field."""

    def __init__(self, status_code: int, headers: dict, content: bytes, url: str) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self.url = url

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")


def _patch_httpx_client(handler):
    """Return a ``unittest.mock.patch`` context for ``httpx.AsyncClient``
    that routes every ``.request()``/``.get()`` call through *handler*
    (an ``async def handler(method, url, **kwargs) -> _FakeResponse``),
    exactly like ``tests/test_compliance.py`` already does for
    ``RobotsPolicy``'s internal client."""
    mock_client = AsyncMock()
    mock_client.request = AsyncMock(side_effect=handler)
    mock_client.get = AsyncMock(side_effect=lambda url, **kw: handler("GET", url, **kw))
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    return patch("httpx.AsyncClient", return_value=mock_client)


async def _public_resolver(_host: str, _port: int):
    """A resolver standing in for DNS -- always resolves to the same
    genuinely-public address regardless of hostname, so no ``EgressGrant``
    is needed (the resolved address alone passes the public-address check).
    This is the seam that makes the pinned-IP-vs-hostname distinction
    (Bug #2) real without touching actual DNS."""
    return ["93.184.216.34"]


# ---------------------------------------------------------------------------
# BUG #2 — EgressPolicy.fetch() must report the logical hostname url.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_egress_fetch_reports_logical_hostname_not_pinned_wire_ip():
    html = b"<html><body><a href='/next'>Next</a></body></html>"

    async def handler(_method, url, **_kwargs):
        # The wire url httpx actually saw carries the pinned IP -- prove
        # the fix doesn't accidentally read a hostname-carrying wire url.
        assert "93.184.216.34" in url
        return _FakeResponse(200, {"content-type": "text/html"}, html, url=url)

    policy = EgressPolicy(resolver=_public_resolver)
    with _patch_httpx_client(handler):
        response = await policy.fetch("GET", "https://hydra-fetch-test.example/products")

    assert response.url == "https://hydra-fetch-test.example/products"
    assert "93.184.216.34" not in response.url


@pytest.mark.asyncio
async def test_egress_fetch_preserves_pin_for_the_wire_request_itself():
    """The SSRF defense (DNS-pinning the WIRE request to a resolved IP)
    must be unchanged -- only the reported/logical url is fixed."""
    seen_wire_urls = []

    async def handler(_method, url, **_kwargs):
        seen_wire_urls.append(url)
        return _FakeResponse(200, {"content-type": "text/plain"}, b"ok", url=url)

    policy = EgressPolicy(resolver=_public_resolver)
    with _patch_httpx_client(handler):
        await policy.fetch("GET", "https://hydra-fetch-test.example/x")

    assert seen_wire_urls == ["https://93.184.216.34/x"]


# ---------------------------------------------------------------------------
# BUG #2 (ladder-level) + BUG #3 — markdown links / provenance / crawl
# expansion all carry the hostname, never the pinned IP.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_from_static_markdown_links_and_provenance_carry_hostname():
    html = (
        b"<html><head><title>T</title></head><body>"
        b"<h1>Hydra Fetch Test Page</h1>"
        b"<p>This is a real, server-rendered page with substantial visible "
        b"text so the SPA-shell heuristic does not fire.</p>"
        b"<a href='/next'>Next</a></body></html>"
    )

    async def handler(_method, url, **_kwargs):
        return _FakeResponse(200, {"content-type": "text/html; charset=utf-8"}, html, url=url)

    policy = EgressPolicy(resolver=_public_resolver)
    sdk = SimpleNamespace(config=HydraConfig(respect_robots=False), egress_policy=policy)
    ladder = FetchLadder()

    with _patch_httpx_client(handler):
        result = await ladder.fetch(
            "https://hydra-fetch-test.example/page", sdk=sdk, want="markdown"
        )

    assert result.provenance is not None
    assert result.provenance.method == "static"
    assert result.provenance.source_url == "https://hydra-fetch-test.example/page"
    assert result.links == ["https://hydra-fetch-test.example/next"]
    assert all("93.184.216.34" not in link for link in result.links)


def _rich_page(heading: str, links_html: str = "") -> bytes:
    """A minimal but content-rich HTML page: comfortably past the
    SPA-shell near-empty-visible-text threshold on its own, independent of
    whatever links are appended, so these crawl fixtures never accidentally
    trip the (unrelated, pre-existing) near-empty-shell heuristic."""
    return (
        f"<html><body><h1>{heading}</h1>"
        f"<p>This is real, server-rendered body text for the {heading} page, "
        f"long enough to comfortably clear the near-empty SPA-shell threshold.</p>"
        f"{links_html}</body></html>"
    ).encode("utf-8")


def _fake_site_handler(site: dict):
    """Build an httpx-client handler serving *site* (path -> (status,
    content_type, body bytes)); a 404 page for anything unlisted."""

    async def handler(_method, url, **_kwargs):
        import urllib.parse as _up

        path = _up.urlsplit(url).path or "/"
        status, ctype, body = site.get(path, (404, "text/plain", b"not found"))
        return _FakeResponse(status, {"content-type": ctype}, body, url=url)

    return handler


def _loopback_sdk_for_hostname_crawl() -> HydraSDK:
    sdk = HydraSDK(config=HydraConfig(respect_robots=False))
    sdk.egress_policy = EgressPolicy(resolver=_public_resolver)
    sdk.executor.egress_policy = sdk.egress_policy
    # Sitemap discovery (Head 1 scout) is orthogonal to this test (on-page
    # link BFS expansion); stub it out so it never attempts a live network
    # call of its own default (ungranted, real-DNS) EgressPolicy.
    sdk.scout.scout = AsyncMock(return_value={})
    return sdk


@pytest.mark.asyncio
async def test_crawl_expands_beyond_the_seed_once_links_carry_the_hostname():
    """BUG #3: before the Bug #2 fix, every on-page link resolved against
    the pinned IP, so ``_same_domain`` (comparing against the seed's real
    hostname) never matched and the frontier never grew past the seed
    page. After the fix, a real multi-link static page must expand."""
    site = {
        "/": (
            200,
            "text/html",
            _rich_page(
                "Home",
                "<a href='/products'>Products</a><a href='/about'>About</a>",
            ),
        ),
        "/products": (
            200,
            "text/html",
            _rich_page("Products", "<a href='/item1'>Item1</a>"),
        ),
        "/about": (200, "text/html", _rich_page("About")),
        "/item1": (200, "text/html", _rich_page("Item1")),
    }
    sdk = _loopback_sdk_for_hostname_crawl()

    with _patch_httpx_client(_fake_site_handler(site)):
        pages = await sdk.crawl(
            "https://hydra-crawl-test.example/", limit=10, max_depth=2
        )

    assert len(pages) > 1
    assert all(p.get("provenance", {}).get("method") == "static" for p in pages)
    assert all(p.get("browser_launched") is False for p in pages)


@pytest.mark.asyncio
async def test_crawl_same_domain_tolerates_case_and_trailing_dot():
    """BUG #3 hardening: ``_same_domain`` compares the normalized
    registrable host, not a raw netloc string -- a discovered link with a
    different case or a trailing DNS-root dot is still the same domain."""
    site = {
        "/": (
            200,
            "text/html",
            _rich_page(
                "Home",
                "<a href='https://HYDRA-CRAWL-TEST.EXAMPLE/upper'>Upper</a>"
                "<a href='https://hydra-crawl-test.example./dotted'>Dotted</a>",
            ),
        ),
        "/upper": (200, "text/html", _rich_page("Upper")),
        "/dotted": (200, "text/html", _rich_page("Dotted")),
    }
    sdk = _loopback_sdk_for_hostname_crawl()

    with _patch_httpx_client(_fake_site_handler(site)):
        pages = await sdk.crawl(
            "https://hydra-crawl-test.example/", limit=10, max_depth=1
        )

    assert len(pages) == 3


# ---------------------------------------------------------------------------
# BUG #5 — a bare JSON/XML/RSS response is served browserless.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_static_rung_serves_bare_json_response_browserless():
    payload = {"quotes": [{"text": "hello", "author": "a"}]}
    body = json.dumps(payload).encode("utf-8")

    async def handler(_method, url, **_kwargs):
        return _FakeResponse(200, {"content-type": "application/json"}, body, url=url)

    policy = EgressPolicy(resolver=_public_resolver)
    sdk = SimpleNamespace(config=HydraConfig(respect_robots=False), egress_policy=policy)
    ladder = FetchLadder()

    with _patch_httpx_client(handler):
        result = await ladder.fetch_document(
            "https://hydra-fetch-test.example/api/quotes", sdk=sdk
        )

    assert result is not None
    assert result.provenance is not None
    assert result.provenance.method == "static"
    assert result.data == payload
    assert result.markdown == body.decode("utf-8")


@pytest.mark.asyncio
async def test_static_rung_serves_bare_rss_xml_response_browserless():
    body = (
        b"<?xml version='1.0'?><rss><channel><title>Feed</title>"
        b"<item><title>Entry</title></item></channel></rss>"
    )

    async def handler(_method, url, **_kwargs):
        return _FakeResponse(200, {"content-type": "application/rss+xml"}, body, url=url)

    policy = EgressPolicy(resolver=_public_resolver)
    sdk = SimpleNamespace(config=HydraConfig(respect_robots=False), egress_policy=policy)
    ladder = FetchLadder()

    with _patch_httpx_client(handler):
        result = await ladder.fetch_document(
            "https://hydra-fetch-test.example/feed.rss", sdk=sdk
        )

    assert result is not None
    assert result.provenance is not None
    assert result.provenance.method == "static"
    assert result.markdown == body.decode("utf-8")


@pytest.mark.asyncio
async def test_scrape_of_bare_json_endpoint_reports_browser_launched_false():
    """The exact regression scenario: ``scrape(formats=("markdown",))``
    against a bare JSON endpoint must not launch a browser."""
    payload = {"ok": True, "items": [1, 2, 3]}
    body = json.dumps(payload).encode("utf-8")

    async def handler(_method, url, **_kwargs):
        return _FakeResponse(200, {"content-type": "application/json"}, body, url=url)

    sdk = HydraSDK(config=HydraConfig(respect_robots=False))
    sdk.egress_policy = EgressPolicy(resolver=_public_resolver)
    sdk.executor.egress_policy = sdk.egress_policy

    with _patch_httpx_client(handler):
        result = await sdk.scrape(
            "https://hydra-fetch-test.example/api/data", formats=("markdown",)
        )

    assert result.get("browser_launched") is False
    assert result["provenance"]["method"] == "static"


# ---------------------------------------------------------------------------
# BUG #4(a) — loading-placeholder / empty-AJAX-container shells are SPAs.
# ---------------------------------------------------------------------------


def test_looks_like_spa_detects_loading_placeholder_shell():
    """Modeled on quotes.toscrape.com/scroll: substantial nav/footer chrome
    (well past the bare near-empty threshold) plus a "Loading..." marker
    element and an empty designated content container."""
    html = (
        "<html><body>"
        "<div class='row header-box'><h1><a href='/'>Quotes to Scrape</a></h1>"
        "<a href='/login'>Login</a></div>"
        "<div class='quotes'></div>"
        "<div id='loading' style='background-color: #eeeecc'><h5>Loading...</h5></div>"
        "<footer><p>Quotes by: <a href='https://www.goodreads.com/quotes'>GoodReads.com</a></p>"
        "<p>Made with love by <a href='https://www.zyte.com'>Zyte</a></p></footer>"
        "</body></html>"
    )
    ladder = FetchLadder()
    assert ladder._looks_like_spa(html) is True


def test_looks_like_spa_detects_empty_ajax_container_shell():
    """Modeled on scrapethissite.com/pages/ajax-javascript: nav-only chrome
    well past the bare near-empty threshold, a hidden loading spinner, and
    an empty ``<tbody>`` the AJAX call was supposed to populate."""
    html = (
        "<html><body>"
        "<nav id='site-nav'><ul><li><a href='/'>Home</a></li>"
        "<li><a href='/lessons/'>Lessons</a></li>"
        "<li><a href='/faq/'>FAQ</a></li><li><a href='/login/'>Login</a></li></ul></nav>"
        "<p class='lead'>Click through a bunch of great films. "
        "Learn how content is added to the page asynchronously with Javascript "
        "and how you can scrape it.</p>"
        "<div id='loading' style='display:none'><img src='/ajax-loader.gif'/></div>"
        "<table class='table' style='display:none'>"
        "<tbody id='table-body'></tbody></table>"
        "</body></html>"
    )
    ladder = FetchLadder()
    assert ladder._looks_like_spa(html) is True


def test_looks_like_spa_stays_false_for_content_rich_static_page():
    """Non-regression: a real content-rich static page (no loading/spinner
    marker, no empty data-mount container) must stay browserless-eligible."""
    html = (
        "<html><body><h1>Products</h1>"
        "<table border='1'><tr><th>Name</th><th>Price</th></tr>"
        "<tr><td>Widget A</td><td>$9.99</td></tr>"
        "<tr><td>Widget B</td><td>$14.99</td></tr></table>"
        "<p><a href='/page1'>Related crawl path</a></p>"
        "</body></html>"
    )
    ladder = FetchLadder()
    assert ladder._looks_like_spa(html) is False


def test_looks_like_spa_original_near_empty_shell_still_detected():
    """Non-regression: the original bare-root-div SPA shell heuristic is
    untouched by the new loading/empty-container signals."""
    ladder = FetchLadder()
    spa_html = "<html><body><div id='root'></div><script src='/app.js'></script></body></html>"
    assert ladder._looks_like_spa(spa_html) is True


# ---------------------------------------------------------------------------
# BUG #4(b) — the browser rung's bounded render-wait helper.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wait_for_rendered_content_polls_with_a_bounded_timeout():
    from hydra_aci.data.fetch_ladder import wait_for_rendered_content

    calls = []

    async def fake_wait_for_function(expr, *, arg=None, timeout=None):
        calls.append((expr, arg, timeout))

    page = SimpleNamespace(wait_for_function=fake_wait_for_function)
    await wait_for_rendered_content(page)

    assert len(calls) == 1
    _expr, _arg, timeout = calls[0]
    assert timeout is not None and 0 < timeout <= 10_000


@pytest.mark.asyncio
async def test_wait_for_rendered_content_never_raises_on_timeout():
    from hydra_aci.data.fetch_ladder import wait_for_rendered_content

    async def raising_wait(*_args, **_kwargs):
        raise TimeoutError("simulated Playwright timeout")

    page = SimpleNamespace(wait_for_function=raising_wait)
    await wait_for_rendered_content(page)  # must not raise


@pytest.mark.asyncio
async def test_wait_for_rendered_content_is_a_noop_for_pages_without_the_hook():
    from hydra_aci.data.fetch_ladder import wait_for_rendered_content

    page = SimpleNamespace()  # no wait_for_function at all
    await wait_for_rendered_content(page)  # must not raise
