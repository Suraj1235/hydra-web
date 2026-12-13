"""A book title is not a pagination control.

FOUND LIVE, walking books.toscrape.com. `_next_page_url` matched its next-ish
words as SUBSTRINGS of an 80-character link LABEL, so the tile
`[Something More Than This](.../something-more-than-this_834/index.html)`
matched on "more" -- and because that product URL carries no page number, the
`number is None` escape accepted it. The harvest walked pages 1-9 of the
catalogue and then stepped sideways onto a book detail page, which of course
offers no next link, so the walk reported `pagination_complete: True` over 9
pages of a 50-page list: a truncated result set presented as a whole one, which
is the exact wrong-answer-that-looks-right this cluster exists to kill.

Two mechanisms, not two keywords:
  * a numbered list's next page is NUMBERED -- an unnumbered candidate is only
    a next page when the page we are on is unnumbered too;
  * `page-9.html` addresses page 9 as surely as `?page=9` does.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import _next_page_url, _page_number

CATALOGUE = "http://books.toscrape.com/catalogue/page-9.html"

# The real shape of that page: product tiles first, the pager last.
LIVE_PAGE_9 = """
[Something More Than This](http://books.toscrape.com/catalogue/something-more-than-this_834/index.html)
[Olio](http://books.toscrape.com/catalogue/olio_984/index.html)
[next](http://books.toscrape.com/catalogue/page-10.html)
"""


def test_page_number_reads_the_hyphenated_form_every_shop_uses():
    assert _page_number("http://books.toscrape.com/catalogue/page-9.html") == 9
    assert _page_number("https://blog.example.com/page_3/") == 3
    assert _page_number("https://api.example.com/items?page=4") == 4
    assert _page_number("https://example.com/page/5") == 5
    assert _page_number("https://example.com/homepage-3-reasons.html") is None, (
        "`homepage-3` is not page 3 -- the segment must BE the pager"
    )


def test_a_product_title_containing_more_is_not_the_next_page():
    assert _next_page_url(LIVE_PAGE_9, CATALOGUE) == (
        "http://books.toscrape.com/catalogue/page-10.html"
    )


def test_a_numbered_list_will_not_step_onto_an_unnumbered_page():
    """No real pager on the page at all: better to stop than to walk sideways
    onto a detail page and call the result a whole set."""
    only_tiles = (
        "[Read more about Olio](http://books.toscrape.com/catalogue/olio_984/index.html)"
    )
    assert _next_page_url(only_tiles, CATALOGUE) is None


def test_an_unnumbered_page_may_still_follow_an_unnumbered_next_link():
    """No regression for cursor-style pagers: when the page we are on carries no
    number, an unnumbered 'next' target is still the only candidate there is."""
    page = "[Next](https://blog.example.com/?after=abc123)"
    assert _next_page_url(page, "https://blog.example.com/") == (
        "https://blog.example.com/?after=abc123"
    )


def test_next_ish_words_match_as_words_and_not_as_substrings():
    """`nextdoor`/`moreover` are this repository's most-measured defect class."""
    page = (
        "[Moreover Holdings Nextdoor](https://shop.example.com/moreover-nextdoor)\n"
        "[Next](https://shop.example.com/?after=xyz)"
    )
    assert _next_page_url(page, "https://shop.example.com/") == (
        "https://shop.example.com/?after=xyz"
    )
