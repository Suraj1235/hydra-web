"""A proxy render that adds nothing to the shell we already hold is not content.

THE FIFTH INSTANCE of the class this module's own docstring names: *a rung
accepting an upstream's report of its own failure as content, which ends the
ladder and starves the rung behind it.*

MEASURED LIVE TODAY on R03, `https://data.worldbank.org/indicator/SP.POP.TOTL`:

    html            = 1,158,592 chars
    shell visible   =     7,060 chars      <- what we ALREADY had, for free
    _looks_like_spa = True                 <- the shell IS detected
    fetch_document  = 4,220 chars of proxy markdown
    "India"         = ZERO occurrences     <- the answer is simply absent

`_from_static` correctly declined. `_from_reader_proxy` then fetched THE SAME
unrendered server HTML through the proxy and served a rendering of it -- and
because a rung that returns a result ends the ladder, the browser never ran.
The population figure the read existed to find is not in those 4,220 chars.

⚠ WHY THE OBVIOUS FIX WAS ALREADY REJECTED, AND THIS ONE IS DIFFERENT.
`_reader_proxy_should_decline` decides on the INPUT -- "the shell is a JS shell,
so stand aside" -- and is deliberately inert in production, because its premise
contradicts the rung's own docstring: the proxy DOES render JS, and declining
every static-declared shell would suppress a rung that returns real content on
every SPA it renders correctly. R03 shows the proxy sometimes fails to render,
not that it cannot.

So this judges the OUTPUT instead. The shell's own visible text is the floor the
proxy has to clear: if the proxy came back with no more than we already had
without it, it rendered nothing new, whatever the reason. A proxy that really
did render the SPA clears that floor easily -- which is exactly why this can be
live where the input check could not.

⚠ THE BOUNDS, and they must not move:
  * a SPA the proxy DOES render is still served -- this is the case the input
    check would have destroyed, and the whole reason it stayed inert;
  * a page that is not a shell at all is never touched;
  * absence of evidence is never a decline: with no shell HTML on the shared
    dict the rung behaves exactly as it always did;
  * the floor is the shell's VISIBLE text, not its HTML -- R03's HTML is 1.1MB
    of script, and comparing against that would decline everything.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.data.fetch_ladder import FetchLadder

# A shell with real chrome (nav/footer), exactly R03's shape: it is a JS shell
# AND it still has thousands of chars of visible text.
SHELL_HTML = (
    '<html><head><title>World Bank Open Data</title></head><body>'
    '<div id="app" data-reactroot></div>'
    "<nav>Home About Data Countries Indicators Datacatalog Microdata</nav>"
    + "<p>Browse the data catalog and explore indicators by country.</p>" * 90
    + "<footer>Terms Privacy Contact</footer>"
    + "<script>var x=1;</script>" * 400
    + "</body></html>"
)

REAL_HTML = (
    "<html><body><h1>Population, total - India</h1>"
    "<p>2025</p><p>1,438,069,596</p>"
    + "<p>Notes about the dataset and how it is collected.</p>" * 40
    + "</body></html>"
)


def _shell_visible_len() -> int:
    from hydra_aci.data.fetch_ladder import _HTMLToMarkdown

    parser = _HTMLToMarkdown(base_url="about:blank")
    parser.feed(SHELL_HTML)
    parser.close()
    return len(parser.visible_text)


def _proxy_body(chars: int) -> str:
    """A proxy response envelope carrying `chars` of rendered content."""
    return (
        "Title: World Bank Open Data\n\n"
        "URL Source: https://data.worldbank.org/indicator/SP.POP.TOTL\n\n"
        "Markdown Content:\n\n" + ("population data and notes. " * (chars // 26 + 1))
    )


# --- the predicate ---------------------------------------------------------


def test_a_render_no_bigger_than_the_shell_added_nothing() -> None:
    """THE DEFECT. R03's proportions: the proxy came back with LESS than the
    shell's own visible text."""
    ladder = FetchLadder()
    body = _proxy_body(_shell_visible_len() // 2)

    assert ladder._proxy_added_nothing(body, {"raw_html": SHELL_HTML}) is True


def test_a_render_that_cleared_the_floor_is_content() -> None:
    """THE BOUND THAT MATTERS MOST: the SPA the proxy really did render. This is
    the case the input-level check would have destroyed."""
    ladder = FetchLadder()
    body = _proxy_body(_shell_visible_len() * 4)

    assert ladder._proxy_added_nothing(body, {"raw_html": SHELL_HTML}) is False


def test_a_page_that_is_not_a_shell_is_never_declined() -> None:
    """Server-rendered pages are not this rung's problem."""
    ladder = FetchLadder()

    assert ladder._proxy_added_nothing(_proxy_body(10), {"raw_html": REAL_HTML}) is False


def test_absence_of_evidence_is_never_a_decline() -> None:
    """With no shell to compare against, behave exactly as before."""
    ladder = FetchLadder()
    body = _proxy_body(10)

    assert ladder._proxy_added_nothing(body, None) is False
    assert ladder._proxy_added_nothing(body, {}) is False
    assert ladder._proxy_added_nothing(body, {"raw_html": ""}) is False


def test_the_floor_is_visible_text_not_html() -> None:
    """R03's HTML is 1.1MB of script. Comparing against HTML length would
    decline every page the proxy has ever served."""
    ladder = FetchLadder()
    body = _proxy_body(_shell_visible_len() * 2)

    # The render clears the VISIBLE-text floor but is far short of the raw HTML.
    # Judging against HTML length would therefore decline it -- and would decline
    # every page this rung has ever served, R03's shell being 1.1MB of script.
    assert len(body) > _shell_visible_len(), "fixture no longer clears the floor"
    assert len(SHELL_HTML) > len(body), "fixture no longer reproduces the trap"
    assert ladder._proxy_added_nothing(body, {"raw_html": SHELL_HTML}) is False


# --- the rung ---------------------------------------------------------------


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


@pytest.mark.asyncio
async def test_the_rung_declines_a_render_that_added_nothing() -> None:
    """End to end: the rung must return None so the ladder can escalate."""
    body = _proxy_body(_shell_visible_len() // 2)

    result = await FetchLadder()._from_reader_proxy(
        "https://data.worldbank.org/indicator/SP.POP.TOTL",
        sdk=_sdk(body),
        session_id=None,
        want="markdown",
        schema=None,
        authenticated=False,
        _shared={"raw_html": SHELL_HTML},
    )

    assert result is None


@pytest.mark.asyncio
async def test_the_rung_still_serves_a_real_render() -> None:
    """The common path, through the same seam."""
    body = _proxy_body(_shell_visible_len() * 4)

    result = await FetchLadder()._from_reader_proxy(
        "https://data.worldbank.org/indicator/SP.POP.TOTL",
        sdk=_sdk(body),
        session_id=None,
        want="markdown",
        schema=None,
        authenticated=False,
        _shared={"raw_html": SHELL_HTML},
    )

    assert result is not None
    assert "population data" in (result.markdown or "")
