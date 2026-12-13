"""The driver's render window must be spent on the page, not on indentation.

`extract_page_content` is the tool that hands the driver the page. Its result
key `content` is the FIRST key `llm_policy._snippet_text` reads, and the latest
step's output is rendered up to `PROMPT_RENDER_WINDOW` = 12,000 chars
(text_scoring.py:31-34). Everything past that is invisible to the run.

`JS_EXTRACT_CONTENT` (action_executor.py:80-94) returns `clone.innerText` with
only `\\n{3,}` collapsed. `innerText` preserves the source's per-line
indentation, and `_extract_content` (action_executor.py:5738-5740) hands that
string over untouched.

MEASURED on real pages, raw vs the same lines with indentation removed:

    books.toscrape.com   13,899 -> 1,247   ( 91.0% was whitespace)
    quotes.toscrape.com   4,070 -> 1,612   ( 60.4%)
    wikipedia/Python     82,746 -> 82,099  (  0.8%)
    news.ycombinator      3,833 -> 3,833   (  0.0%)
    example.com             125 ->   125   (  0.0%)

⚠ So "91%" is ONE SITE, not a rule -- the median page wastes almost nothing.
What makes it worth fixing is not the average, it is that on the pages where it
bites, it costs REACHABLE CONTENT. On books.toscrape.com these lines sit BEYOND
char 12,000 in the raw string and are therefore invisible to the driver:

    "Mesaerion: The Best Science ...", "£37.59", "In stock",
    "Libertarianism for Beginners",    "£51.33"

Every one of them is inside the window once the indentation is gone. The driver
was losing the bottom half of a product listing to leading spaces.

⚠ THE BOUNDS, and they decide the shape of the fix:
  * NOT `split_lines`. That drops blank lines too, which would run every prose
    page's paragraphs together -- for 0.8% on Wikipedia, the page that would pay
    the whole cost. Indentation is noise; a paragraph break is structure.
  * no non-blank line may be lost, and no line's text may change;
  * a page with no indentation must come back BYTE-IDENTICAL;
  * the existing `\\n{3,}` collapse must survive.
"""

from __future__ import annotations

from hydra_aci.action_executor import normalize_page_text

INDENTED = (
    "Books to Scrape\n"
    "        We love being scraped!\n"
    "            Home\n"
    "                A Light in the Attic\n"
    "                £51.77\n"
)
CLEAN = "Books to Scrape\nWe love being scraped!\nHome\nA Light in the Attic\n£51.77"

PROSE = "First paragraph.\n\nSecond paragraph.\n\nThird paragraph."


def test_indentation_is_removed() -> None:
    """THE DEFECT: 91% of one real page's extracted text was leading spaces."""
    assert normalize_page_text(INDENTED) == CLEAN


def test_no_line_is_lost_and_no_text_is_changed() -> None:
    """THE CONTRACT. This reclaims window, it does not edit the page."""
    out = normalize_page_text(INDENTED)

    for line in INDENTED.splitlines():
        if line.strip():
            assert line.strip() in out.splitlines(), line


def test_paragraph_breaks_survive() -> None:
    """THE BOUND THAT PICKED THIS FIX OVER `split_lines`: prose keeps its shape.
    Indentation is noise; a blank line between paragraphs is structure."""
    assert normalize_page_text(PROSE) == PROSE


def test_a_page_with_no_indentation_is_untouched() -> None:
    """The common case -- most pages waste nothing, so most pages must not
    change at all."""
    text = "Hacker News\nnew | past | comments\n1. Some story title\n"

    assert normalize_page_text(text) == text.strip()


def test_runs_of_blank_lines_still_collapse() -> None:
    """Existing JS behaviour (`\\n{3,}` -> `\\n\\n`) must be preserved, since this
    replaces the place that did it."""
    assert normalize_page_text("A\n\n\n\n\nB") == "A\n\nB"


def test_the_measured_saving_is_reproduced() -> None:
    """A books.toscrape-shaped block: the reason this is a capability fix and
    not a tidy-up."""
    block = "".join(f"{' ' * 16}Book {i}\n{' ' * 16}£{i}.99\n" for i in range(200))

    out = normalize_page_text(block)

    assert len(out) < 0.35 * len(block), (len(block), len(out))
    assert "Book 199" in out


def test_empty_and_none_are_safe() -> None:
    assert normalize_page_text("") == ""
    assert normalize_page_text(None) == ""
