"""A label the page truncated for layout must still reach the driver in full.

THE CEILING FOUND BY MEASURING THE LAST TWO UNITS. `JS_EXTRACT_CONTENT` reads
`innerText`. A UI that elides a label to fit ("A Light in the ...") keeps the
whole string in `title`/`aria-label`/`alt`, so the value IS on the page and is
invisible to every innerText-based path -- the page text, the quoting extractor
(item 53), and anything built on either.

MEASURED on https://books.toscrape.com/: the first book's anchor reads
"A Light in the ..." and its `title` attribute reads "A Light in the Attic".
This is why the item-53 benchmark topped out at hit=2 of 6 -- for that case the
answer was not merely hard to rank, it was ABSENT from the input. No amount of
window space or better scoring can reach it.

MEASURED ACROSS FIVE REAL PAGES, and the numbers decide the rule:

    page                 attr nodes   TRUNCATED & attr carries more   extra chars
    books.toscrape.com       40                 10                        549
    news.ycombinator.com     60                  0                          0
    wikipedia/Python      1,569                  0                          0
    quotes.toscrape.com       0                  0                          0
    example.com               0                  0                          0

Wikipedia is the whole argument for the shape of this: 1,569 attribute-bearing
nodes and NOT ONE truncation. "Fold in attributes" would bloat it enormously for
nothing. "Repair a truncation" costs it exactly zero. This repairs elisions; it
does not harvest attributes.

⚠ THE BOUNDS:
  * only when the visible text is actually ELIDED (ends "..." or "…");
  * only when the attribute is a strict CONTINUATION of what is visible -- an
    unrelated tooltip is not a repair, and a `title` saying something different
    from the label must never overwrite the label;
  * the repaired text replaces the elided text in place, so nothing is added
    twice and reading order is untouched;
  * a page with no truncation comes back BYTE-IDENTICAL.
"""

from __future__ import annotations

from hydra_aci.action_executor import repair_truncations

PAGE = "Books to Scrape\nA Light in the ...\n£51.77\nTipping the Velvet\n"


def test_the_full_label_replaces_the_elided_one() -> None:
    """THE DEFECT: "A Light in the Attic" was nowhere in the extracted text."""
    out = repair_truncations(
        PAGE, [{"visible": "A Light in the ...", "full": "A Light in the Attic"}]
    )

    assert "A Light in the Attic" in out
    assert "A Light in the ..." not in out


def test_the_rest_of_the_page_is_untouched() -> None:
    """This repairs one label; it must not rewrite the page around it."""
    out = repair_truncations(
        PAGE, [{"visible": "A Light in the ...", "full": "A Light in the Attic"}]
    )

    assert "Books to Scrape" in out
    assert "£51.77" in out
    assert "Tipping the Velvet" in out
    assert len(out.splitlines()) == len(PAGE.splitlines())


def test_a_page_with_no_truncation_is_byte_identical() -> None:
    """THE CONTROL that matters most: wikipedia has 1,569 attribute nodes and
    zero truncations, so it must not change by a single character."""
    assert repair_truncations(PAGE, []) == PAGE


def test_an_unrelated_tooltip_is_not_a_repair() -> None:
    """A `title` that says something DIFFERENT from the label is a tooltip, not
    the rest of the label. Overwriting the label with it would replace what the
    page shows with something it does not -- inventing text, which is exactly
    what item 53 was ruled against."""
    out = repair_truncations(
        PAGE,
        [{"visible": "A Light in the ...", "full": "Click here to buy this book now"}],
    )

    assert "Click here to buy" not in out
    assert "A Light in the ..." in out


def test_text_that_is_not_elided_is_not_replaced() -> None:
    """An attribute longer than a COMPLETE label is extra information, not a
    continuation -- e.g. alt text on an image whose caption is already whole."""
    out = repair_truncations(
        PAGE,
        [{"visible": "Tipping the Velvet", "full": "Tipping the Velvet by Sarah Waters"}],
    )

    assert "by Sarah Waters" not in out


def test_the_unicode_ellipsis_counts_too() -> None:
    """A UI may elide with the single character, not three dots."""
    out = repair_truncations(
        "Soumission\nThe Boys in the …\n",
        [{"visible": "The Boys in the …", "full": "The Boys in the Boat"}],
    )

    assert "The Boys in the Boat" in out


def test_a_repair_is_applied_once_not_per_occurrence() -> None:
    """Two rows can elide to the same visible string. Replacing every occurrence
    with one row's full title would put the wrong title on the other row."""
    text = "The Great ...\n£10\nThe Great ...\n£20\n"
    out = repair_truncations(
        text,
        [
            {"visible": "The Great ...", "full": "The Great Gatsby"},
            {"visible": "The Great ...", "full": "The Great Escape"},
        ],
    )

    assert "The Great Gatsby" in out
    assert "The Great Escape" in out


def test_malformed_pairs_are_ignored() -> None:
    """The JS side can only send what the DOM gives it."""
    assert repair_truncations(PAGE, [{}, {"visible": "x"}, None, "nope"]) == PAGE
    assert repair_truncations("", [{"visible": "a...", "full": "abc"}]) == ""
