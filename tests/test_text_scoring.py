"""WS2: unit tests for the consolidated text-scoring leaf module.

Covers the shared IDF ranking, the canonical stopwords, value-seeking goal
detection, typed value-type classification, and verbatim typed value-line
retention (the needle-survives-truncation guarantee).
"""
from __future__ import annotations

import pytest

from hydra_aci import text_scoring as ts


def test_rank_lines_idf_weights_ubiquitous_tokens_low():
    """A goal token on almost every line must carry ~0 weight so the one
    distinctive answer line is not crowded out (the C6 raw-count failure)."""
    flood = [f"python programming language link {i}" for i in range(50)]
    answer = "the latest stable release is version 3.13.6 today"
    lines = flood[:25] + [answer] + flood[25:]
    tokens = ts.tokenize_goal("what is the latest stable python version release")
    scored = ts.rank_lines(lines, tokens)
    assert scored, "expected some scored lines"
    top_line = scored[0][2]
    assert "3.13.6" in top_line, f"ubiquitous 'python' crowded out the answer: {top_line!r}"


def test_tokenize_goal_drops_stopwords_and_short_tokens():
    tokens = ts.tokenize_goal("What is the price of it?")
    assert "price" in tokens
    # stopwords + short tokens dropped
    assert "the" not in tokens and "is" not in tokens and "of" not in tokens


def test_goal_seeks_a_value_markers_and_question():
    assert ts.goal_seeks_a_value("what is the price?")
    assert ts.goal_seeks_a_value("how many episodes are there")
    assert ts.goal_seeks_a_value("find the release date")
    assert not ts.goal_seeks_a_value("log in and add the item to the cart")


@pytest.mark.parametrize(
    "goal, expected",
    [
        ("what version is it", ["version"]),
        ("how much does it cost", ["price"]),
        ("what year was it released", ["date"]),   # 'year' + 'released'
        ("how many episodes", ["count"]),
        ("log in and check out", []),
        ("latest stable version released when", ["version", "date"]),
    ],
)
def test_goal_value_types_classification(goal, expected):
    assert ts.goal_value_types(goal) == expected


def test_force_retain_price_line_verbatim():
    """A price line with ZERO lexical overlap with the goal must still be
    retained, and returned EXACTLY (verbatim) so digit-substring grounding
    matches it."""
    lines = [
        "Home About Contact",
        "Item SKU-42: $19.99",
        "Shipping information and returns",
    ]
    got = ts.retain_value_line(lines, "what is the price")
    assert got is not None
    idx, line = got
    assert line == "Item SKU-42: $19.99"  # verbatim, unmodified


def test_force_retain_date_and_version_types_independently():
    lines = [
        "some intro text",
        "First appeared 20 February 1991 ; 35 years ago",
        "current release is version 3.13.6",
    ]
    date_hit = ts.retain_value_line(lines, "what year did it first appear")
    assert date_hit is not None and "1991" in date_hit[1]

    version_hit = ts.retain_value_line(lines, "what is the latest version")
    assert version_hit is not None and "3.13.6" in version_hit[1]


def test_retain_returns_none_for_non_value_goal():
    lines = ["Item SKU-42: $19.99", "release 3.13.6"]
    assert ts.retain_value_line(lines, "log in and add to cart") is None


def test_prompt_render_window_is_single_source():
    # Guard the constant against silent drift from llm_policy's render cap.
    assert ts.PROMPT_RENDER_WINDOW == 12000


# ---------------------------------------------------------------------------
# C6: a multi-fact goal must retain one line PER implied value type
# ---------------------------------------------------------------------------

_WIKI_INFOBOX = [
    "Python (programming language)",
    "Paradigm  Multi-paradigm: object-oriented, procedural, functional",
    "Designed by  Guido van Rossum",
    "Developer  Python Software Foundation",
    "First appeared  20 February 1991 ; 35 years ago",
    "Stable release  3.13.5 / 11 June 2025",
    "Typing discipline  duck, dynamic, gradual",
    "OS  Tier 1: 64-bit Linux, macOS; 64-bit and 32-bit Windows 10+",
    "License  Python Software Foundation License",
    "Filename extensions  .py, .pyw, .pyz",
]

_C6_GOAL = (
    "Cross-reference two sources: (a) python.org's currently listed latest stable "
    "Python version, and (b) Wikipedia's Python (programming language) article's "
    "stated first-release year. State both facts."
)


def test_goal_implying_two_value_types_reports_both():
    """C6 needs BOTH a version and a date. goal_value_types must report both, or the
    retention below can only ever keep one of the two required facts."""
    import hydra_aci.text_scoring as ts

    types = ts.goal_value_types(_C6_GOAL)
    assert "version" in types and "date" in types, types


def test_retains_one_line_per_implied_type_not_just_the_first(_=None):
    """Live C6 root cause (the roadmap predicted this would bite the moment the
    Wikipedia read was fixed -- it now does).

    retain_value_line returns on the FIRST matching type, and types are tried in
    priority order version -> price -> date -> count. Every language article carries
    a "Stable release" line, so the version scan completes over the whole document
    before `date` is ever tried, and the "First appeared ... 1991" line can NEVER be
    retained. Verified live: the proactive Wikipedia read genuinely retrieves 1991
    (it appears at results[N].content), yet the ranked/retained extract handed to the
    model kept only the version line, so the answer could not state both facts.

    A multi-fact goal must retain one line PER implied type."""
    import hydra_aci.text_scoring as ts

    kept = ts.retain_value_lines(_WIKI_INFOBOX, _C6_GOAL)
    kept_text = " | ".join(line for _idx, line in kept)
    assert "1991" in kept_text, (
        f"the date line was dropped -- only the version type was honoured: {kept_text!r}"
    )
    assert "3.13.5" in kept_text, f"the version line was dropped: {kept_text!r}"


def test_retain_value_lines_returns_empty_for_a_non_value_goal():
    import hydra_aci.text_scoring as ts

    assert ts.retain_value_lines(_WIKI_INFOBOX, "log in and add to cart") == []
