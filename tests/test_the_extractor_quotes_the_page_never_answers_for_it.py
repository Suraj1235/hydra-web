"""`query_semantic_data` must quote the page, never invent an answer for it.

THE 100 item 53. Council convened (1 fable + 2 opus, vision verbatim, file:line
verified by grep). All three seats independently ruled that the substring
matcher must go; the binding ruling is recorded in the commit message.

WHAT IT WAS. `JS_SEMANTIC_EXTRACT` matched an element when
`text.includes(target) || target.includes(text)` -- the second clause meaning
"this element's text is a fragment of the QUESTION" -- and then returned that
element's `nextElementSibling` as the value.

MEASURED TODAY, the real JS against real pages via Playwright:

    books.toscrape  "title of the first book on the page" -> "Not found"
    books.toscrape  "price of the first book"             -> "Not found"
    books.toscrape  "how many books are listed"           -> "Travel"    <- WRONG
    books.toscrape  "A Light in the Attic" (literal!)     -> "Not found"
    quotes.toscrape "author of the first quote"           -> "Not found"
    example.com     "the page heading"                    -> "Not found"
    wikipedia       "who created python"                  -> "[22]"      <- WRONG

    ACROSS SIX CASES ON FIVE REAL SITES: hit=0  miss=5  wrong=1.

"how many books are listed" -> "Travel" because "books" is a substring of the
QUERY, matching the nav link "Books", whose next sibling is the Travel category.

⚠ WHY THIS WAS WORSE THAN A BAD TOOL -- verified by grep, all five:
  * it is stamped `always_available` (heads/head4_schema.py:535), so it is in
    the menu on EVERY page and can never be cut;
  * a correction message names it as a remedy (runtime/orchestrator.py:7120);
  * `_semantic_extract` returned `success: True` with "Semantic extraction
    completed" even when every value was "Not found";
  * `TraceVerifier._semantic_data_found` (verifier.py:435-445) passes if ANY one
    value is a non-"not found" string, so {"how many books...": "Travel"} is
    stamped DETERMINISTIC EVIDENCE;
  * `_evidence_payload_text` serves `extracted_data` as the run's derived answer
    (runtime/orchestrator.py:2133).
So a stolen sibling string could be laundered into a verified final answer.
That is the silent wrongness the vision calls the worst outcome available.

WHAT IT IS NOW. The existing owner: `_search_text_payload`
(action_executor.py:3190), IDF-weighted, returning the page's OWN lines in
reading order. Quotes, never answers -- the driver is the semantic engine and
reads the quotes itself. No new mechanism is built.

⚠ THE BOUND THAT CARRIES THE HONESTY, and it is the whole design: a query the
page does not state OMITS ITS KEY. Not "Not found", not a bounded head of
unrelated lines. An empty `extracted_data` fails `_has_value`, so a miss becomes
STRUCTURALLY unable to be stamped as evidence or become the answer -- the
laundering chain is closed without touching the verifier.
"""

from __future__ import annotations

import asyncio

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.verifier import TraceVerifier

# Shaped like books.toscrape.com's extracted text.
PAGE_TEXT = """Books to Scrape
We love being scraped!
Home
All products
1000 results - showing 1 to 20.
A Light in the Attic
£51.77
In stock
Tipping the Velvet
£53.74
In stock
Soumission
£50.10
In stock
"""


class _Page:
    """Minimal page: `evaluate` returns the extracted text, as the real
    JS_EXTRACT_CONTENT does."""

    def __init__(self, text: str = PAGE_TEXT) -> None:
        self.text = text
        self.calls = 0

    async def evaluate(self, _js, *args):
        self.calls += 1
        return self.text


def _run(queries, page=None):
    page = page or _Page()
    executor = object.__new__(ActionExecutor)
    result = asyncio.run(executor._semantic_extract(page, {"queries": queries}))
    return result, page


def test_a_value_the_page_states_is_quoted_not_invented() -> None:
    """THE DEFECT: this returned "Not found" for a price printed on the page.

    The value-line reservation in `_search_text_payload` is what carries it: the
    line "£51.77" shares no word with the question that asks for it."""
    result, _ = _run(["price of the first book"])

    assert "51.77" in str(result["extracted_data"]), result["extracted_data"]


def test_a_number_the_page_states_is_quoted_not_computed() -> None:
    """"how many books are listed" returned "Travel" -- a category name stolen
    from a nav link's sibling. The page itself says 1000."""
    result, _ = _run(["how many books are listed"])
    blob = str(result["extracted_data"])

    assert "1000" in blob, blob
    assert "Travel" not in blob


def test_a_lexically_unhooked_line_is_a_KNOWN_LIMIT_not_a_wrong_answer() -> None:
    """⚠ MEASURED AND STATED, because a limit hidden is a limit that bites.

    "title of the first book on the page" does NOT return "A Light in the
    Attic": that line shares no word with the question, and unlike a price it
    carries no value TYPE for the reservation to force-keep. My own prediction
    that quoting would surface it was REFUTED on this fixture.

    What must hold is the thing that makes it safe anyway: whatever comes back
    is the page's own text, so the driver can see the title is not among it and
    reach for `extract_page_content`, which returns the whole page. Imprecision
    costs a step; the old matcher's confident "Travel" cost correctness.

    This test exists so the limit cannot be quietly forgotten -- if a later
    change DOES surface the title, delete it and say so."""
    result, _ = _run(["title of the first book on the page"])
    value = str(result["extracted_data"].get("title of the first book on the page", ""))

    for line in value.splitlines():
        if line.strip():
            assert line.strip() in PAGE_TEXT, line


def test_every_returned_value_is_verbatim_on_the_page() -> None:
    """THE CONTRACT. Quotes, never answers: nothing may come back that the page
    does not literally say. This is what makes a wrong answer impossible rather
    than unlikely."""
    result, _ = _run(
        ["price of the first book", "title of the first book on the page", "in stock"]
    )

    for value in result["extracted_data"].values():
        for line in str(value).splitlines():
            if line.strip():
                assert line.strip() in PAGE_TEXT, line


def test_a_query_the_page_does_not_state_omits_its_key() -> None:
    """THE BOUND THAT CARRIES THE HONESTY. Not a sentinel, and NOT the bounded
    head `_search_text_payload` returns to its other callers -- unlabelled head
    lines would be a fabricator in a better coat."""
    result, _ = _run(["the chief executive fax machine"])

    assert "the chief executive fax machine" not in result["extracted_data"]
    assert "Not found" not in str(result)


def test_a_total_miss_cannot_be_stamped_as_evidence() -> None:
    """The laundering chain, closed structurally. An empty container fails
    `_has_value`, so no verifier or answer-derivation change is needed."""
    result, _ = _run(["the chief executive fax machine"])

    assert result["extracted_data"] == {}
    assert TraceVerifier._semantic_data_found(result["extracted_data"]) is False


def test_a_total_miss_does_not_claim_success() -> None:
    """`success: True` with "Semantic extraction completed" and nothing found was
    a bare success claim carrying zero information."""
    result, _ = _run(["the chief executive fax machine"])

    assert result.get("success") is not True
    assert "fax" in str(result.get("details", "")).lower(), result.get("details")


def test_the_misses_are_named_where_the_driver_reads() -> None:
    """A partial answer must say which half is missing -- `details` is rendered
    by `_snippet_text`, so the driver can see it."""
    result, _ = _run(["price of the first book", "the chief executive fax machine"])

    assert "51.77" in str(result["extracted_data"])
    assert "fax" in str(result.get("details", "")).lower()


def test_page_reads_do_not_grow_with_the_query_count() -> None:
    """BOUND: unattended and at scale. N queries must not mean N page reads.

    Asserted as INDEPENDENCE rather than a fixed number: `page_text` evaluates
    twice (the text, then the elided-label repairs), and pinning the literal 1
    was pinning an implementation detail instead of the property that matters."""
    _, one = _run(["price of the first book"])
    _, five = _run(
        ["price of the first book", "title of the first book", "in stock",
         "add to basket", "how many books are listed"]
    )

    assert five.calls == one.calls, (one.calls, five.calls)


def test_the_payload_is_bounded() -> None:
    """BOUND: this lands in the driver's prompt window. A page dump here would
    evict the history that the run needs."""
    big = _Page("\n".join(f"line {i} with the word book in it" for i in range(5000)))
    result, _ = _run(["book"], page=big)

    assert len(str(result["extracted_data"])) < 4000


@pytest.mark.parametrize("queries", [[], None, ["   "]])
def test_no_queries_is_not_a_crash(queries) -> None:
    """The driver sends what it sends."""
    result, _ = _run(queries)

    assert result["extracted_data"] == {}
