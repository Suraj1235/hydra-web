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

from hydra_aci.core.documents.html import _HTMLToMarkdown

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
