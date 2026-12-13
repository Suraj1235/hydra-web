"""A rescue that read the walled site's HOMEPAGE blocked the route that worked.

MEASURED on OB01, from the orchestrator's own log:

    browserless rung declined for https://sec.gov -- escalating to the browser
    browserless rescue: read https://sec.gov (13563 chars) after its browser
                        mount was refused
    final-answer synthesis declined: the evidence does not answer the goal

The mount is refused, `_browserless_read_of_same_site` comes back with 13,563
chars, and

    if same_site is not None:
        return await self._run_result_from_api_fallback(...)

returns immediately -- so `_api_fallback_for_wall`, on the very next line, never
runs. That is why OB01 stayed dead even once the wall was recognised AND the
driver began proposing a working endpoint: three gates in series, and this was
the third.

What the rescue actually retrieved is not the filing but sec.gov's front page:

    Title: SEC.gov | Home ... Markdown Content: [Skip to search field](...)
    124 markdown links, and `retain_value_lines` keeps TWO -- a "Published
    Time" header and a link to Proposed Rules.

Meanwhile `data.sec.gov` serves the answer to the same ladder (FY2023
val=383,285,000,000 = $383,285 millions).

CHOOSING THE GATE, measured rather than assumed. The ready-made
`_api_payload_answers` looked right and is WRONG here: it rejects any string
carrying 3+ markdown links as navigation chrome, and the Cambridge Dictionary
page this rescue exists for has 160 of them -- so gating on it would have
traded OB01 for Cambridge. `_read_carries_no_sought_value` is the honest owner:

    OB01      3 value kinds sought, 2 chrome lines retained -> carries nothing
    Cambridge a prose goal, no typed kind at all            -> exempt, kept

so the rescue keeps every page it was built for and stands aside only when the
page it fetched holds none of what the goal is after.
"""
from __future__ import annotations

import importlib

orch = importlib.import_module("hydra_aci.runtime.orchestrator")

OB01_GOAL = (
    "In Apple's most recent 10-K filing on sec.gov, what were total net sales "
    "for the fiscal year, and are the figures in the statement presented in "
    "thousands or millions?"
)
CAMBRIDGE_GOAL = "What does 'serendipity' mean according to the Cambridge Dictionary?"

#: sec.gov's front page as the rescue actually returned it -- header line and
#: link shape copied from the live 13,563-char read, padded to clear the
#: `_VALUELESS_READ_MIN_CHARS` floor the real content clears.
SEC_HOMEPAGE = (
    "Title: SEC.gov | Home\nURL Source: https://sec.gov/\n"
    "Published Time: Fri, 07 Aug 2026 22:24:39 GMT\nMarkdown Content:\n"
    + "\n".join(
        f"* [Proposed Rules {i}](https://sec.gov/rules-regulations/item-{i})"
        for i in range(60)
    )
)

CAMBRIDGE_PAGE = (
    "Title: serendipity\nURL Source: https://dictionary.cambridge.org/...\n"
    "Markdown Content:\nserendipity noun -- the fact of finding interesting or "
    "valuable things by chance.\n"
    + "\n".join(f"[related {i}](https://dictionary.cambridge.org/x{i})" for i in range(60))
)


def _served(content: str) -> dict:
    """The shape `_browserless_read_of_same_site` returns."""
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "executed": True,
        "synthetic": False,
        "args": {"url": "https://sec.gov"},
        "content": content,
    }


def test_the_walled_sites_homepage_does_not_answer_a_typed_goal():
    """THE DEFECT. This content short-circuited the API route."""
    assert orch._read_carries_no_sought_value(_served(SEC_HOMEPAGE), OB01_GOAL) is True


def test_the_page_the_rescue_exists_for_is_still_kept():
    """A prose goal implies no typed value, so the Cambridge read is exempt and
    the rescue still wins -- which is the whole reason it is tried first."""
    assert (
        orch._read_carries_no_sought_value(_served(CAMBRIDGE_PAGE), CAMBRIDGE_GOAL)
        is False
    )


def test_the_ready_made_payload_check_would_have_broken_cambridge():
    """Pins WHY the obvious gate was rejected: it calls both pages chrome, so
    shipping it would have traded one class for another."""
    assert orch._api_payload_answers(SEC_HOMEPAGE, OB01_GOAL) is False
    assert orch._api_payload_answers(CAMBRIDGE_PAGE, CAMBRIDGE_GOAL) is False


def test_a_page_that_does_carry_the_values_still_wins():
    """The gate must not send every read to the API: a same-site page holding
    what the goal asked for is the cheapest correct answer there is."""
    filing = (
        "Title: Apple Inc 10-K\n"
        "CONSOLIDATED STATEMENTS OF OPERATIONS\n"
        "(In millions, except number of shares)\n"
        "Total net sales $ 383,285\n"
        "Year ended September 30, 2023\n"
        "Shares used in computing earnings per share 15,812,547\n"
    ) + ("Net sales by category are presented below. " * 40)

    assert orch._read_carries_no_sought_value(_served(filing), OB01_GOAL) is False
