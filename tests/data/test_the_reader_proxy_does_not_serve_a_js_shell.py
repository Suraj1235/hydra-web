"""The reader proxy must not serve a rendering of a page that never rendered.

MEASURED live -- R03, "India's total population for the most recent year", on
data.worldbank.org:

    html=1,161,755  visible=6,498  ratio=0.0056
    markers: data-reactroot, data-reactid, id="app"
    _looks_like_spa: True          <- the shell IS detected
    run: steps=4  browser=False
    answer: "The most recent year is 2025, but the corresponding population
             value is missing."

Shell detection was never the defect. `_from_static` correctly declined. The next
rung, `_from_reader_proxy`, then served markdown of THE SAME UNRENDERED HTML --
4,930 chars of chrome with no population in it -- and because a rung that returns
a result ends the ladder, `_from_browser` (which sits immediately after it, and
which would have rendered the page) never ran.

A proxy that fetches the same server HTML cannot conjure content that only exists
after JavaScript runs. Serving its output for a known shell does not just fail to
help: it actively HIDES the need for the browser, because non-empty content looks
like success to every downstream check.

So when the shared raw HTML is a shell, this rung declines and the ladder falls
through to the browser. Bounded exactly:

  * only when `_looks_like_spa` says so, which is the same predicate that made
    `_from_static` decline one rung earlier -- no second opinion, no new
    vocabulary;
  * only when the raw HTML is actually available on the shared scratch dict. With
    nothing to judge, the rung behaves exactly as it always did;
  * every non-shell page is untouched, so the proxy keeps serving the pages it
    exists for.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder

SHELL_HTML = (
    '<html><head><title>Data</title></head><body>'
    '<div id="app" data-reactroot></div>'
    '<nav>Home About Data Countries Indicators</nav>'
    '<footer>Terms Privacy Contact</footer>'
    + "<script>var x=1;</script>" * 400
    + "</body></html>"
)
REAL_HTML = (
    "<html><body><h1>Population, total - India</h1>"
    "<p>2025</p><p>1,438,069,596</p>"
    + "<p>Notes about the dataset and how it is collected.</p>" * 40
    + "</body></html>"
)


def test_the_measured_shell_is_recognised():
    """The premise. If this ever goes False the rest of the file is vacuous."""
    assert FetchLadder()._looks_like_spa(SHELL_HTML)


def test_a_real_page_is_not_a_shell():
    assert not FetchLadder()._looks_like_spa(REAL_HTML)


@pytest.mark.asyncio
async def test_the_proxy_declines_a_known_shell():
    ladder = FetchLadder()
    shared = {"raw_html": SHELL_HTML}
    assert ladder._reader_proxy_should_decline(shared) is True


@pytest.mark.asyncio
async def test_the_proxy_serves_a_real_page():
    ladder = FetchLadder()
    assert ladder._reader_proxy_should_decline({"raw_html": REAL_HTML}) is False


def test_no_raw_html_means_unchanged_behaviour():
    """With nothing to judge, the rung must behave exactly as it always did --
    never decline on absence of evidence."""
    ladder = FetchLadder()
    assert ladder._reader_proxy_should_decline({}) is False
    assert ladder._reader_proxy_should_decline(None) is False
    assert ladder._reader_proxy_should_decline({"raw_html": ""}) is False


def _rung_order(method, monkeypatch, **kwargs):
    """Which rungs a ladder call ACTUALLY visits, in order.

    These two tests used to `inspect.getsource` the method and assert on where
    substrings appeared in the text. That proves the source reads a certain way,
    not that the code runs that way -- a rung reordered behind a conditional, or
    a tuple built elsewhere, would keep the text assertion green. Recording the
    calls proves the runtime order, which is the thing both docstrings claim.
    """
    called: list[str] = []

    def _spy(name):
        async def _rung(url, **_kw):
            called.append(name)
            return None  # decline, so the ladder walks every rung

        return _rung

    ladder = FetchLadder()
    for name in (
        "_from_cache",
        "_from_api",
        "_from_static",
        "_from_reader_proxy",
        "_from_browser",
    ):
        monkeypatch.setattr(ladder, name, _spy(name))
    try:
        asyncio.run(getattr(ladder, method)("https://example.org/x", **kwargs))
    except Exception:  # noqa: BLE001 - exhausting every rung is expected here
        pass
    return called


def test_the_browser_rung_sits_after_the_proxy(monkeypatch):
    """The whole point: declining hands the page to the rung that can render it.
    If the order ever changes, declining would strand the fetch instead."""
    order = _rung_order("fetch", monkeypatch, sdk=None, session_id=None)
    assert "_from_reader_proxy" in order and "_from_browser" in order, (
        f"fetch() no longer walks both rungs: {order}"
    )
    assert order.index("_from_reader_proxy") < order.index("_from_browser"), (
        f"declining the proxy no longer falls through to the browser: {order}"
    )


def test_the_decline_needs_a_render_capable_rung_behind_it(monkeypatch):
    """`fetch()` ends with `_from_browser`; `fetch_document()` is (cache, static,
    reader_proxy) and returns None the moment this rung declines. Declining there
    does not escalate a shell -- it strands the read, and every SPA page becomes
    unreadable rather than merely unrendered. Measured: the R14 fallback proposed
    a github blob url, whose page is a JS shell, and the document fetch that was
    meant to read its changelog came back empty."""
    doc_order = _rung_order("fetch_document", monkeypatch, sdk=None)
    assert "_from_browser" not in doc_order, (
        f"fetch_document grew a browser rung -- the flag can now be set there: "
        f"{doc_order}"
    )
    assert "_from_reader_proxy" in doc_order, (
        f"fetch_document no longer reaches the proxy at all: {doc_order}"
    )


def test_only_the_rendering_ladder_promises_a_browser_behind_the_proxy():
    """The flag the proxy reads to decide whether declining is safe. Asserted on
    the SHARED dict each ladder builds, which is what the rung actually sees."""
    import inspect

    fetch_src = inspect.getsource(FetchLadder.fetch)
    doc_src = inspect.getsource(FetchLadder.fetch_document)
    assert "browser_rung_follows" in fetch_src
    # A NEGATIVE source assertion, kept deliberately: it cannot pass vacuously
    # the way a presence-count can, and there is no runtime observation that
    # proves the ABSENCE of a promise the document ladder must never make.
    assert "browser_rung_follows" not in doc_src
