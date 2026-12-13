"""REG-READ33: ``scrape(formats=("metadata",))`` must not lose fields just
because the fetch ladder's static rung served the page instead of a browser.

Measured live at 665cb1e, real URLs, no browser:

    scrape("https://en.wikipedia.org/wiki/Python_(programming_language)",
           formats=("metadata",))
      browser_launched: False
      metadata keys: ['description', 'table_count', 'table_shapes', 'title']

    scrape("https://github.com/python/cpython", formats=("metadata",))
      browser_launched: False
      metadata keys: ['description', 'table_count', 'table_shapes', 'title']

Both pages DO carry the fields in their served HTML (``og:title``,
``og:image``, and -- on Wikipedia -- ``<link rel="canonical">``), and the
browser rung has always returned ``og_title``/``og_description``/
``canonical``/``language``.  So the static fast path (added by our own
structured-first wave) silently DROPPED fields the same call used to return,
and ``og:image`` was read by neither rung.

A caller must not be able to tell which rung served a scrape from the metadata
key set: that is a per-rung capability cliff, and a metadata read that comes
back short is silent wrongness.
"""

from __future__ import annotations

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.data.fetch_ladder import _HTMLToMarkdown, extract_page_metadata
from hydra_aci.sdk import HydraSDK

# The exact head shape both live acceptance URLs use (Wikipedia carries the
# canonical link; GitHub states its canonical URL as og:url only).
WIKI_LIKE_HTML = """
<html lang="en">
  <head>
    <title>Python (programming language) - Wikipedia</title>
    <meta property="og:image" content="https://upload.wikimedia.org/python-logo.png">
    <meta property="og:title" content="Python (programming language) - Wikipedia">
    <meta property="og:type" content="website">
    <link rel="canonical" href="https://en.wikipedia.org/wiki/Python_(programming_language)">
  </head>
  <body><p>Python is a high-level programming language.</p></body>
</html>
"""

GITHUB_LIKE_HTML = """
<html lang="en">
  <head>
    <title>GitHub - python/cpython: The Python programming language</title>
    <meta name="description" content="The Python programming language.">
    <meta property="og:image" content="https://opengraph.githubassets.com/abc/python/cpython" />
    <meta property="og:title" content="GitHub - python/cpython: The Python programming language" />
    <meta property="og:url" content="https://github.com/python/cpython" />
    <meta property="og:description" content="The Python programming language." />
  </head>
  <body>
    <h1>python/cpython</h1>
    <p>The Python programming language. Contribute to python/cpython development
       by creating an account on GitHub.</p>
    <p>CPython is the reference implementation of the Python programming
       language, written in C and Python.</p>
  </body>
</html>
"""

#: Every key the BROWSER rung's metadata JS has always returned.  The static
#: rung owes the caller at least these, plus og_image which neither read.
BROWSER_METADATA_KEYS = {
    "title", "description", "og_title", "og_description", "canonical", "language",
}


# --------------------------------------------------------------------------
# (a) the parser that already reads <meta name="description"> must read the
#     rest of the same head -- one producer, browserlessly
# --------------------------------------------------------------------------

def test_the_static_html_parser_reads_the_open_graph_set():
    parser = _HTMLToMarkdown(base_url="https://en.wikipedia.org/wiki/Python_(programming_language)")
    parser.feed(WIKI_LIKE_HTML)
    parser.close()

    meta = parser.page_metadata

    assert meta["og_title"] == "Python (programming language) - Wikipedia"
    assert meta["og_image"] == "https://upload.wikimedia.org/python-logo.png"
    assert meta["canonical"] == "https://en.wikipedia.org/wiki/Python_(programming_language)"
    assert meta["language"] == "en"


def test_og_url_stands_in_for_a_missing_canonical_link():
    """GitHub states its canonical URL ONLY as og:url -- returning "" there
    would report "this page declares no canonical URL", which is false."""
    meta = extract_page_metadata(GITHUB_LIKE_HTML, base_url="https://github.com/python/cpython")

    assert meta["canonical"] == "https://github.com/python/cpython"
    assert meta["og_title"] == "GitHub - python/cpython: The Python programming language"
    assert meta["og_image"] == "https://opengraph.githubassets.com/abc/python/cpython"


def test_a_relative_canonical_is_absolutised_like_every_other_link():
    meta = extract_page_metadata(
        '<html><head><link rel="canonical" href="/docs/intro"></head></html>',
        base_url="https://example.com/a/b?x=1",
    )

    assert meta["canonical"] == "https://example.com/docs/intro"


def test_a_page_with_no_open_graph_tags_still_reports_the_full_key_set():
    """Absent is "" -- the same shape the browser rung has always emitted --
    so a consumer never has to branch on which rung answered."""
    meta = extract_page_metadata("<html><head><title>Bare</title></head></html>",
                                 base_url="https://example.com/")

    assert BROWSER_METADATA_KEYS <= set(meta)
    assert meta["og_title"] == "" and meta["canonical"] == "" and meta["og_image"] == ""


def test_reading_the_head_does_not_change_the_markdown():
    """This parser is on the hot path of EVERY static fetch; the new capture
    must be strictly additive to what it renders."""
    parser = _HTMLToMarkdown(base_url="https://example.com/")
    parser.feed(WIKI_LIKE_HTML)
    parser.close()

    assert parser.markdown == "Python is a high-level programming language."


# --------------------------------------------------------------------------
# (b) the seam: scrape()'s fetch-ladder fast path must serve them
# --------------------------------------------------------------------------

def _ladder_sdk_serving(html: str, url: str) -> HydraSDK:
    """A real ``HydraSDK`` whose ladder call runs the REAL static rung over a
    fake egress response -- so both halves of the seam (the rung that builds
    metadata, and the scrape fast path that serves it) are under test."""
    from types import SimpleNamespace

    from hydra_aci.data.fetch_ladder import FetchLadder
    from hydra_aci.egress import EgressResponse

    class _FakeEgressPolicy:
        async def fetch(self, _method, target, **_kwargs):
            return EgressResponse(
                status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                body=html.encode("utf-8"),
                url=target,
            )

    fetch_sdk = SimpleNamespace(
        config=HydraConfig(respect_robots=False), egress_policy=_FakeEgressPolicy()
    )
    sdk = HydraSDK(config=HydraConfig(respect_robots=False))

    async def _fake(target, **_kw):
        return await FetchLadder()._from_static(
            target,
            sdk=fetch_sdk,
            session_id=None,
            want="markdown",
            schema=None,
            authenticated=False,
        )

    sdk._fetch_document_via_ladder = _fake  # type: ignore[method-assign]
    return sdk


@pytest.mark.asyncio
async def test_a_browserless_metadata_scrape_returns_the_open_graph_set():
    """REGRESSION: og_title and canonical were silently dropped, and og_image
    was read nowhere at all."""
    url = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    sdk = _ladder_sdk_serving(WIKI_LIKE_HTML, url)

    out = await sdk._scrape_via_fetch_ladder(url, {"metadata"})

    assert out is not None and out["browser_launched"] is False
    meta = out["metadata"]
    assert meta["og_title"] == "Python (programming language) - Wikipedia"
    assert meta["canonical"] == url
    assert meta["og_image"] == "https://upload.wikimedia.org/python-logo.png"


@pytest.mark.asyncio
async def test_the_static_rung_metadata_is_not_poorer_than_the_browsers():
    """The rung that served a page must not be visible in its key set."""
    url = "https://github.com/python/cpython"
    sdk = _ladder_sdk_serving(GITHUB_LIKE_HTML, url)

    out = await sdk._scrape_via_fetch_ladder(url, {"metadata"})

    assert out is not None
    missing = BROWSER_METADATA_KEYS - set(out["metadata"])
    assert not missing, f"static rung dropped browser-rung metadata fields: {sorted(missing)}"
    assert out["metadata"]["title"] == "GitHub - python/cpython: The Python programming language"
