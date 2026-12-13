"""A read dropped every link on the page, so nothing could ever follow one.

`FetchLadder` parses a page's links into `FetchResult.links` -- 69 of them for
the Debian manual's table of contents, verified. `_web_read` then returns

    {"success", "details", "content", "url"}

and drops them. `grep -rn "\\.links" hydra_aci/runtime/orchestrator.py
hydra_aci/action_executor.py` returns NOTHING: the links are parsed and no code
downstream can ever act on one.

TWO INDEPENDENT INVESTIGATIONS LANDED HERE:

* the table-of-contents dead end -- a run resolves to an index page, reads it,
  finds no answer, re-proposes the same fetch and dies at ~4 of 26 steps on the
  repeated-read guard. Nine of twelve off-board tasks end exactly this way, and
  the refusal even tells the driver to "read a different URL" while naming none.
* the walled-mount rescue (17b03cd) -- now reads dictionary.cambridge.org's
  HOMEPAGE, which links straight to the word entry, and answers "the retrieved
  content does not provide the pronunciation, definition, or a sample sentence".

Both are one missing capability: follow a link from the page you just read.

THE FIX IS TO SHOW, NOT TO BUILD. The driver already has `read_web_page`; it
simply never sees a candidate. Surfacing the page's own same-site links, ranked
against what was asked for, lets it take the next hop with the tool it already
has -- no new tool, no descent engine, no crawl.

Bounded deliberately: same-site only (an off-site link is a different source,
which is the substitution defect 17b03cd just fixed), no mailto/js/fragment
noise, and a hard cap so a 69-link page cannot flood the prompt.
"""
from __future__ import annotations

from hydra_aci.action_executor import ActionExecutor

CAMBRIDGE = "https://dictionary.cambridge.org/"
LINKS = [
    "https://dictionary.cambridge.org/dictionary/english/serendipity",
    "https://dictionary.cambridge.org/dictionary/english/ubiquitous",
    "https://dictionary.cambridge.org/grammar/british-grammar/",
    "https://dictionary.cambridge.org/plus/",
    "mailto:help@cambridge.org",
    "javascript:void(0)",
    "https://dictionary.cambridge.org/#skip",
    "https://twitter.com/CambridgeWords",
    "https://www.facebook.com/CambridgeDictionary",
]


def _ranked(query: str, links=None, base: str = CAMBRIDGE):
    return ActionExecutor._goal_relevant_links(
        links if links is not None else LINKS, base, query
    )


def test_the_helper_exists():
    assert hasattr(ActionExecutor, "_goal_relevant_links"), (
        "a read still drops every link, so nothing can follow one"
    )


def test_the_link_matching_the_query_ranks_first():
    """THE REGRESSION -- the entry the goal asks for is right there."""
    out = _ranked("serendipity")
    assert out, "no links surfaced at all"
    assert "serendipity" in out[0], f"the matching entry did not rank first: {out[:3]}"


def test_a_different_query_reranks():
    """Ranking must follow the goal, not page order."""
    out = _ranked("ubiquitous")
    assert "ubiquitous" in out[0], out[:3]


def test_offsite_links_are_never_surfaced():
    """An off-site link is a different SOURCE -- the exact substitution defect
    17b03cd fixed. Following one silently would reintroduce it."""
    out = _ranked("serendipity")
    assert not any("twitter.com" in u or "facebook.com" in u for u in out)


def test_non_navigable_schemes_are_dropped():
    out = _ranked("serendipity")
    assert not any(u.startswith(("mailto:", "javascript:")) for u in out)


def test_a_bare_fragment_of_the_same_page_is_dropped():
    """`#skip` is the page you are already on -- following it is the re-read
    loop this exists to break."""
    out = _ranked("serendipity")
    assert not any(u.rstrip("/").endswith("#skip") for u in out)


def test_the_list_is_capped():
    many = [f"https://dictionary.cambridge.org/dictionary/english/w{i}" for i in range(200)]
    assert len(_ranked("w7", many)) <= 12


def test_no_links_is_not_an_error():
    assert _ranked("serendipity", []) == []


def test_a_query_free_read_still_surfaces_candidates():
    """A read with no query should still offer same-site hops rather than
    nothing -- the driver can then choose."""
    out = _ranked("")
    assert out, "a query-free read surfaced no candidates at all"
    assert all(u.startswith(CAMBRIDGE) for u in out)
