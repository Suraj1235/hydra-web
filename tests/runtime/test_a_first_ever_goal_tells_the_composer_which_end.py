"""The "earliest" signal reached retrieval and never reached the composer.

MEASURED on OB05 -- "look through the full history of Debian releases and tell
me the codename and year of the very first stable Debian release":

    goal_wants_the_oldest(goal) : True
    answer                      : "The first of the code freezes, readying
                                   Debian 11 for release, began on 12 January
                                   2021."

Debian 11 is one of the NEWEST releases. The answer is a well-formed sentence
quoted from the page -- not a dump, not a retrieval failure -- about the wrong
end of the history.

The signal is computed correctly and consumed in exactly two places, neither of
which decides the answer:

    text_scoring.retain_value_lines   keeps head AND tail lines, and its own
                                      comment says it "WIDENS, never flips ...
                                      the composer chooses"
    orchestrator._agent_loop          jumps to the LAST pager page

So retrieval faithfully carries both ends of the history into the evidence
window, and then the synthesis prompt -- which is what actually picks the value
to state -- says nothing about which end is wanted. Widening the evidence
without telling the composer what to do with it is why a correct signal
produced a wrong answer.

This connects an existing signal to the one place that decides. It does not add
a second mechanism: `retain_value_lines` still widens, the pager still jumps,
and `goal_wants_the_oldest` is still the single definition of the question.

General past OB05: "first", "earliest", "original", "oldest" and "when was it
first ..." are ordinary ways to ask about anything with a history -- a release
series, a founding date, a first edition, an inaugural holder of an office.
Every one of them lands on a page whose most prominent values are the newest.
"""
from __future__ import annotations

import asyncio

import pytest

from hydra_aci.runtime import orchestrator as orch

OLDEST_GOAL = (
    "On the Debian project's official website, look through the full history of "
    "Debian releases and tell me the codename and year of the very first stable "
    "Debian release."
)
NEWEST_GOAL = "what is the latest stable version of Debian and when was it released"

EVIDENCE = [
    {
        "ok": True,
        "tool": "read_web_page",
        "args": {"url": "https://www.debian.org/releases/"},
        "result": {
            "content": (
                "Debian 12 (bookworm) -- released 10 June 2023\n"
                "Debian 11 (bullseye) -- released 14 August 2021\n"
                "Debian 1.1 (buzz) -- released 17 June 1996\n"
            )
        },
    }
]


def _prompt_for(goal, monkeypatch):
    """Runs the REAL synthesis path and captures the prompt it builds."""
    seen: list[str] = []

    async def _spy(prompt, **_kwargs):
        seen.append(prompt)
        return "captured"

    from hydra_aci import llm_policy

    monkeypatch.setattr(llm_policy, "async_call_llm", _spy)
    o = orch.HydraOrchestrator.__new__(orch.HydraOrchestrator)
    o.sdk = None
    asyncio.run(o._synthesize_answer_from_evidence(goal, EVIDENCE))
    assert seen, "synthesis never called the model, so no prompt was built"
    return seen[0]


def test_the_goal_is_recognised_as_wanting_the_oldest():
    """The premise, asserted so a failure below is not misread as detection."""
    assert orch._goal_wants_the_oldest(OLDEST_GOAL)
    assert not orch._goal_wants_the_oldest(NEWEST_GOAL)


def test_the_composer_is_told_to_take_the_earliest(monkeypatch):
    """THE REGRESSION."""
    prompt = _prompt_for(OLDEST_GOAL, monkeypatch).lower()
    assert "earliest" in prompt or "oldest" in prompt, (
        "the synthesis prompt carries no ordering guidance, so the composer "
        "picks whichever end of the history reads as most relevant"
    )


def test_the_direction_is_not_stated_when_it_was_not_asked_for(monkeypatch):
    """A latest-value goal must get exactly the prompt it always got -- this is
    a conditional clause, not a new permanent instruction."""
    prompt = _prompt_for(NEWEST_GOAL, monkeypatch).lower()
    assert "earliest entry" not in prompt


def test_the_evidence_still_carries_both_ends(monkeypatch):
    """The fix must not narrow retrieval -- the composer can only choose the
    earliest if the earliest is in front of it."""
    prompt = _prompt_for(OLDEST_GOAL, monkeypatch)
    assert "1996" in prompt, "the oldest release fell out of the evidence window"


@pytest.mark.parametrize(
    "goal",
    [
        "when was the company first founded",
        "what was the original name of this project",
        "who was the earliest recorded holder of the office",
        "tell me about the very first edition of the book",
    ],
)
def test_it_generalises_past_release_histories(goal, monkeypatch):
    """The wording varies; the question does not."""
    assert orch._goal_wants_the_oldest(goal), goal
    prompt = _prompt_for(goal, monkeypatch).lower()
    assert "earliest" in prompt or "oldest" in prompt
