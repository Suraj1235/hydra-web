"""A run that ends without the value asks once for a source that has it.

MEASURED live -- R14, "What was the very first version of Flask ever released,
and on what date? Get it from the project's own repository history":

    releases            len=47,977   has "0.1"? False   has "2010"? False
    releases?page=4     pager names 1-4 (its own maximum)
    releases?page=8     len=9,136    has "0.1"? False   -- past the end, a shell
    CHANGES.rst         len=73,507   has "0.1"? TRUE    has "2010"? TRUE

    run: status=max_steps_reached  steps=26  wall=430.8s
         {"The first release version and its date": "Not found"}

Flask's GitHub *Releases* pages do not contain version 0.1 anywhere -- the
project predates GitHub Releases and its early history exists only in the
repository's changelog, which is what the goal asked for in words ("the
project's own repository history"). Twenty-six steps were spent paginating a list
that never held the answer. Better retrieval, better pagination and a browser all
fail equally here, because the problem is the SOURCE.

This is the same shape as the walled-page fallback landed earlier
(`_api_fallback_for_wall`): the run is stuck, a conventional alternative source
exists, and the driver knows what it is. Only the trigger differs -- a wall
there, an empty-handed run here -- so the machinery is shared rather than
rewritten:

  * one policy call, no tools and no history, naming the urls already tried;
  * the proposal must be somewhere NEW -- re-reading what has already failed is
    not a fallback;
  * it is fetched through the ordinary ladder and the payload must satisfy
    `goal_value_types(goal)`, so a plausible-looking page that carries no value
    of the kind sought is refused rather than composed into a confident wrong
    answer.

Bounded to once per run, to value-seeking goals, and to runs that actually came
back empty -- a run that answered is never second-guessed.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from hydra_aci.runtime import orchestrator as orch

GOAL = (
    "What was the very first version of Flask ever released, and on what date? "
    "Get it from the project's own repository history."
)
TRIED = ["https://github.com/pallets/flask/releases"]
BETTER = "https://raw.githubusercontent.com/pallets/flask/main/CHANGES.rst"
CHANGELOG = "Version 0.1\n-----------\nReleased 2010-04-16\nFirst public release."


# -- did the run actually answer? -------------------------------------------


def test_a_run_with_no_value_of_the_sought_kind_is_empty_handed():
    assert orch._run_came_back_empty({"answer": '{"first release": "Not found"}'}, GOAL)


def test_a_run_that_stated_the_value_is_not_second_guessed():
    assert not orch._run_came_back_empty(
        {"answer": "Flask 0.1 was released on 16 April 2010."}, GOAL
    )


def test_a_goal_seeking_no_typed_value_is_exempt():
    """A prose goal implies no kind, so "carries none" is vacuous and every run
    would look empty-handed."""
    assert not orch._run_came_back_empty(
        {"answer": "The policy allows refunds within 30 days."},
        "what is the refund policy",
    )


def test_an_empty_answer_counts_as_empty_handed():
    assert orch._run_came_back_empty({"answer": ""}, GOAL)
    assert orch._run_came_back_empty({}, GOAL)


# -- the hop ----------------------------------------------------------------


class _Ladder:
    def __init__(self, owner):
        self._owner = owner

    async def fetch_structured(self, url, *, sdk=None, **kw):
        self._owner.asked.append(url)
        return None  # a changelog is text, not JSON -- the document path serves it


class _SDK:
    def __init__(self, doc=CHANGELOG):
        self.doc = doc
        self.asked: list[str] = []

    def _get_fetch_ladder(self):
        return _Ladder(self)

    async def _fetch_document_via_ladder(self, url, **kw):
        self.asked.append(url)
        if self.doc is None:
            raise RuntimeError("not readable")
        return type("R", (), {"markdown": self.doc, "provenance": None})()


@pytest.mark.asyncio
async def test_the_better_source_is_fetched_and_served():
    sdk = _SDK()
    out = await orch._better_source_fallback(
        sdk, GOAL, TRIED, propose_source_url=AsyncMock(return_value=BETTER)
    )
    assert out is not None, "the source carrying the answer was never fetched"
    assert BETTER in sdk.asked
    assert "0.1" in str(out["content"]) and "2010" in str(out["content"])


@pytest.mark.asyncio
async def test_a_proposal_already_tried_is_refused():
    sdk = _SDK()
    assert await orch._better_source_fallback(
        sdk, GOAL, TRIED, propose_source_url=AsyncMock(return_value=TRIED[0])
    ) is None
    assert sdk.asked == [], "a url that already failed was fetched again"


@pytest.mark.asyncio
async def test_a_source_without_the_sought_value_is_refused():
    """Otherwise the fallback turns "not found" into a confident wrong answer."""
    sdk = _SDK(doc="Contributing guide. Please open a pull request.")
    assert await orch._better_source_fallback(
        sdk, GOAL, TRIED, propose_source_url=AsyncMock(return_value=BETTER)
    ) is None


@pytest.mark.asyncio
async def test_no_proposal_is_not_an_error():
    sdk = _SDK()
    assert await orch._better_source_fallback(
        sdk, GOAL, TRIED, propose_source_url=AsyncMock(return_value=None)
    ) is None


@pytest.mark.asyncio
async def test_an_unreadable_source_is_not_an_error():
    sdk = _SDK(doc=None)
    assert await orch._better_source_fallback(
        sdk, GOAL, TRIED, propose_source_url=AsyncMock(return_value=BETTER)
    ) is None


def test_a_page_dump_is_not_an_answer():
    """MEASURED on R14: the run "answered" with github chrome -- "We read every
    piece of feedback, and take your input very seriously. You must be signed in
    to star a repository..." -- thousands of characters containing, somewhere, a
    version-shaped and a year-shaped string. Presence-anywhere called that
    answered. A question asking for a version and a date is answered in a
    sentence; at this length the values are incidental to the text rather than
    its subject."""
    dump = (
        "We read every piece of feedback, and take your input very seriously.\n"
        "You must be signed in to star a repository. Flask 3.1.2 2024\n"
    ) * 20
    assert orch._run_came_back_empty({"answer": dump}, GOAL)


def test_a_stated_answer_with_attribution_still_fits():
    """The bound must not punish a careful answer."""
    stated = (
        "Flask 0.1 was released on 16 April 2010. Read from the project's own "
        "changelog at raw.githubusercontent.com/pallets/flask/main/CHANGES.rst. "
        "Note that the GitHub Releases list does not go back this far, so the "
        "changelog is the authoritative record for the earliest versions."
    )
    assert not orch._run_came_back_empty({"answer": stated}, GOAL)
