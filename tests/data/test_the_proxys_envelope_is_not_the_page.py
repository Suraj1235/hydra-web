"""The rendering proxy's envelope is the proxy talking, not the page.

r.jina.ai wraps every render in its own header block:

    Title: serendipity
    URL Source: https://dictionary.cambridge.org/dictionary/english/serendipity
    Published Time: Mon, 29 Jun 2026 11:56:45 GMT

    Markdown Content:
    <the actual page>

`_from_reader_proxy` returned `markdown=text` -- the WHOLE thing -- so a third
party's metadata about the page was served as if it were the page.

MEASURED LIVE, the first three non-empty lines of `fetch_document(...).markdown`:

    reader_proxy  ['Title: serendipity',
                   'URL Source: https://dictionary.cambridge.org/...',
                   'Markdown Content:']
    static        ['#  [Quotes to Scrape ](...)', '[Login ](...)', '"The world
                   as we have created it..." by Albert Einstein ...']

So the same page read through two rungs comes back a different SHAPE, and only
one of them is the page. Every downstream consumer -- extraction, answer
derivation, the driver's own reading of a step's output -- sees the proxy's
header first.

THAT IS NOT COSMETIC. Measured end to end on R03, cold, both sides of an A/B:

    goal:   "India's total population for the most recent year"
    answer: "Published Time: Mon, 29 Jun 2026 11:56:45 GMT"    status=completed

A timestamp from the proxy's envelope, returned as the answer to a population
question, and reported as a completed run. Silent wrongness, which the vision
calls the worst outcome available.

⚠ THE BOUNDS:
  * the page content is preserved EXACTLY -- this removes the proxy's framing,
    never a line of the page;
  * the envelope is not discarded, it is LIFTED into `metadata`, where a title
    belongs and where it cannot be mistaken for content;
  * the boundary is the proxy's own `Markdown Content:` marker, the same
    constant `_proxy_returned_nothing` already treats as the envelope boundary
    -- one opinion about where the envelope ends, not a second;
  * a response with no marker is untouched, byte for byte;
  * a page whose own text says "Title:" AFTER the marker keeps it -- only the
    header region above the marker is the proxy's.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.data.fetch_ladder import FetchLadder

PAGE = (
    "serendipity noun [U] the fact of finding interesting or valuable things "
    "by chance.\n\nSee also [luck](https://dictionary.cambridge.org/x/luck).\n"
)
ENVELOPE_BODY = (
    "Title: serendipity\n\n"
    "URL Source: https://dictionary.cambridge.org/dictionary/english/serendipity\n\n"
    "Published Time: Mon, 29 Jun 2026 11:56:45 GMT\n\n"
    "Markdown Content:\n\n" + PAGE
)
NO_MARKER_BODY = "# Blocked Page\n\nThe latest value is 3.14.6 per the page.\n"


def _sdk(body: str) -> SimpleNamespace:
    class FakeEgress:
        async def fetch(self, method, url, **kwargs):
            from hydra_aci.egress import EgressResponse

            return EgressResponse(
                status_code=200,
                headers={"content-type": "text/plain"},
                body=body.encode("utf-8"),
                url=url,
            )

    return SimpleNamespace(
        config=HydraConfig(respect_robots=False), egress_policy=FakeEgress()
    )


async def _serve(body: str):
    return await FetchLadder()._from_reader_proxy(
        "https://dictionary.cambridge.org/dictionary/english/serendipity",
        sdk=_sdk(body),
        session_id=None,
        want="markdown",
        schema=None,
        authenticated=False,
    )


@pytest.mark.asyncio
async def test_the_envelope_is_not_served_as_content() -> None:
    """THE DEFECT: the proxy's own header block arrived as the page."""
    result = await _serve(ENVELOPE_BODY)
    md = result.markdown or ""

    assert "Published Time:" not in md, md[:200]
    assert "URL Source:" not in md, md[:200]
    assert not md.lstrip().startswith("Title:"), md[:200]


@pytest.mark.asyncio
async def test_the_page_itself_is_preserved_exactly() -> None:
    """THE BOUND THAT MATTERS MOST: this removes framing, never content.

    ⚠ SHARPENED, not relaxed. The first version asserted the markdown EQUALS the
    body, which encoded a belief that turned out to be wrong -- that the title
    was framing. It is not: it is the page's own heading, and dropping it lost
    `example.com`'s only statement of what it is. So the bound is now the one I
    actually meant: the body survives VERBATIM and the only thing added is that
    heading. Nothing of the page may be removed or rewritten."""
    result = await _serve(ENVELOPE_BODY)
    md = result.markdown or ""

    assert md.endswith(PAGE) or PAGE.strip() in md, md[:200]
    assert md.replace("# serendipity\n\n", "", 1).strip() == PAGE.strip()


@pytest.mark.asyncio
async def test_the_title_is_lifted_not_discarded() -> None:
    """A title is real information, so it is also kept in metadata."""
    result = await _serve(ENVELOPE_BODY)

    assert (result.metadata or {}).get("title") == "serendipity"


@pytest.mark.asyncio
async def test_the_title_stays_in_what_the_driver_READS() -> None:
    """⚠ A REGRESSION THIS FILE'S OWN FIRST VERSION SHIPPED.

    Stripping the envelope moved the title into `metadata` -- and
    `llm_policy._snippet_text` renders `content · text · extracted_data ·
    markdown · data · answer · value · result · details`. It does NOT render
    `metadata`. So the title stopped reaching the driver entirely.

    MEASURED A/B on the REAL https://example.com/, whose only occurrence of its
    own heading was the envelope's Title: line:

        before the strip   367 chars, "Example Domain" PRESENT
        after the strip    150 chars, "Example Domain" ABSENT

    The scaffolding (`URL Source:`, `Published Time:`, `Markdown Content:`) was
    the proxy talking. The TITLE is the page -- every other rung's markdown
    carries the page's own h1 -- so it belongs in the markdown, as a heading.
    """
    # VERBATIM from the real https://example.com/ proxy response: its body never
    # repeats the heading, so the envelope's Title: line was the ONLY place the
    # page said what it is.
    body = (
        "Title: Example Domain\n\n"
        "URL Source: https://example.com/\n\n"
        "Markdown Content:\n\n"
        "This domain is for use in documentation examples without needing "
        "permission. Avoid use in operations.\n\n"
        "[Learn more](https://iana.org/domains/example)\n"
    )
    md = (await _serve(body)).markdown or ""

    assert "Example Domain" in md, md[:160]
    assert md.lstrip().startswith("# Example Domain"), md[:160]
    # ...and the scaffolding is still gone.
    assert "URL Source:" not in md and "Published Time:" not in md


@pytest.mark.asyncio
async def test_a_title_the_page_already_states_is_not_repeated() -> None:
    """THE BOUND: most pages open with their own title. Prepending it again
    would put a duplicate heading on nearly every proxy-served page."""
    body = (
        "Title: Quotes to Scrape\n\nMarkdown Content:\n\n"
        "# Quotes to Scrape\n\nThe first quote is by Albert Einstein.\n"
    )
    md = (await _serve(body)).markdown or ""

    assert md.count("Quotes to Scrape") == 1, md[:200]


@pytest.mark.asyncio
async def test_a_response_with_no_marker_is_untouched() -> None:
    """The proxy does not always emit an envelope. When it does not, nothing
    about this rung may change."""
    result = await _serve(NO_MARKER_BODY)

    assert (result.markdown or "") == NO_MARKER_BODY


@pytest.mark.asyncio
async def test_the_pages_own_words_are_never_stripped() -> None:
    """Only the header region ABOVE the marker is the proxy's. A page that talks
    about titles keeps talking about them."""
    body = (
        "Title: Style guide\n\nMarkdown Content:\n\n"
        "Title: and URL Source: are header fields you must not emit.\n"
    )
    result = await _serve(body)

    assert "Title: and URL Source: are header fields" in (result.markdown or "")


@pytest.mark.asyncio
async def test_links_still_come_from_the_page() -> None:
    """The links this rung recovers must survive the strip."""
    result = await _serve(ENVELOPE_BODY)

    assert "https://dictionary.cambridge.org/x/luck" in (result.links or [])
