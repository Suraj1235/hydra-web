"""The run ended at 2 steps of 26 without ever opening a browser.

MEASURED on OB09, full trace, driver present:

    status=budget_exhausted  stop_reason=corrective_turn_budget_exhausted
    steps=2  browser_launched=False  wall=33s

     1. direct_fetch_data {"query": "Japan life expectancy"}
     2. direct_fetch_data {"query": "Japan life expectancy"}
        -> refused twice -> correction budget exhausted -> run over

The page is Our World in Data's grapher, where the figure is drawn by
JavaScript. The browserless read returns the article's prose, the driver
re-reads it verbatim, and Hydra stops -- with 24 of 26 steps and a browser it
never launched.

WHY THE EXISTING ESCALATION DID NOT FIRE. `_url_needing_a_browser` needs an
unrenderable read, or two urls sharing one fingerprint, or a read carrying none
of the goal's value kinds. This read SUCCEEDS, there is only one url, and the
prose says "In 1900, the global average life expectancy was 32 years" -- a
number and a year, so a goal seeking a number and a year looks satisfied. That
is [[hydra-value-kind-presence-not-relevance]] again: kind-presence is not
relevance, and tightening it here would have to distinguish "84.7 for Japan"
from "32 in 1900" on a page that legitimately contains both.

So this fixes the TERMINATION instead, which needs no such judgement. The
refusal chain is `another address` -> `visual marking` -> `refuse`, and OB09
reached the last: no unread url, and no visual tools because those require the
very browser that never launched. The missing rung is neither a new address nor
a new tool class -- it is the SAME page through a path that can render it.

MEASURED CEILING, before building: a real browser render of that page gives
"Japan 84.7", inside the checker's 82-86 band, plus a year. The escalation can
actually produce this answer. (The same check is what disproved the OB10
"JS-rendered table" hypothesis and saved that build -- a fix that cannot reach
the answer is not worth its risk.)

Deliberately at the LAST moment rather than on the first repeat: a browser
launch is expensive and can cost more budget than it wins, so it fires only
where the alternative is the run ending. Bounded to once per run, and never
when a browser is already open -- re-rendering what has already been rendered
is not a second chance.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")


def _read(url: str, *, ok: bool = True) -> dict:
    return {
        "tool": "read_web_page",
        "success": ok,
        "status": "completed" if ok else "failed",
        "args": {"url": url},
        "output": {"content": "some page text"},
    }


def _urlless_read() -> dict:
    """`direct_fetch_data` -- the tool OB09 actually looped on. It carries no
    url in its arguments, which is how three earlier mechanisms keyed on
    `args["url"]` missed the path that was dying."""
    return {
        "tool": "direct_fetch_data",
        "success": True,
        "status": "completed",
        "args": {"query": "Japan life expectancy"},
        "result": {"url": "https://ourworldindata.org/grapher/life-expectancy"},
    }


def test_the_page_being_re_read_is_what_gets_opened():
    history = [_read("https://example.com/a"), _read("https://ourworldindata.org/grapher/x")]

    assert (
        orch._unrendered_page_to_open(history)
        == "https://ourworldindata.org/grapher/x"
    ), "the newest successful read is the page the run is stuck on"


def test_a_url_less_read_still_names_its_page():
    """THE OB09 SHAPE. `direct_fetch_data` records where it read in its result
    rather than its args; a rescue keyed on args alone would find nothing for
    exactly the run that needs it."""
    assert (
        orch._unrendered_page_to_open([_urlless_read()])
        == "https://ourworldindata.org/grapher/life-expectancy"
    )


def test_a_failed_read_is_not_a_page_worth_rendering():
    """A read that failed outright proves nothing about JS rendering, and its
    url may never have resolved at all."""
    assert orch._unrendered_page_to_open([_read("https://example.com/x", ok=False)]) is None


def test_nothing_read_means_nothing_to_open():
    assert orch._unrendered_page_to_open([]) is None
    assert orch._unrendered_page_to_open(None) is None
    assert orch._unrendered_page_to_open([{"tool": "click", "success": True}]) is None


def test_the_rescue_is_refused_once_a_browser_is_already_open():
    """Bounded on both flags: an already-rendered page has had its chance, and
    a second escalation in one run is a loop, not a recovery."""
    history = [_read("https://example.com/a")]

    assert orch._rescue_by_rendering(history, browser_launched=True, already_escalated=False) is None
    assert orch._rescue_by_rendering(history, browser_launched=False, already_escalated=True) is None
    assert (
        orch._rescue_by_rendering(history, browser_launched=False, already_escalated=False)
        == "https://example.com/a"
    )
