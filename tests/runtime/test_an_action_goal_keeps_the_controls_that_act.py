"""A goal phrased in the user's words gets a menu of links and cannot act.

`filter_tools_by_relevance` ranks tools by goal-term overlap and cuts to 20. When
the goal shares NO term with any control every relevance is 0.0, the sort is
stable, and the tie-break becomes CATALOG ORDER -- which on a real page is
dominated by navigation links.

MEASURED on a catalog shaped like a real one (24 distinct link-role controls plus
2 button-role controls):

    catalog 26  shown 20  buttons kept: []

Both interactive controls evicted by links. The goals that did it are the ones a
person actually writes:

    'Click Compress PDF and download the compressed file' -> found at position 1
    'Shrink this PDF and save the smaller file'           -> found at position 1
    'Make this document smaller'                          -> DROPPED
    'Reduce the file size of my document'                 -> DROPPED

The first two share a literal token with the control ("compress", "PDF"). The
last two are the same task in the user's words, and the one tool that performs it
never reaches the driver. That is the vision's own case: any AI reaching any part
of the real web, for anything needed in the real world -- real goals are phrased
in human terms, not in the site's button labels.

⚠ THE DISCRIMINATOR WAS MEASURED ON REAL PAGES BEFORE IT WAS USED, because the
obvious one does not work. `meta.action` does NOT separate navigation from
action: a real mount compiles links as `click`, not `navigate` --

    bbc.com/news            121 tools: 92 action=click, 23 api_call, 1 navigate
    (so `_ACTUATOR_ACTIONS`, which contains "click", cannot tell them apart)

`meta.role` does:

    bbc.com/news            clicks_by_role={'link': 82, 'button': 10}
    ilovepdf.com/compress   clicks_by_role={'link': 7,  'button': 1}

⚠ AND THIS IS A TIE-BREAK, NOT A RE-RANKING. It orders tools that scored EQUALLY;
it never lifts a button above a link the goal actually named. Three lexical
scoring changes have been measured worse in this repo, and a rule that can move
a matched tool would be the fourth.
"""

from __future__ import annotations

from hydra_aci.runtime.planner import filter_tools_by_relevance

_LINK_WORDS = (
    "news", "sport", "health", "culture", "travel", "earth", "video", "live",
    "world", "uk", "business", "tech", "science", "arts", "weather", "sounds",
    "iplayer", "bitesize", "food", "music", "reels", "worklife", "future", "more",
)


def _link(word: str) -> dict:
    return {
        "name": f"click_{word}",
        "description": f"Click the {word} link",
        "meta": {"action": "click", "role": "link"},
    }


def _button(name: str, description: str) -> dict:
    return {
        "name": name,
        "description": description,
        "meta": {"action": "click", "role": "button"},
    }


_LINKS = [_link(w) for w in _LINK_WORDS]
_BUTTONS = [
    _button("click_compress_pdf", "Click the Compress PDF button"),
    _button("click_select_files", "Click Select PDF files"),
]


def _shown(tools, goal: str) -> list[str]:
    return [t.get("name") for t in filter_tools_by_relevance(tools, goal)]


def test_a_goal_in_the_users_words_still_sees_the_controls() -> None:
    """THE DEFECT: 26 tools in, 20 shown, both buttons evicted by links."""
    names = _shown(_LINKS + _BUTTONS, "Make this document smaller")

    assert "click_compress_pdf" in names, names[:8]
    assert "click_select_files" in names, names[:8]


def test_the_same_holds_for_another_paraphrase() -> None:
    names = _shown(_LINKS + _BUTTONS, "Reduce the file size of my document")

    assert "click_compress_pdf" in names, names[:8]


def test_a_named_control_still_outranks_every_link() -> None:
    """THE BOUND THAT MATTERS MOST. This is a tie-break among EQUAL relevance and
    must never disturb a goal that actually named its control.

    ⚠ MY FIRST VERSION ASSERTED `names[0] == "click_compress_pdf"` AND THAT WAS
    TOO STRICT: `click_select_files` legitimately outranks it for this goal,
    because the goal says "download the FILE". Both buttons already sort above
    every link, which is the contract that actually matters."""
    names = _shown(_LINKS + _BUTTONS, "Click Compress PDF and download the file")

    assert "click_compress_pdf" in names
    first_link = next(i for i, n in enumerate(names) if n.startswith("click_news"))
    assert names.index("click_compress_pdf") < first_link, names[:5]


def test_a_named_LINK_still_ranks_first() -> None:
    """The other direction, and the one a role preference could break: when the
    goal names a LINK, that link must still win over any button."""
    names = _shown(_LINKS + _BUTTONS, "Open the weather section")

    assert names[0] == "click_weather", names[:5]


def test_a_catalog_of_only_links_is_unchanged() -> None:
    """Most pages are link-heavy and must render exactly as before."""
    before = _shown(_LINKS, "Make this document smaller")
    assert before == [t["name"] for t in _LINKS][: len(before)]


def test_the_limit_is_still_respected() -> None:
    names = _shown(_LINKS + _BUTTONS, "Make this document smaller")

    assert len(names) <= 20, len(names)


def test_a_tool_without_role_metadata_is_not_penalised() -> None:
    """A catalog whose tools carry no role (MCP tools, legacy dicts) must not be
    reordered by a signal it does not have."""
    plain = [{"name": f"tool_{i}", "description": f"Does thing {i}"} for i in range(25)]

    names = _shown(plain, "Make this document smaller")

    assert names == [t["name"] for t in plain][: len(names)]
