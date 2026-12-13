"""The anti-loop nudge fired on correct multi-source reading and derailed it.

`llm_policy` watches the last three steps and, when all three are read-only,
appends:

    "your last steps only READ the page without acting ... take an ACTION
     (click/type/navigate/select) that makes progress toward the goal --
     do NOT read the same page again."

Its own comment states the intent: break "the exact direct_fetch_data{query:...}
/ read_web_page re-read loop", and reasons it is safe because "a normal
single-page read goal never reaches" three consecutive reads.

A MULTI-SOURCE goal does. R01 -- "the latest stable versions of Python, Node.js
and Go, each from that project's own website" -- reads three DIFFERENT pages,
which is not a loop, it is the task. The nudge sees three reads, concludes the
driver is stuck, and instructs it to click and navigate instead. MEASURED over
eight live runs, the correlation is exact:

    browser=True   steps  9,  9,  9, 11    FAIL  every time
    browser=False  steps 15, 18, 18, 22    PASS  every time

The failing runs are the ones where the driver acted through the browser, and
they do roughly HALF the steps -- acting derails a goal whose whole job is to
read. Variable rather than constant because it depends on whether three reads
land consecutively before the answer is composed.

THE FIX IS THE DISTINCTION THE COMMENT ALREADY MAKES: "do NOT read the same page
again". A loop is three reads of the SAME target; progress is three reads of
different ones. The streak now requires the reads to share a target, so the
nudge still breaks every loop it was written for and stops firing on a fan-out
doing exactly what it was asked to do.

Deliberately NOT special-cased to multi-source goals or to the fan-out. The
same confusion hits any goal that legitimately reads several pages -- a
comparison, a survey, a paginated walk -- and a target-aware streak fixes all of
them with the check the nudge already meant to make.
"""
from __future__ import annotations

import pytest

from hydra_aci import llm_policy


def _history(*urls, tool="read_web_page"):
    return [{"tool": tool, "args": {"url": u}, "ok": True} for u in urls]


_TOOLS = [
    {"name": "read_web_page", "description": "read a page"},
    {"name": "click_element", "description": "click"},
]


def _nudged(history):
    """True when the built prompt carries the act-instead-of-read nudge."""
    prompt = llm_policy._build_prompt(
        "what are the latest stable versions of Python, Node.js and Go",
        _TOOLS,
        history,
    )
    return "only READ the page without acting" in prompt


SAME = "https://www.python.org/downloads/"


def test_three_reads_of_the_same_page_is_still_a_loop():
    """The behaviour the nudge exists for must not be lost."""
    assert _nudged(_history(SAME, SAME, SAME))


def test_three_reads_of_different_pages_is_progress():
    """THE REGRESSION. R01's shape: one read per source."""
    assert not _nudged(
        _history(
            "https://www.python.org/downloads/",
            "https://nodejs.org/en/download",
            "https://go.dev/doc/devel/release",
        )
    ), "the nudge told a fan-out to stop reading and start clicking"


def test_two_of_three_repeating_is_not_yet_a_loop():
    """A driver that moved on has not stalled, even if it revisited once."""
    assert not _nudged(_history(SAME, SAME, "https://go.dev/doc/devel/release"))


def test_a_loop_is_caught_whatever_the_read_tool():
    """The streak spans the whole read family, not one tool name."""
    assert _nudged(_history(SAME, SAME, SAME, tool="direct_fetch_data"))
    assert _nudged(_history(SAME, SAME, SAME, tool="evaluate_javascript"))


def test_fewer_than_three_reads_never_nudges():
    assert not _nudged(_history(SAME, SAME))


def test_an_acting_step_breaks_the_streak():
    history = _history(SAME, SAME)
    history.append({"tool": "click_element", "args": {"selector": "#x"}, "ok": True})
    assert not _nudged(history)


@pytest.mark.parametrize(
    "urls",
    [
        ("https://a.example/x", "https://b.example/x", "https://c.example/x"),
        ("https://en.wikipedia.org/wiki/A", "https://en.wikipedia.org/wiki/B",
         "https://en.wikipedia.org/wiki/C"),
    ],
)
def test_it_generalises_past_the_fan_out(urls):
    """Any goal that legitimately reads several pages -- a comparison, a survey,
    a paginated walk -- hit the same confusion. Same host, different pages, is
    still progress."""
    assert not _nudged(_history(*urls))


def test_a_read_with_no_target_still_counts_as_a_loop():
    """Defensive: when a tool records no url there is nothing to distinguish
    progress from repetition, and the safe reading is the old behaviour."""
    history = [{"tool": "read_web_page", "args": {}, "ok": True} for _ in range(3)]
    assert _nudged(history)
