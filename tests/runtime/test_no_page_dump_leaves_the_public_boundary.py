"""No page dump may leave `sdk.run()`, whatever path produced it.

`_guard_run_answer` is correct and is already applied at four call sites. It
still is not enough, and the reason is structural rather than a bug in the
guard: the guard is applied at INTERIOR exits, so every new exit added later
starts life unguarded. Its own docstring records this happening once already --
"`_run_one_destination` has SIX returns, not the three I guarded by reading the
code" -- and an off-board re-run came back byte-identical with raw page text
while the unit tests stayed green.

MEASURED on board 19, C2 ("the title of the current #1 story on Hacker News"):
the run returned 800 characters of Hacker News nav markdown -- not containing a
story title at all -- under `stop_reason=verified_success`, at ONE step. Fed
that exact string, `_is_dump_answer` returns True and `_guard_run_answer` blanks
it correctly. So the functions worked; the path bypassed them.

That escape did NOT reproduce in four further samples (three cold board runs and
a direct probe all answered or failed honestly), so the triggering path is rare
and chasing it would be guesswork. The class is closed instead at the one place
every run must pass through: the public boundary. Reusing the existing owner --
NOT a second implementation.

The vision's rule is the reason this matters more than the score: with nobody
watching, a confident wrong answer beats a crash only in appearance. Serve
nothing rather than garbage.
"""

from __future__ import annotations

from unittest import mock

import pytest

from hydra_aci.sdk import HydraSDK

# The exact answer board 19 returned for C2, truncated to its opening -- markdown
# links and a points line, with no story title anywhere.
BOARD19_C2_DUMP = (
    "[](https://news.ycombinator.com)|  [Hacker News ](https://news.ycombinator.com/news) "
    "[new ](https://news.ycombinator.com/newest)|  [past ](https://news.ycombinator.com/front)|  "
    "[comments ](https://news.ycombinator.com/newcomments)|  [ask ](https://news.ycombinator.com/ask)|  "
    "[show ](https://news.ycombinator.com/show)|  [jobs ](https://news.ycombinator.com/jobs)|  "
    "[submit ](https://news.ycombinator.com/submit)|  [login ](https://news.ycombinator.com/login?goto=news)\n"
    "| 1231 points by  [erdaltoprak ](https://news.ycombinator.com/user?id=erdaltoprak) "
    "2026-08-14T15:00:00 1786719600  [22 hours ago ]"
)

GOAL = "What is the title of the current #1 story on the Hacker News front page?"


def _dump_result() -> dict:
    """A result shaped exactly like the escape: success claimed over a dump."""
    return {
        "run_id": "run-dump",
        "session_id": "run-dump",
        "status": "completed",
        "answer": BOARD19_C2_DUMP,
        "stop_reason": "verified_success",
        "steps": 1,
        "results": [{"answer": BOARD19_C2_DUMP}],
    }


@pytest.mark.asyncio
async def test_a_dump_returned_by_any_interior_path_is_blanked_at_the_boundary() -> None:
    sdk = HydraSDK()
    sdk.orchestrator.run = mock.AsyncMock(return_value=_dump_result())

    result = await sdk.run(GOAL, "https://news.ycombinator.com")

    assert result["answer"] == ""


@pytest.mark.asyncio
async def test_the_success_claim_is_corrected_too() -> None:
    """Blanking the text ALONE would be worse than leaving it: the run would
    then claim success over nothing."""
    sdk = HydraSDK()
    sdk.orchestrator.run = mock.AsyncMock(return_value=_dump_result())

    result = await sdk.run(GOAL, "https://news.ycombinator.com")

    assert result["stop_reason"] == "no_answer_found"


@pytest.mark.asyncio
async def test_the_nested_results_entry_is_blanked_as_well() -> None:
    """Callers read the answer off `results[]`, so leaving it there would just
    move the dump one level down."""
    sdk = HydraSDK()
    sdk.orchestrator.run = mock.AsyncMock(return_value=_dump_result())

    result = await sdk.run(GOAL, "https://news.ycombinator.com")

    assert result["results"][0]["answer"] == ""


@pytest.mark.asyncio
async def test_a_real_answer_is_untouched() -> None:
    """THE REGRESSION BOUND. The guard runs on every run now, so a false
    positive here would silently destroy good answers on every path."""
    real = "The #1 story is 'RISC-V: They Should Have Known Better' (dmitry.gr), 15 points."
    sdk = HydraSDK()
    sdk.orchestrator.run = mock.AsyncMock(
        return_value={
            "run_id": "run-ok",
            "session_id": "run-ok",
            "status": "completed",
            "answer": real,
            "stop_reason": "verified_success",
            "steps": 3,
            "results": [{"answer": real}],
        }
    )

    result = await sdk.run(GOAL, "https://news.ycombinator.com")

    assert result["answer"] == real
    assert result["stop_reason"] == "verified_success"
    assert result["results"][0]["answer"] == real


@pytest.mark.asyncio
async def test_a_non_dict_result_does_not_crash_the_boundary() -> None:
    sdk = HydraSDK()
    sdk.orchestrator.run = mock.AsyncMock(return_value=None)

    assert await sdk.run(GOAL, "https://news.ycombinator.com") is None
