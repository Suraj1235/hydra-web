"""The proxy SAID the render was incomplete and the ladder served it anyway.

MEASURED live 2026-08-13 against the CURRENT ladder:

    url            https://quotes.toscrape.com/js/
    static rung    HTTP 200, 5,806 bytes of html, 254 visible chars
                   `_looks_like_spa` -> True, so `_from_static` correctly DECLINED
                   ...and the quote text the task needed IS in those 5,806 bytes
    reader proxy   HTTP 200, 526 chars, VERBATIM:

        Title: Quotes to Scrape

        URL Source: https://quotes.toscrape.com/js/

        Warning: This page maybe not yet fully loaded, consider explicitly specify a timeout.
        Warning: This is a cached snapshot of the original page, consider retry with caching opt-out.

        Markdown Content:
        # [Quotes to Scrape](https://quotes.toscrape.com/)

        [Login](https://quotes.toscrape.com/login)

        *   [Next ->](https://quotes.toscrape.com/js/page/2/)

        Quotes by: [GoodReads.com](https://www.goodreads.com/quotes)

        Made with ~ by [Zyte](https://www.zyte.com/)

The upstream is TELLING us, in its own envelope, that it did not finish
rendering. 256 chars of nav chrome follow the marker -- no quote, and every
downstream check sees non-empty content and calls it success.

FOURTH INSTANCE OF ONE CLASS in `fetch_ladder.py`, and it shares its OWNER with
the third:

    607901d    `_from_static` returned a 403 block page as content
    (existing) `_from_reader_proxy` served a rendering of an unrendered SPA shell
               (`_reader_proxy_should_decline`)
    (existing) `_from_reader_proxy` served the proxy's own EMPTY "I got nothing"
               envelope (`_proxy_returned_nothing`)
    (this)     `_from_reader_proxy` serves an envelope the proxy explicitly
               marked INCOMPLETE (`_proxy_declared_incomplete`)

`_proxy_returned_nothing` asks "is the body after the marker empty?" -- here it
is not, so that check says False and the shell is served. The new sibling asks
the question the envelope actually answers: "did the upstream declare this
render unfinished?"

SELECTIVITY, measured rather than assumed. Eight live URLs through r.jina.ai on
2026-08-13: the marker appeared on exactly ONE -- quotes.toscrape.com/js/, the
one whose content was missing -- and on none of quotes.toscrape.com/scroll,
books.toscrape.com, en.wikipedia.org/wiki/Python_(programming_language),
news.ycombinator.com, python.org/downloads, github.com/python/cpython or
developer.mozilla.org/en-US/docs/Web/HTTP/Status (1,064-188,977 body chars, zero
header warnings). So declining on it costs the common path nothing, which is why
the decline is unconditional -- exactly like `_proxy_returned_nothing`, and for
the same reason: an upstream reporting its own failure is not content.

Judged on the ENVELOPE (the header region ABOVE `Markdown Content:`), never on
the page text, so an article that happens to quote the phrase is still served.
The *other* warning on the same response -- "This is a cached snapshot" -- is
about STALENESS, not completeness, and is deliberately NOT disqualifying.
"""
from __future__ import annotations

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder

# VERBATIM from the live measurement above.
INCOMPLETE_BODY = (
    "Title: Quotes to Scrape\n\n"
    "URL Source: https://quotes.toscrape.com/js/\n\n"
    "Warning: This page maybe not yet fully loaded, consider explicitly specify a timeout.\n"
    "Warning: This is a cached snapshot of the original page, consider retry with "
    "caching opt-out.\n\n"
    "Markdown Content:\n"
    "# [Quotes to Scrape](https://quotes.toscrape.com/)\n\n"
    "[Login](https://quotes.toscrape.com/login)\n\n"
    "*   [Next →](https://quotes.toscrape.com/js/page/2/)\n\n"
    "Quotes by: [GoodReads.com](https://www.goodreads.com/quotes)\n\n"
    "Made with ❤ by [Zyte](https://www.zyte.com/)\n"
)

REAL_BODY = (
    "Title: Quotes to Scrape\n\n"
    "URL Source: https://quotes.toscrape.com/scroll\n\n"
    "Markdown Content:\n"
    "“The world as we have created it is a process of our thinking.” by "
    "Albert Einstein\n"
)


def test_the_declared_incomplete_render_is_detected():
    """THE REGRESSION -- the live body, verbatim."""
    assert FetchLadder._proxy_declared_incomplete(INCOMPLETE_BODY) is True


def test_the_existing_empty_envelope_check_does_not_catch_it():
    """Why a sibling was needed rather than a widened `_proxy_returned_nothing`:
    the body after the marker is NOT empty, so the existing owner says False.
    Pinning this keeps a future 'just fold them together' from being silently
    wrong."""
    assert FetchLadder._proxy_returned_nothing(INCOMPLETE_BODY) is False


def test_a_complete_render_is_content():
    """The common path must not move -- 7 of the 8 live URLs look like this."""
    assert FetchLadder._proxy_declared_incomplete(REAL_BODY) is False


def test_a_cached_snapshot_warning_alone_is_not_incompleteness():
    """Staleness is a different complaint. A response that ONLY warns about
    caching has still rendered the page, and declining it would throw away
    content over a warning that does not say the render is unfinished."""
    body = (
        "Title: x\n\nURL Source: https://example.org/x\n\n"
        "Warning: This is a cached snapshot of the original page, consider retry "
        "with caching opt-out.\n\n"
        "Markdown Content:\nThe whole article is right here and is useful.\n"
    )
    assert FetchLadder._proxy_declared_incomplete(body) is False


def test_the_phrase_inside_the_page_text_is_not_a_declaration():
    """Judged on the ENVELOPE. An article ABOUT incomplete renders -- or any page
    quoting jina's warning -- must still be served."""
    body = (
        "Title: Debugging r.jina.ai\n\nURL Source: https://blog.example/jina\n\n"
        "Markdown Content:\nWhen the proxy says 'This page maybe not yet fully "
        "loaded', raise the timeout. Here is how, at length.\n"
    )
    assert FetchLadder._proxy_declared_incomplete(body) is False


@pytest.mark.parametrize("body", ["", "   \n\n ", None])
def test_nothing_at_all_is_not_a_declaration(body):
    """`_proxy_returned_nothing` already owns the empty case; this check must not
    double-claim it, so its answer for an empty body is False."""
    assert FetchLadder._proxy_declared_incomplete(body) is False


def test_a_body_with_no_envelope_marker_is_left_alone():
    """A different proxy emits no envelope at all. Absence of evidence never
    declines."""
    assert FetchLadder._proxy_declared_incomplete(
        "Some plain markdown a different proxy returned.\n\nWith a second line."
    ) is False


@pytest.mark.asyncio
async def test_the_rung_declines_a_declared_incomplete_render():
    """END TO END at the rung: today this returns a 526-char FetchResult whose
    provenance says `reader_proxy` and whose markdown has no quote in it. It must
    return None so the ladder escalates to the rung that can actually render."""
    from types import SimpleNamespace

    from hydra_aci.config import HydraConfig
    from hydra_aci.egress import EgressResponse

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            return EgressResponse(
                status_code=200,
                headers={"content-type": "text/plain"},
                body=INCOMPLETE_BODY.encode("utf-8"),
                url=url,
            )

    sdk = SimpleNamespace(
        config=HydraConfig(respect_robots=False), egress_policy=FakeEgressPolicy()
    )
    result = await FetchLadder()._from_reader_proxy(
        "https://quotes.toscrape.com/js/", sdk=sdk, session_id=None,
        want="markdown", schema=None, authenticated=False,
    )
    assert result is None, (
        "an upstream-declared incomplete render was accepted as final content "
        f"({len(result.markdown or '') if result else 0} chars)"
    )


@pytest.mark.asyncio
async def test_the_rung_still_serves_a_complete_render():
    """The bound: the rung this exists to keep working keeps working."""
    from types import SimpleNamespace

    from hydra_aci.config import HydraConfig
    from hydra_aci.egress import EgressResponse

    class FakeEgressPolicy:
        async def fetch(self, method, url, **kwargs):
            return EgressResponse(
                status_code=200,
                headers={"content-type": "text/plain"},
                body=REAL_BODY.encode("utf-8"),
                url=url,
            )

    sdk = SimpleNamespace(
        config=HydraConfig(respect_robots=False), egress_policy=FakeEgressPolicy()
    )
    result = await FetchLadder()._from_reader_proxy(
        "https://quotes.toscrape.com/scroll", sdk=sdk, session_id=None,
        want="markdown", schema=None, authenticated=False,
    )
    assert result is not None
    assert "Albert Einstein" in (result.markdown or "")
