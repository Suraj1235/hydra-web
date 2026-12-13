"""
tests/test_data_fetch_ladder.py — Task 13 Wave 1 tests for
``hydra_aci.data.fetch_ladder.FetchLadder``.

These pin the structured-first ladder's ordering contract against a real
``benchmarks.refapp.server.ReferenceApp`` (loopback-only, ephemeral port,
same pattern as ``tests/probe/test_probe_wiring.py``):

    - /api/products  -> the API rung wins, no browser launched.
    - /products       -> the static rung wins (real server-rendered HTML),
                          no browser launched.
    - a JS-shell page -> ``_looks_like_spa`` detects it and the ladder
                          falls through to the browser rung.
    - every result carries a ``Provenance`` record naming the rung that
      served it.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from benchmarks.refapp.server import ReferenceApp
from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressGrant, EgressPolicy, EgressResponse
from hydra_aci.sdk import HydraSDK


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _loopback_sdk() -> HydraSDK:
    """A real ``HydraSDK`` configured for the loopback-only refapp fixture.

    Several separate compliance layers must all be told this is a
    permitted test target, exactly as ``tests/probe/test_probe_wiring.py``
    does for its real-refapp/real-browser scenario:

      - ``EgressPolicy`` (used by the ladder's own static/api HTTP GET and,
        internally, by ``RobotsPolicy``'s robots.txt fetch) denies
        non-public addresses -- including loopback -- unless explicitly
        granted. ``sdk.egress_policy`` is the seam every data-plane
        component already reads (see ``action_executor.py``).
      - The browser enclave's own ``check_navigation_allowed`` builds its
        *own* internal ``RobotsPolicy`` (with no way to inject a grant),
        so real navigation to a loopback URL needs ``respect_robots=False``
        to avoid it trying (and failing) to fetch robots.txt through the
        default, ungranted egress policy.
      - Head 5's ``BiometricCamouflage.human_navigate`` independently
        re-checks egress with its own ``EgressPolicy()`` (also with no
        grant by default); ``sdk._camouflage_factory`` is the seam
        ``_with_page``/``scrape`` already call per-session, so pointing it
        at a camouflage instance built with the granted policy is the
        real (non-monkeypatched) way to unblock a real browser rung
        fetch against this loopback fixture.
    """
    sdk = HydraSDK(config=HydraConfig(respect_robots=False))
    sdk.egress_policy = EgressPolicy(grant=EgressGrant.from_values(hosts=["127.0.0.1"]))
    sdk.executor.egress_policy = sdk.egress_policy
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    sdk._camouflage_factory = lambda: BiometricCamouflage(egress_policy=sdk.egress_policy)
    return sdk


@pytest.fixture
def refapp():
    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        yield base_url
    finally:
        app.stop()


@pytest.mark.asyncio
async def test_api_rung_serves_products_endpoint_without_a_browser(refapp):
    from hydra_aci.data.fetch_ladder import FetchLadder

    sdk = _loopback_sdk()
    ladder = FetchLadder()
    result = await ladder.fetch(f"{refapp}/api/products", sdk=sdk, want="data")

    assert result.provenance.method == "api"
    assert result.data is not None


@pytest.mark.asyncio
async def test_static_rung_serves_server_rendered_html_without_a_browser(refapp):
    from hydra_aci.data.fetch_ladder import FetchLadder

    sdk = _loopback_sdk()
    ladder = FetchLadder()
    result = await ladder.fetch(f"{refapp}/products", sdk=sdk, want="markdown")

    assert result.provenance.method == "static"
    assert result.markdown
    assert result.links


def test_looks_like_spa_detects_js_only_shell():
    from hydra_aci.data.fetch_ladder import FetchLadder

    ladder = FetchLadder()
    spa_html = "<html><body><div id='root'></div><script src='/app.js'></script></body></html>"
    real_html = "<html><body><h1>Products</h1><p>A real page with content.</p></body></html>"

    assert ladder._looks_like_spa(spa_html) is True
    assert ladder._looks_like_spa(real_html) is False


@pytest.mark.asyncio
async def test_browser_rung_is_the_fallback_for_a_spa_shell(refapp, monkeypatch):
    from hydra_aci.data import fetch_ladder as fetch_ladder_mod

    sdk = _loopback_sdk()
    ladder = fetch_ladder_mod.FetchLadder()

    # Force the static rung to report a SPA shell so the ladder must fall
    # through to the browser rung.
    monkeypatch.setattr(ladder, "_looks_like_spa", lambda html: True)

    result = await ladder.fetch(f"{refapp}/products", sdk=sdk, want="markdown")
    assert result.provenance.method == "browser"


@pytest.mark.asyncio
async def test_every_rung_result_carries_provenance(refapp):
    from hydra_aci.data.fetch_ladder import FetchLadder

    sdk = _loopback_sdk()
    ladder = FetchLadder()

    for path, expected_method in (
        ("/api/products", "api"),
        ("/products", "static"),
    ):
        result = await ladder.fetch(f"{refapp}{path}", sdk=sdk, want="markdown")
        assert result.provenance is not None
        assert result.provenance.method == expected_method
        assert result.provenance.source_url


def _no_network_sdk(egress_policy: object) -> SimpleNamespace:
    """A minimal fake SDK for unit-testing ``_fetch_raw_uncached`` directly,
    with robots checking disabled (no network) and a caller-supplied fake
    ``egress_policy`` in place of a real HTTP client.
    """
    return SimpleNamespace(config=HydraConfig(respect_robots=False), egress_policy=egress_policy)


@pytest.mark.asyncio
async def test_the_ladder_issues_one_request_and_does_not_retry_itself():
    """This rung used to retry a 403 with its own second bot User-Agent.

    MEASURED across ten hosts, that string
    (`Mozilla/5.0 (compatible; HydraACI-Fetcher/1.0; ...)`) scored IDENTICALLY
    to the default on every one -- 500/500, 403/403, 404/404, 200/200. It is
    the default wearing a different product name, and a WAF that refuses one
    bot string refuses the next, so it bought an extra request per refusal and
    never once changed an outcome.

    Retrying a refused identity now belongs to `EgressPolicy`, which is where
    the User-Agent is chosen and so covers EVERY caller -- including the
    executor's api path, which this rung's private retry never touched.
    """
    from hydra_aci.data.fetch_ladder import FetchLadder

    calls: list[object] = []

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            calls.append(kwargs.get("headers"))
            return EgressResponse(status_code=403, headers={}, body=b"forbidden", url=url)

    sdk = _no_network_sdk(FakeEgressPolicy())
    ladder = FetchLadder()

    response = await ladder._fetch_raw_uncached("https://example.com/data", sdk)

    assert len(calls) == 1, "the rung must not run an escalation of its own"
    assert response.status_code == 403, "the real outcome, never a fabricated success"


@pytest.mark.asyncio
async def test_a_refused_fetch_still_escalates_through_the_real_egress_policy():
    """Deleting the private retry must not delete the CAPABILITY. Driven
    through a real `EgressPolicy` so the escalation that replaced it is proven
    to serve this rung, not merely to exist elsewhere."""
    from hydra_aci.data.fetch_ladder import FetchLadder
    from hydra_aci.egress import BROWSER_ESCALATION_USER_AGENT, EgressPolicy

    agents: list[str] = []

    class FakeClient:
        async def request(self, _method, _url, **kwargs):
            headers = dict(kwargs.get("headers") or {})
            agent = next(
                (v for k, v in headers.items() if str(k).lower() == "user-agent"), ""
            )
            agents.append(agent)
            status = 200 if agent == BROWSER_ESCALATION_USER_AGENT else 403
            return SimpleNamespace(
                status_code=status,
                headers={"content-type": "text/html"},
                content=b"<html><body>real content</body></html>",
                text="<html><body>real content</body></html>",
            )

    async def public_resolver(_host, _port):
        return ["93.184.216.34"]

    policy = EgressPolicy(resolver=public_resolver)

    async def fetch(method, url, **kwargs):
        response, _logical, _escalated = await policy._request_tracked(
            FakeClient(), method, url, headers=kwargs.get("headers") or {}
        )
        return EgressResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            body=response.content,
            url=url,
        )

    sdk = _no_network_sdk(SimpleNamespace(fetch=fetch))
    ladder = FetchLadder()

    response = await ladder._fetch_raw_uncached("https://example.com/data", sdk)

    assert response.status_code == 200
    assert agents[-1] == BROWSER_ESCALATION_USER_AGENT
    assert "compatible" not in agents[-1], "a browser identity, not a second bot string"


@pytest.mark.asyncio
async def test_the_next_page_link_header_is_surfaced_as_a_link():
    """A paginated API says where page 2 is in a `Link: <...>; rel="next"`
    header, and nothing read it -- the ladder parsed Link only for
    rel=describedby/service-desc. So a run reading page 1 of a result set had
    no way to know a page 2 existed, and answered from a first page as though
    it were the whole set."""
    body = b'{"results": [{"name": "one"}]}'
    headers = {
        "content-type": "application/json",
        "link": '<https://api.example.com/items?page=3>; rel="last", '
                '<https://api.example.com/items?page=2>; rel="next"',
    }

    class FakeEgressPolicy:
        async def fetch(self, _method, url, **_kwargs):
            return EgressResponse(status_code=200, headers=headers, body=body, url=url)

    result = await _static(_no_network_sdk(FakeEgressPolicy()), "https://api.example.com/items")

    assert result is not None
    assert result.metadata.get("next_url") == "https://api.example.com/items?page=2"
    assert "https://api.example.com/items?page=2" in (result.links or [])


@pytest.mark.asyncio
async def test_an_html_page_surfaces_its_next_page_link():
    """The first cut of this only ran on the non-HTML branch, so a paginated
    HTML listing -- forum threads, search results, a docs index -- got nothing.
    That is the common case, and it was the one left out."""
    body = b"<html><body><h1>Results page 1</h1><a href='/x'>x</a></body></html>"
    headers = {
        "content-type": "text/html; charset=utf-8",
        "link": '<https://forum.example.com/t/abc?page=2>; rel="next"',
    }

    class FakeEgressPolicy:
        async def fetch(self, _method, url, **_kwargs):
            return EgressResponse(status_code=200, headers=headers, body=body, url=url)

    result = await _static(_no_network_sdk(FakeEgressPolicy()), "https://forum.example.com/t/abc")

    assert result is not None
    assert result.metadata.get("next_url") == "https://forum.example.com/t/abc?page=2"
    assert "https://forum.example.com/t/abc?page=2" in (result.links or [])


@pytest.mark.asyncio
async def test_the_api_rung_surfaces_its_next_page_link():
    """A JSON API is where pagination MATTERS most, and the api rung returns
    before the static rung's branch is ever reached."""
    from hydra_aci.data.fetch_ladder import FetchLadder

    headers = {
        "content-type": "application/json",
        "link": '<https://api.example.com/items?page=2>; rel="next"',
    }

    class FakeEgressPolicy:
        async def fetch(self, _method, url, **_kwargs):
            return EgressResponse(
                status_code=200, headers=headers, body=b'{"items":[1,2]}', url=url
            )

    result = await FetchLadder()._from_api(
        "https://api.example.com/items",
        sdk=_no_network_sdk(FakeEgressPolicy()),
        session_id=None,
        want="data",
        schema=None,
        authenticated=False,
    )

    assert result is not None and result.data == {"items": [1, 2]}
    assert result.metadata.get("next_url") == "https://api.example.com/items?page=2"


@pytest.mark.asyncio
async def test_a_link_header_without_a_next_relation_adds_nothing():
    body = b'{"results": []}'
    headers = {
        "content-type": "application/json",
        "link": '<https://api.example.com/schema>; rel="describedby"',
    }

    class FakeEgressPolicy:
        async def fetch(self, _method, url, **_kwargs):
            return EgressResponse(status_code=200, headers=headers, body=body, url=url)

    result = await _static(_no_network_sdk(FakeEgressPolicy()), "https://api.example.com/items")

    assert result is not None and result.metadata.get("next_url") is None


@pytest.mark.asyncio
async def test_a_429_is_waited_out_rather_than_escalated_past():
    """"Too Many Requests" is the one refusal that says exactly how to succeed.

    Asking again immediately under a browser identity is the wrong answer to
    the right signal, so 429 is correctly excluded from UA escalation -- but
    nothing waited either. The 429 fell out of the static rung as a non-2xx,
    the ladder escalated to a full browser, and the rate limit was still there
    when it arrived. Honouring Retry-After turns a wasted browser launch into a
    two-second pause.
    """
    from hydra_aci.egress import EgressPolicy

    attempts: list[float] = []
    slept: list[float] = []

    class FakeClient:
        async def request(self, _method, _url, **_kwargs):
            attempts.append(1.0)
            if len(attempts) == 1:
                return SimpleNamespace(
                    status_code=429,
                    headers={"retry-after": "2", "content-type": "text/plain"},
                    content=b"slow down",
                    text="slow down",
                )
            return SimpleNamespace(
                status_code=200,
                headers={"content-type": "text/plain"},
                content=b"the data",
                text="the data",
            )

    async def public_resolver(_host, _port):
        return ["93.184.216.34"]

    async def fake_sleep(seconds):
        slept.append(seconds)

    policy = EgressPolicy(resolver=public_resolver)
    response, _, _escalated = await policy._request_tracked(
        FakeClient(), "GET", "https://example.com/api", headers={}, sleep=fake_sleep
    )

    assert len(attempts) == 2, "the rate limit was never retried"
    assert slept == [2.0], f"Retry-After was not honoured: {slept}"
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_a_429_retry_is_bounded_and_does_not_hang():
    """A hostile or broken Retry-After must not park a run for an hour, and one
    retry is the whole budget -- a host still refusing after its own stated
    wait is refusing."""
    from hydra_aci.egress import _MAX_RETRY_AFTER_SECONDS, EgressPolicy

    attempts: list[int] = []
    slept: list[float] = []

    class FakeClient:
        async def request(self, _method, _url, **_kwargs):
            attempts.append(1)
            return SimpleNamespace(
                status_code=429,
                headers={"retry-after": "86400"},
                content=b"no",
                text="no",
            )

    async def public_resolver(_host, _port):
        return ["93.184.216.34"]

    async def fake_sleep(seconds):
        slept.append(seconds)

    policy = EgressPolicy(resolver=public_resolver)
    response, _, _escalated = await policy._request_tracked(
        FakeClient(), "GET", "https://example.com/api", headers={}, sleep=fake_sleep
    )

    # THE BOUND WIDENED DELIBERATELY, AND IS STILL A BOUND. This originally
    # asserted exactly ONE retry. The quota-refusal work (API-33) made a
    # rate-limited read retry up to `_MAX_RATE_LIMIT_RETRIES` times under a
    # TOTAL back-pressure ceiling of `_MAX_RATE_LIMIT_WAIT_SECONDS`, which is a
    # better bound for an unattended loop than a single attempt: a host asking
    # for a short pause twice is a normal API, not a refusal.
    #
    # What must never change is that it TERMINATES. A hostile `Retry-After:
    # 86400` still buys bounded waits and then an honest 429 -- never an hour,
    # and never a fabricated success.
    from hydra_aci.egress import _MAX_RATE_LIMIT_RETRIES, _MAX_RATE_LIMIT_WAIT_SECONDS

    assert all(w <= float(_MAX_RETRY_AFTER_SECONDS) for w in slept), (
        f"a single wait exceeded the per-wait cap: {slept}"
    )
    assert sum(slept) <= _MAX_RATE_LIMIT_WAIT_SECONDS, (
        f"total back-pressure {sum(slept)}s exceeded the {_MAX_RATE_LIMIT_WAIT_SECONDS}s ceiling"
    )
    assert len(slept) <= _MAX_RATE_LIMIT_RETRIES, f"more retries than the bound: {slept}"
    assert len(attempts) == len(slept) + 1, "a wait must correspond to exactly one re-send"
    assert response.status_code == 429, "the real outcome, never a fabricated success"


@pytest.mark.asyncio
async def test_a_429_on_a_write_is_never_re_sent():
    """A 429 on a POST can mean the write LANDED and the response was shaped by
    a limiter downstream of it; re-sending would double-submit."""
    from hydra_aci.egress import EgressPolicy

    attempts: list[int] = []

    class FakeClient:
        async def request(self, _method, _url, **_kwargs):
            attempts.append(1)
            return SimpleNamespace(
                status_code=429, headers={"retry-after": "1"}, content=b"no", text="no"
            )

    async def public_resolver(_host, _port):
        return ["93.184.216.34"]

    policy = EgressPolicy(resolver=public_resolver)
    await policy._request_tracked(
        FakeClient(), "POST", "https://example.com/api", headers={}, sleep=lambda _s: None
    )

    assert len(attempts) == 1


@pytest.mark.asyncio
async def test_fetch_raw_does_not_retry_a_non_403_response():
    from hydra_aci.data.fetch_ladder import FetchLadder

    calls: list[object] = []

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            calls.append(kwargs.get("headers"))
            return EgressResponse(
                status_code=200, headers={}, body=b"<html>ok</html>", url=url
            )

    sdk = _no_network_sdk(FakeEgressPolicy())
    ladder = FetchLadder()

    response = await ladder._fetch_raw_uncached("https://example.com/data", sdk)

    assert len(calls) == 1
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Rung 3.5: rendering-proxy fallback (Agent-Reach-style browserless bypass)
# ---------------------------------------------------------------------------

def _reader_proxy_sdk(egress_policy: object, **cfg) -> SimpleNamespace:
    return SimpleNamespace(
        config=HydraConfig(respect_robots=False, **cfg),
        egress_policy=egress_policy,
    )


@pytest.mark.asyncio
async def test_reader_proxy_serves_markdown_when_static_blocked():
    """When the direct fetch is blocked/SPA (static rung returned None), the
    reader-proxy rung routes the read through r.jina.ai and returns markdown --
    browserless anti-bot bypass."""
    from hydra_aci.data.fetch_ladder import FetchLadder

    seen: list[str] = []

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            seen.append(url)
            return EgressResponse(
                status_code=200,
                headers={"content-type": "text/plain"},
                body=b"# Blocked Page\n\nThe latest value is 3.14.6 per the page.",
                url=url,
            )

    sdk = _reader_proxy_sdk(FakeEgressPolicy())
    ladder = FetchLadder()
    result = await ladder._from_reader_proxy(
        "https://defended.example/data", sdk=sdk, session_id=None,
        want="markdown", schema=None, authenticated=False,
    )
    assert result is not None
    assert "3.14.6" in (result.markdown or "")
    assert result.provenance.method == "reader_proxy"
    # It fetched the PROXY url wrapping the target, not the target directly.
    assert seen and "r.jina.ai" in seen[0] and "defended.example/data" in seen[0]


@pytest.mark.asyncio
async def test_reader_proxy_disabled_returns_none():
    from hydra_aci.data.fetch_ladder import FetchLadder

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            raise AssertionError("must not fetch when reader proxy is disabled")

    sdk = _reader_proxy_sdk(FakeEgressPolicy(), reader_proxy_enabled=False)
    ladder = FetchLadder()
    result = await ladder._from_reader_proxy(
        "https://x.example/", sdk=sdk, session_id=None,
        want="markdown", schema=None, authenticated=False,
    )
    assert result is None


@pytest.mark.asyncio
async def test_reader_proxy_only_serves_markdown_want():
    from hydra_aci.data.fetch_ladder import FetchLadder

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            raise AssertionError("must not fetch for a data-shaped want")

    sdk = _reader_proxy_sdk(FakeEgressPolicy())
    ladder = FetchLadder()
    result = await ladder._from_reader_proxy(
        "https://x.example/", sdk=sdk, session_id=None,
        want="data", schema=None, authenticated=False,
    )
    assert result is None


@pytest.mark.asyncio
async def test_reader_proxy_respects_robots_disallow():
    """Bypasses ANTI-BOT, not robots: a robots-disallowed target is not proxied,
    preserving the honest-refusal posture."""
    from hydra_aci.data.fetch_ladder import FetchLadder

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            raise AssertionError("must not proxy a robots-disallowed target")

    class DenyRobots:
        async def allowed(self, url):
            return False

    sdk = _reader_proxy_sdk(FakeEgressPolicy())
    ladder = FetchLadder()
    ladder._robots = DenyRobots()
    result = await ladder._from_reader_proxy(
        "https://noscrape.example/private", sdk=sdk, session_id=None,
        want="markdown", schema=None, authenticated=False,
    )
    assert result is None


@pytest.mark.asyncio
async def test_web_read_action_reads_any_url_via_fetch_ladder():
    """read_web_page (action web_read): the executor reads ANY url browserlessly
    via the fetch ladder and returns its markdown as evidence content -- so the
    agent can gather a second source without navigating the browser."""
    from types import SimpleNamespace
    from hydra_aci.action_executor import ActionExecutor
    from hydra_aci.data.fetch_ladder import FetchResult, Provenance

    class FakeLadder:
        async def fetch_document(self, url, *, sdk, authenticated=False):
            assert url == "https://en.wikipedia.org/wiki/Python_(programming_language)"
            return FetchResult(
                content_html=None,
                markdown="Python was first released in 1991 by Guido van Rossum.",
                links=[], metadata={},
                provenance=Provenance(method="static", source_url=url, fetched_at=0.0),
            )

    fake_sdk = SimpleNamespace(_get_fetch_ladder=lambda: FakeLadder())
    ex = ActionExecutor.__new__(ActionExecutor)
    ex.sdk = fake_sdk

    out = await ex._web_read({"url": "en.wikipedia.org/wiki/Python_(programming_language)"})
    assert out["success"] is True
    assert "1991" in out["content"]
    assert out["url"].startswith("https://")


@pytest.mark.asyncio
async def test_web_read_reports_failure_when_no_content():
    from types import SimpleNamespace
    from hydra_aci.action_executor import ActionExecutor

    class EmptyLadder:
        async def fetch_document(self, url, *, sdk, authenticated=False):
            return None  # robots-disallowed / blocked / unrenderable

    ex = ActionExecutor.__new__(ActionExecutor)
    ex.sdk = SimpleNamespace(_get_fetch_ladder=lambda: EmptyLadder())
    out = await ex._web_read({"url": "https://noscrape.example/x"})
    assert out["success"] is False
    assert "no readable content" in out["error"]


def test_static_data_query_greps_string_payload_by_token_overlap():
    """A STRING app_data payload (direct-fetch page markdown) must be searched
    grep-like: a natural-language query returns the best-matching LINES, not
    whole-blob-or-nothing. Regression for the C6 re-query loop (Kimi AND
    gemini-2.5-pro both looped because non-literal queries returned [])."""
    from hydra_aci.action_executor import ActionExecutor
    ex = ActionExecutor.__new__(ActionExecutor)
    md = ("Welcome to Python.\nDownload the latest: Python 3.14.6 published today.\n"
          "Docs and PyPI links follow.\nPython was first released in 1991.")
    meta = {"app_data": md}

    r1 = ex._static_data_query(meta, {"query": "latest version"})
    joined1 = " ".join(m["value"] for m in r1["matches"])
    assert "3.14.6" in joined1, f"expected the version line, got {r1['matches']!r}"
    # The matched excerpts also render as readable prose (a `content` string the
    # reasoner concludes from), not only a JSON array of match objects.
    assert isinstance(r1.get("content"), str) and "3.14.6" in r1["content"], (
        f"grep result must expose readable `content`, got {r1!r}"
    )

    r2 = ex._static_data_query(meta, {"query": "first release year"})
    joined2 = " ".join(m["value"] for m in r2["matches"])
    assert "1991" in joined2, f"expected the release-year line, got {r2['matches']!r}"

    # A query that matches nothing still returns a bounded head (never empty ->
    # never the re-query loop).
    r3 = ex._static_data_query(meta, {"query": "zzz nonexistent qqq"})
    assert isinstance(r3["matches"], list) and len(r3["matches"]) >= 1


def test_direct_fetch_query_returns_full_bounded_page_not_snippets():
    """A direct-fetch page read (``app_data_type == 'direct_fetch'``) whose whole
    content is bounded must return the FULL page for a query, not grep snippets.
    The tool's contract is 'read the full content'; returning focused snippets
    made the model re-filter the same fixed bytes with query variations and
    never conclude (the C4/C7/C8 live thrash -> max_steps/no_route). Returning
    the full page (as the empty-args / forced-read-only path already does) lets
    it read once and answer. Only an over-large page falls back to snippets."""
    from hydra_aci.action_executor import (
        ActionExecutor,
        _STATIC_QUERY_FULL_RETURN_MAX,
    )
    ex = ActionExecutor.__new__(ActionExecutor)
    md = ("Welcome to Python.\nDownload the latest: Python 3.14.6 published today.\n"
          "Docs and PyPI links follow.\nPython was first released in 1991.")

    # Bounded direct-fetch page + query -> FULL data (whole page), not snippets.
    df_meta = {"app_data": md, "app_data_type": "direct_fetch"}
    r = ex._static_data_query(df_meta, {"query": "latest stable version"})
    assert r["success"] is True
    assert "matches" not in r, f"direct-fetch small page must return full data, got {r!r}"
    assert r["data"] == md, "the full page content must be returned verbatim"

    # An over-large direct-fetch page still greps to focused snippets (prompt
    # economy); the repeated-read guard caps any residual re-filtering.
    big = md + ("\nfiller line irrelevant to the query." * (_STATIC_QUERY_FULL_RETURN_MAX // 30))
    assert len(big) > _STATIC_QUERY_FULL_RETURN_MAX
    r_big = ex._static_data_query(
        {"app_data": big, "app_data_type": "direct_fetch"},
        {"query": "latest stable version"},
    )
    assert "matches" in r_big and isinstance(r_big["matches"], list)
    assert any("3.14.6" in m["value"] for m in r_big["matches"])


def test_acquisition_tier_ladder_is_monotonic_by_method():
    """P3.9: the §2A.1a acquisition ladder is now an explicit, testable Tier
    mapped from the provenance method -- monotonic (cheap->expensive), so
    escalation only ever moves FORWARD, and an unknown method ranks as the
    most-expensive BROWSER tier (never mistaken for a cheaper rung)."""
    from hydra_aci.data.provenance import Tier, tier_for_method
    assert (
        tier_for_method("cache")
        < tier_for_method("api")
        < tier_for_method("static")
        < tier_for_method("reader_proxy")
        < tier_for_method("browser")
    )
    assert tier_for_method("replay") == tier_for_method("cache")  # both warm
    assert tier_for_method("something_unknown") == Tier.BROWSER    # conservative
    # the enum values themselves are strictly increasing in ladder order
    assert [Tier.CACHE, Tier.STRUCTURED, Tier.STATIC, Tier.PROXY, Tier.BROWSER] == sorted(
        [Tier.BROWSER, Tier.CACHE, Tier.PROXY, Tier.STRUCTURED, Tier.STATIC]
    )


# ---------------------------------------------------------------------------
# Binary documents (PDF/DOCX/XLSX) served by the static rung.
#
# `data/document_pipeline.convert_document()` is a real, tested parser that had
# NO caller anywhere in the package, so every PDF/DOCX/XLSX on the web was
# unreachable. Worse than unreachable for the OOXML pair: their content-types
# contain the substring "xml" (via "openxmlformats"), so
# `_is_structured_text_content_type` matched them and the zip bytes were served
# as decoded text -- mojibake returned as content rather than a decline.
# ---------------------------------------------------------------------------


def _make_pdf(text: str) -> bytes:
    stream = f"BT /F1 24 Tf 100 700 Td ({text}) Tj ET".encode("latin-1")
    return (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        + f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n%%EOF"
    )


def _make_docx(text: str) -> bytes:
    import io
    import zipfile

    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{ns}"><w:body><w:p><w:r><w:t>{text}</w:t>'
            "</w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def _document_sdk(body: bytes, content_type: str) -> SimpleNamespace:
    class FakeEgressPolicy:
        async def fetch(self, _method, url, **_kwargs):
            return EgressResponse(
                status_code=200,
                headers={"content-type": content_type},
                body=body,
                url=url,
            )

    return _no_network_sdk(FakeEgressPolicy())


async def _static(sdk: SimpleNamespace, url: str):
    from hydra_aci.data.fetch_ladder import FetchLadder

    return await FetchLadder()._from_static(
        url,
        sdk=sdk,
        session_id=None,
        want="markdown",
        schema=None,
        authenticated=False,
    )


@pytest.mark.asyncio
async def test_static_rung_serves_a_pdf_as_readable_text():
    sdk = _document_sdk(_make_pdf("Quarterly revenue rose"), "application/pdf")

    result = await _static(sdk, "https://example.com/report.pdf")

    assert result is not None, "a PDF was declined outright -- the parser has no caller"
    assert "Quarterly revenue rose" in (result.markdown or "")
    assert result.provenance.method == "static"
    assert result.metadata.get("document_backend") == "core_local"


@pytest.mark.asyncio
async def test_static_rung_does_not_serve_a_docx_as_mojibake():
    """The failure that is worse than declining: the OOXML content-type
    contains "xml", so the zip's raw bytes were decoded and returned as though
    they were the document's text."""
    sdk = _document_sdk(
        _make_docx("Signed by the treasurer"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )

    result = await _static(sdk, "https://example.com/minutes.docx")

    assert result is not None
    assert "Signed by the treasurer" in (result.markdown or "")
    assert "PK" not in (result.markdown or "")[:200], "raw zip bytes served as text"


@pytest.mark.asyncio
async def test_static_rung_still_declines_a_non_document_binary():
    """The document branch must not swallow everything non-HTML: an image has
    no text rung, so it still falls through to the browser."""
    sdk = _document_sdk(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "image/png")

    assert await _static(sdk, "https://example.com/logo.png") is None


def test_a_truncated_response_says_so():
    """The 2 MB cap is applied AFTER httpx has the whole body, and said nothing:
    arXiv 1706.03762 is 2,215,244 bytes, so it was already arriving cut and no
    caller could tell. A silent cut is how a partial document becomes a
    confident answer about a document nobody read all of."""
    full = EgressResponse(status_code=200, headers={}, body=b"abc", url="u")
    assert full.truncated is False

    cut = EgressResponse(status_code=200, headers={}, body=b"abc", url="u", truncated=True)
    assert cut.truncated is True


@pytest.mark.asyncio
async def test_a_truncated_document_is_served_but_flagged():
    """Partial text beats no text -- but the caller has to know it is partial."""
    import io
    import zlib

    filler = " ".join(f"word{i}" for i in range(4000)).encode()
    stream = zlib.compress(b"BT (Chapter one begins here) Tj ET " + filler)
    pdf = (
        b"%PDF-1.4\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\n"
        b"<< /Length 3 0 R /Filter /FlateDecode >>\nstream\n" + stream[: len(stream) // 2]
        + b"\nendstream\nendobj\n%%EOF"
    )
    del io

    from hydra_aci.data.fetch_ladder import FetchLadder

    response = EgressResponse(
        status_code=200,
        headers={"content-type": "application/pdf"},
        body=pdf,
        url="https://example.com/big.pdf",
        truncated=True,
    )
    result = FetchLadder()._document_result(response, "application/pdf")

    assert result is not None and "Chapter one begins here" in result.markdown
    assert result.metadata.get("truncated") is True


def _ladder_sdk_returning(fetch_result) -> HydraSDK:
    sdk = HydraSDK(config=HydraConfig(respect_robots=False))

    async def _fake(_url, **_kw):
        return fetch_result

    sdk._fetch_document_via_ladder = _fake  # type: ignore[method-assign]
    return sdk


def _document_fetch_result(markdown: str):
    from hydra_aci.data.fetch_ladder import FetchResult
    from hydra_aci.data.provenance import Provenance

    return FetchResult(
        content_html=None,
        markdown=markdown,
        links=[],
        metadata={"document_backend": "core_local", "page_count": 6},
        provenance=Provenance(
            method="static", source_url="u", fetched_at=0.0, status=200, engine="httpx"
        ),
    )


@pytest.mark.asyncio
async def test_a_default_format_scrape_of_a_document_does_not_need_a_browser():
    """MEASURED LIVE: `scrape(<pdf url>)` with DEFAULT formats raised
    BrowserNavigationError. The fast-path gate excludes "prose", which is in
    the defaults, so every document went to a browser -- and a browser cannot
    render a PDF to an AXTree, so the user-facing call simply crashed. For a
    binary document the browser is not a fallback at all, so prose is the
    document's own text."""
    sdk = _ladder_sdk_returning(_document_fetch_result("Form W-9 Request for Taxpayer"))

    out = await sdk._scrape_via_fetch_ladder(
        "https://example.com/f.pdf", {"markdown", "prose", "links", "metadata"}
    )

    assert out is not None, "a document still fell through to the browser"
    assert out["browser_launched"] is False
    assert "Form W-9" in out["prose"]


@pytest.mark.asyncio
async def test_prose_for_an_html_page_still_goes_to_the_renderer():
    """The relaxation must not cost real prose: an HTML page's prose comes from
    Head 2's AXTree renderer, which the ladder cannot produce."""
    from hydra_aci.data.fetch_ladder import FetchResult
    from hydra_aci.data.provenance import Provenance

    html_result = FetchResult(
        content_html="<html><body><p>hi</p></body></html>",
        markdown="hi",
        links=[],
        metadata={"title": "page"},
        provenance=Provenance(
            method="static", source_url="u", fetched_at=0.0, status=200, engine="httpx"
        ),
    )
    sdk = _ladder_sdk_returning(html_result)

    assert await sdk._scrape_via_fetch_ladder("https://example.com/", {"markdown", "prose"}) is None


@pytest.mark.asyncio
async def test_an_unreadable_extraction_is_declined_rather_than_served():
    """The serving boundary's own guard, independent of any one parser.

    MEASURED LIVE before the parser was fixed: three real PDFs came back as
    2,276 / 56,282 / 613,015 characters of mojibake and embedded JavaScript,
    every one of them presented as the document's content. Whatever a future
    format gap produces, unreadable output must escalate rather than be served
    as an answer -- a wrong answer is worse than a decline.
    """
    from hydra_aci.data.fetch_ladder import FetchLadder

    class Unreadable:
        markdown = "\x84\x8d\x9c\x9e\x81\x8f\x90\x84\x8d\x9c\x9e\x81\x8f\x90"
        text = markdown
        page_count = 1
        structure: dict = {}
        provenance = {"backend": "core_local"}

    ladder = FetchLadder()
    response = EgressResponse(
        status_code=200, headers={"content-type": "application/pdf"}, body=b"%PDF-1.4 x", url="u"
    )
    monkeyed = lambda *_a, **_k: Unreadable()  # noqa: E731
    import hydra_aci.data.fetch_ladder as module

    original = module.convert_document
    module.convert_document = monkeyed
    try:
        assert ladder._document_result(response, "application/pdf") is None
    finally:
        module.convert_document = original


@pytest.mark.asyncio
async def test_binary_bytes_are_never_served_as_structured_text():
    """The class behind the .docx mojibake, stated directly: the structured-text
    branch trusts a SUBSTRING of a header the server chose, so any binary body
    labelled ``application/xml`` (or json/rss/atom/text-plain) was decoded and
    served as content. The bytes decide, not the label."""
    sdk = _document_sdk(b"\x1f\x8b\x08\x00\x00\x00\x00\x00gzipped-not-text", "application/xml")

    assert await _static(sdk, "https://example.com/feed.xml") is None


@pytest.mark.asyncio
async def test_real_structured_text_is_still_served():
    """The guard must not cost the capability it protects."""
    sdk = _document_sdk(b'{"population": 8336817}', "application/json")

    result = await _static(sdk, "https://example.com/api/city")

    assert result is not None and "8336817" in (result.markdown or "")


@pytest.mark.asyncio
async def test_a_document_that_parses_to_nothing_is_not_served_as_empty_content():
    """An empty extraction is a failed read, not a successful empty page --
    serving it would strand the caller one rung short of the browser."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", "<w:document xmlns:w='x'><w:body/></w:document>")
    sdk = _document_sdk(buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")

    assert await _static(sdk, "https://example.com/blank.docx") is None
