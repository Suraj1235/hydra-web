"""A page with a page's worth of text is not a "still loading" shell.

``_looks_like_spa`` decides whether the static rung may serve a body or must
concede it to a browser. Six heuristics vote. FIVE of them are bounded -- (2b),
(3) and (4) each require ``visible < 400``, and (6) requires a low
visible/html RATIO plus a framework mount marker -- because an unbounded
"this looks like a shell" signal fires on real pages. Heuristic (5) alone
carries no bound at all, and on a large page both of its signals are close to
certain:

  * ``_has_loading_indicator`` matches ``class="loading"`` / ``class="loader"``
    anywhere -- including a CSS hook on <html> and a spinner inside a dropdown
    that is never shown.
  * ``_has_empty_data_container`` matches its markers as SUBSTRINGS, so an
    empty ``<i class="searchBarForm_arrowDown">`` icon glyph matches "row",
    and ``mainNavSubItem_icon`` matches "item".

MEASURED live by the chairman, fetching each body himself:

    page                          html         visible   rule 5 fires
    wine.com archived capture     3,174,473     47,428    YES  <-- 47k chars
    quotes.toscrape.com/scroll        2,671        165    yes  (a real shell)
    scrapethissite ajax-javascript   13,210        863    yes  (a real shell)
    books.toscrape.com               51,274      9,219    no
    en.wikipedia.org/wiki/Wine      755,160    216,781    no, but its empty-
                                                          container signal is
                                                          ALREADY True -- only
                                                          the absent spinner
                                                          saves it

So a 47,428-character page is discarded as "content that never arrived", and
the largest encyclopaedia page on the web is one stray ``class="loader"`` away
from the same fate. This is the ladder's own documented defect class inverted:
instead of accepting a failure page as content, the rung DISCARDS content as a
failure page -- and the caller sees only ``None``, which reads as "the site
had nothing".

THE BOUND, and why it is this number: ``_BROWSERLESS_RESCUE_MIN_CHARS`` (1200)
is this project's existing definition of "too thin to be the answer" -- the
orchestrator already uses it to decide a browserless read needs rescuing. A
loading shell is a page whose content never arrived; the two real shells this
heuristic was built for measure 165 and 863 visible chars LIVE, both under it.
No new constant, and no second definition of "thin".

⚠ THE DIRECTION OF ERROR MATTERS. Too low a ceiling would serve a genuine
shell as content (silent wrongness); too high merely sends a real page to the
browser (waste). The ceiling is set at the existing thin-page definition, which
sits 337 chars above the largest real shell measured and 46,000 below the page
being wrongly discarded.
"""

from __future__ import annotations

from hydra_aci.data.fetch_ladder import FetchLadder


def _ladder() -> FetchLadder:
    return FetchLadder.__new__(FetchLadder)


def _spinner_and_empty_container(body: str) -> str:
    """The exact shape measured on wine.com: a CSS `loading` hook on <html>, a
    never-shown dropdown spinner, and empty JS-mount containers."""
    return (
        '<html class="loading"><body>'
        '<div class="loader"></div>'
        '<ul class="filterMenu_list"></ul>'
        '<i class="searchBarForm_arrowDown"></i>'
        f"{body}"
        "</body></html>"
    )


def test_a_real_page_carrying_a_spinner_is_not_a_shell() -> None:
    """THE MEASURED CASE. 47,428 visible chars of wine catalogue were thrown
    away because the page also shipped a spinner and an empty dropdown."""
    catalogue = "".join(
        f"<p>Cabernet Sauvignon {i} from Napa Valley, rated {80 + i % 20} "
        f"points, ${20 + i}.99 a bottle. Add to Cart.</p>"
        for i in range(400)
    )

    assert _ladder()._looks_like_spa(_spinner_and_empty_container(catalogue)) is False


def test_an_ajax_shell_is_still_a_shell() -> None:
    """THE BOUND THAT MATTERS MOST -- scrapethissite's ajax page, the larger of
    the two real shells this heuristic exists for, measures 863 visible chars
    live and must keep failing."""
    shell = (
        '<html><body><div id="loading">Loading...</div>'
        '<table><tbody id="table-body"></tbody></table>'
        "<p>Oscar winning films: AJAX and Javascript</p>"
        "<p>" + ("a real navigation and footer take some room. " * 15) + "</p>"
        "</body></html>"
    )

    assert _ladder()._looks_like_spa(shell) is True


def test_a_bare_loading_shell_is_still_a_shell() -> None:
    """quotes.toscrape.com/scroll: 165 visible chars live."""
    shell = (
        '<html><body><div class="quotes"></div>'
        '<div class="loading">Loading...</div></body></html>'
    )

    assert _ladder()._looks_like_spa(shell) is True


def test_the_ceiling_is_the_projects_existing_thin_page_definition() -> None:
    """No second definition of "too thin to be an answer": the bound is the
    constant the orchestrator already uses to rescue a browserless read."""
    from hydra_aci.runtime.orchestrator import _BROWSERLESS_RESCUE_MIN_CHARS

    ladder = _ladder()
    just_under = _spinner_and_empty_container(
        "<p>" + "x " * ((_BROWSERLESS_RESCUE_MIN_CHARS - 200) // 2) + "</p>"
    )
    well_over = _spinner_and_empty_container(
        "<p>" + "word " * _BROWSERLESS_RESCUE_MIN_CHARS + "</p>"
    )

    assert ladder._looks_like_spa(just_under) is True
    assert ladder._looks_like_spa(well_over) is False
