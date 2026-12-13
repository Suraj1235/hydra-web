"""The rescue read a site's front page and stopped, one link from the answer.

MEASURED live, with logging, on the WebVoyager serendipity task:

    browserless rescue: read https://dictionary.cambridge.org/ (29591 chars)
      after its browser mount was refused
    final-answer synthesis produced a grounded answer (191 chars from 3876
      evidence chars)
    answer: "The retrieved content does not provide the pronunciation,
             definition, or a sample sentence for the word 'serendipity'.
             It only shows links related to pronunciation and definitions
             in general."

Every part of that is correct behaviour. The browser was walled, the rescue read
the site the goal NAMED rather than substituting another, synthesis grounded its
answer in what was actually retrieved, and it refused to invent the entry. The
only problem is that the front page is not where the word lives -- and the page
it read contains a link straight to it.

The rescue is a TERMINAL: it composes a result and returns, so there is no
further agent step in which to follow that link. It also composes its own dict,
so it bypasses the link surfacing added to `_web_read` in 27c80f6.

ONE HOP, on a precise condition: when a goal term is present in a same-site
link's URL and absent from the page just read, that link is where the answer is.
Both halves matter -- the absence is what makes the hop necessary, the presence
is what makes it a good guess. A page that already contains the term is not
hopped from, so an ordinary successful rescue is untouched.

Bounded to a single hop deliberately. This is a recovery path for a walled
mount, not a crawler; if one hop does not find it, an honest "not on this page"
is the right answer and remains what the caller gets.
"""
from __future__ import annotations

import asyncio

from hydra_aci.runtime import orchestrator as orch

ROOT = "https://dictionary.cambridge.org/"
ENTRY = "https://dictionary.cambridge.org/dictionary/english/serendipity"
GOAL = "Find the pronunciation, definition, and a sample sentence for 'serendipity'."

FRONT_PAGE = ("Cambridge Dictionary. Meanings and definitions of words. " * 40)
ENTRY_PAGE = (
    "serendipity noun UK /ˌser.ənˈdɪp.ə.ti/ the fact of finding interesting or "
    "valuable things by chance. " * 30
)


class _Ladder:
    def __init__(self, pages):
        self.pages = pages
        self.asked: list = []

    async def fetch_document(self, url, sdk=None, authenticated=False, **kw):
        self.asked.append(url)
        markdown, links = self.pages.get(url, ("", []))
        return type("R", (), {"markdown": markdown, "links": links})()


class _SDK:
    def __init__(self, pages):
        self.ladder = _Ladder(pages)

    def _get_fetch_ladder(self):
        return self.ladder


PAGES = {
    ROOT: (FRONT_PAGE, [ENTRY, "https://dictionary.cambridge.org/grammar/"]),
    ENTRY: (ENTRY_PAGE, []),
}


def _rescue(pages=None, goal=GOAL, url=ROOT):
    sdk = _SDK(pages if pages is not None else PAGES)
    got = asyncio.run(orch._browserless_read_of_same_site(sdk, url, goal=goal))
    return sdk, got


def test_it_hops_to_the_link_carrying_the_goal_term():
    """THE REGRESSION -- the entry is one link from the page it read."""
    sdk, got = _rescue()
    assert got is not None
    assert got["args"]["url"] == ENTRY, (
        f"stopped on the front page instead of hopping: {got['args']['url']}"
    )
    assert "finding interesting or valuable things by chance" in got["content"]
    assert sdk.ladder.asked == [ROOT, ENTRY], sdk.ladder.asked


def test_a_page_that_already_has_the_term_is_not_hopped_from():
    """The absence of the term is what makes the hop necessary. A successful
    ordinary rescue must be left exactly as it was."""
    pages = {ROOT: (ENTRY_PAGE, [ENTRY])}
    sdk, got = _rescue(pages)
    assert got["args"]["url"] == ROOT
    assert sdk.ladder.asked == [ROOT]


def test_no_matching_link_means_no_hop():
    """A guess is only worth making when a link actually carries the term."""
    pages = {ROOT: (FRONT_PAGE, ["https://dictionary.cambridge.org/grammar/"])}
    sdk, got = _rescue(pages)
    assert got["args"]["url"] == ROOT
    assert sdk.ladder.asked == [ROOT]


def test_the_hop_is_bounded_to_one():
    """A recovery path, not a crawler."""
    deep = "https://dictionary.cambridge.org/dictionary/english/serendipity/more"
    pages = {
        ROOT: (FRONT_PAGE, [ENTRY]),
        ENTRY: (FRONT_PAGE, [deep]),   # still lacks the term, still links onward
        deep: (ENTRY_PAGE, []),
    }
    sdk, got = _rescue(pages)
    assert sdk.ladder.asked == [ROOT, ENTRY], (
        f"took more than one hop: {sdk.ladder.asked}"
    )
    assert got is not None


def test_a_hop_that_returns_nothing_keeps_the_first_page():
    """A failed hop must never lose the content already in hand."""
    pages = {ROOT: (FRONT_PAGE, [ENTRY]), ENTRY: ("", [])}
    _, got = _rescue(pages)
    assert got is not None
    assert got["args"]["url"] == ROOT
    assert got["content"].startswith("Cambridge Dictionary")


def test_no_goal_means_the_old_behaviour():
    """The helper is called from a path that may not carry a goal."""
    sdk, got = _rescue(goal="")
    assert got["args"]["url"] == ROOT
    assert sdk.ladder.asked == [ROOT]
