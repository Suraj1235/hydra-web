"""One malformed href must not throw away a page the server served fine.

MEASURED:

    urljoin('https://ex.com/p/', '//[hostname]/x')  -> ValueError:
        'hostname' does not appear to be an IPv4 or IPv6 address
    urljoin('https://ex.com/p/', 'https://ex.com]/a') -> ValueError: Invalid IPv6 URL

`_HTMLToMarkdown` calls `urljoin` inside `handle_starttag` -- for `<a href>` and
for `<link rel=canonical>` -- so a single malformed href makes `parser.feed()`
raise. `_from_static` catches that and returns **None for the WHOLE PAGE**
(`fetch_ladder.py:1580-1584`), so the rung declines a document that arrived 200
and parsed correctly except for one link.

The consequence is worse than losing a link, because the caller then explains the
absence wrongly: `action_executor.py` reports the page as *"blocked,
robots-disallowed, or a JS-only page"*. That is a confident, specific and false
diagnosis about a page that was served in full -- the silent-wrongness shape the
vision calls the worst outcome available.

⚠ THE TRIGGER IS NARROW AND THAT IS WORTH KNOWING. `urljoin` only raises for a
bracket in the HOST component. Brackets in a path or query are completely safe:

    '?filter[type]=a'   -> fine        '/path/[id]/edit'  -> fine
    '//[hostname]/x'    -> RAISES      'https://ex.com]/a' -> RAISES

So this fires on an unrendered template placeholder in a host
(`https://[domain]/...`) or a stray `]` -- real, but not common. It is fixed
because the COST is total (the whole page, plus a wrong reason), not because the
trigger is frequent.

⚠ REFUTED while measuring, and recorded so nobody re-walks it: the same audit
claimed `extract_page_metadata`'s `_abs` escapes its guard. It does not --
measured, it returns its full key set on exactly this HTML.
"""

from __future__ import annotations

from hydra_aci.data.fetch_ladder import _HTMLToMarkdown, extract_page_metadata

BASE = "https://ex.com/p/"

#: A page that is entirely ordinary except for one unrendered template host.
PAGE_WITH_BAD_LINK = """<html><head><title>Real Page</title>
<link rel="canonical" href="/p"></head>
<body><h1>The Heading</h1>
<p>Content that was served fine.</p>
<a href="//[hostname]/x">a malformed link</a>
<a href="/real/page">a real link</a>
<p>More real content after it.</p></body></html>"""


def _markdown(html: str, base: str = BASE) -> str:
    parser = _HTMLToMarkdown(base_url=base)
    parser.feed(html)
    parser.close()
    return parser.markdown


def test_the_page_survives_one_malformed_link() -> None:
    """THE DEFECT: `feed` raised, and the whole document was discarded."""
    markdown = _markdown(PAGE_WITH_BAD_LINK)

    assert "The Heading" in markdown, markdown[:200]
    assert "More real content after it" in markdown, markdown[:200]


def test_the_good_links_on_that_page_still_resolve() -> None:
    """THE BOUND. Skipping the bad one must not cost the others -- a page whose
    links all vanished would be a quieter version of the same defect."""
    parser = _HTMLToMarkdown(base_url=BASE)
    parser.feed(PAGE_WITH_BAD_LINK)
    parser.close()

    assert "https://ex.com/real/page" in parser.links, parser.links


def test_the_malformed_link_is_not_emitted_as_if_it_resolved() -> None:
    """It could not be resolved, so it must not appear in the link set at all.
    Emitting the raw href would hand a caller a URL that is not a URL."""
    parser = _HTMLToMarkdown(base_url=BASE)
    parser.feed(PAGE_WITH_BAD_LINK)
    parser.close()

    assert not any("[hostname]" in link for link in parser.links), parser.links


def test_a_malformed_canonical_does_not_discard_the_page_either() -> None:
    """The other urljoin site: `<link rel=canonical>`."""
    html = (
        '<html><head><title>T</title><link rel="canonical" href="//[bad]/c"></head>'
        "<body><h1>Still Here</h1><p>body text</p></body></html>"
    )

    assert "Still Here" in _markdown(html)


def test_an_ordinary_page_is_completely_unchanged() -> None:
    """The common path must not move."""
    html = '<html><body><h1>H</h1><a href="/a">A</a><p>text</p></body></html>'
    parser = _HTMLToMarkdown(base_url=BASE)
    parser.feed(html)
    parser.close()

    assert "H" in parser.markdown
    assert "text" in parser.markdown
    assert "https://ex.com/a" in parser.links


def test_brackets_outside_the_host_were_never_the_problem() -> None:
    """Pinning the measured boundary: a query or path bracket is legal and must
    keep resolving, so the fix cannot be 'drop anything with a bracket'."""
    html = (
        '<html><body><a href="?filter[type]=a">q</a>'
        '<a href="/path/[id]/edit">p</a></body></html>'
    )
    parser = _HTMLToMarkdown(base_url=BASE)
    parser.feed(html)
    parser.close()

    assert any("filter[type]=a" in link for link in parser.links), parser.links
    assert any("/path/[id]/edit" in link for link in parser.links), parser.links


def test_page_metadata_was_never_the_defect() -> None:
    """The REFUTED half of the audit claim, pinned so it is not re-reported."""
    metadata = extract_page_metadata(PAGE_WITH_BAD_LINK, BASE)

    assert "canonical" in metadata
    assert "og_title" in metadata
