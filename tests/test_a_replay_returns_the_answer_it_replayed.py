"""A cheaper answer is only worth having if it is an answer.

MEASURED LIVE, two visits to the same real URL with one pinned archive
(`https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html`,
goal "What is the price of this book?"):

    VISIT1 wall=8.6s plan_hits=0 served_from_replay=False answer='£51.77' status=completed
    VISIT2 wall=4.5s plan_hits=1 served_from_replay=True  answer=''       status=replayed

The second visit is **48% faster and returns nothing**. `_try_replay_fast_path`
builds its result dict (sdk.py:1091-1113) with `status`, `success`, `cache_hit`,
`replayed`, `route`, `steps`, `trace`, `verification`, `fallbacks` -- and **no
`answer` key at all**. A calling agent that asked for a price receives
`status="replayed"`, `success=True`, and an empty string.

That is the vision's worst outcome wearing a success label: the run reports
success, costs half as much, and silently answers nothing. Item 66 claims the
second visit to a site should be dramatically cheaper; cheaper-and-empty is not
the claim.

THE DATA IS ALREADY THERE. The replayed steps carry their own result payloads --
the very payloads the first visit derived '£51.77' from. Nothing needs to be
re-fetched; the answer just was never surfaced.

THE OWNER: `orchestrator._derive_answer_from_evidence(history)` -- module-level,
deterministic, no LLM, and its docstring already states it mirrors
`TraceVerifier._evidence_for_entry`. The replayed `steps` ARE a history list, so
the replay path can reuse it verbatim rather than growing a second derivation.

⚠ THIS ASSERTS THE RETURNED DICT, NOT THE HELPER. Three times running now a
correct helper has shipped whose result never reached the field a caller reads
(a demotion that only touched `stop_reason`; a check that never reached
`run_status`; a prune whose vocabulary no real trace used). The helper being
right is not the claim -- the caller receiving it is.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hydra_aci.sdk import HydraSDK

PRICE = "£51.77"


def _sdk_with_replay(steps):
    """An SDK whose archive offers a plan and whose replay returns *steps*."""
    sdk = object.__new__(HydraSDK)
    sdk.config = SimpleNamespace(enable_replay=True)
    sdk.verifier = None
    sdk.freshness_checker = None
    sdk.archive = SimpleNamespace(
        get_replay_plan=lambda *a, **k: {"action_sequence": steps}
    )
    sdk._archive_tenant = lambda: None

    async def _replay(*a, **k):
        return {"success": True, "steps": steps}

    sdk._replay_action_sequence = _replay
    return sdk


def _step(content: str) -> dict:
    return {
        "action": "extract_content",
        "tool": "read_web_page",
        "status": "completed",
        "result": {"success": True, "content": content},
    }


@pytest.mark.asyncio
async def test_a_replayed_run_returns_the_answer_it_replayed() -> None:
    """THE DEFECT: 48% cheaper, and the caller got an empty string."""
    sdk = _sdk_with_replay([_step(f"Price: {PRICE}")])

    result = await sdk._try_replay_fast_path(
        "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
        "What is the price of this book?",
        freshness_checker=None,
    )

    assert result is not None, "replay did not serve"
    assert PRICE in str(result.get("answer") or ""), result.get("answer")


@pytest.mark.asyncio
async def test_the_replay_labels_are_untouched() -> None:
    """THE BOUND. A replay must still announce itself as a replay -- the honest
    labelling at sdk.py:1085-1090 is load-bearing for callers and for the
    amortized-replay benchmark."""
    sdk = _sdk_with_replay([_step(f"Price: {PRICE}")])

    result = await sdk._try_replay_fast_path(
        "https://books.toscrape.com/x", "What is the price?", freshness_checker=None
    )

    assert result["status"] == "replayed"
    assert result["replayed"] is True
    assert result["cache_hit"] is True
    assert result["route"] == "replay_fast_path"
    assert result["verification"]["reason"] == "stored_replay_no_read_time_check"


@pytest.mark.asyncio
async def test_a_replay_with_no_evidence_does_not_invent_one() -> None:
    """THE BOUND THAT MATTERS MOST. Deriving an answer must never become
    fabricating one: steps carrying no recognisable evidence yield no answer,
    exactly as the honest null-answer path does on a fresh run."""
    sdk = _sdk_with_replay([{"action": "click", "status": "completed", "result": {}}])

    result = await sdk._try_replay_fast_path(
        "https://books.toscrape.com/x", "What is the price?", freshness_checker=None
    )

    assert result is not None
    assert not (result.get("answer") or "").strip()


@pytest.mark.asyncio
async def test_a_failed_step_is_not_mined_for_the_answer() -> None:
    """A step that failed carries no answer, however answer-shaped its payload."""
    sdk = _sdk_with_replay(
        [
            {
                "action": "extract_content",
                "status": "failed",
                "result": {"success": False, "content": "Price: £99.99"},
            }
        ]
    )

    result = await sdk._try_replay_fast_path(
        "https://books.toscrape.com/x", "What is the price?", freshness_checker=None
    )

    assert "99.99" not in str(result.get("answer") or "")


# --- deriving must not become dumping ---------------------------------------


_DUMP = (
    "[Books to Scrape ](https://books.toscrape.com/index.html)\n"
    + "\n".join(f"* Category {i} link and some navigation chrome" for i in range(60))
    + "\nPrice (excl. tax) 51.77\n"
    + "\n".join(f"* More chrome row {i} that carries no value at all" for i in range(60))
)


@pytest.mark.asyncio
async def test_a_replayed_page_dump_is_not_served_as_the_answer() -> None:
    """⚠ MEASURED LIVE AFTER THE FIRST HALF OF THIS FIX. Deriving alone turned
    answer='' into answer='[Books to Scrape ](https://books.toscrap...' -- the
    whole page, handed back as the answer to "what is the price of this book?".
    Non-empty and useless is not an improvement on empty.

    The fresh path derives and then guards (`_guard_run_answer`); replay must do
    the same or it re-admits the exact class that guard exists to stop."""
    sdk = _sdk_with_replay([_step(_DUMP)])

    result = await sdk._try_replay_fast_path(
        "https://books.toscrape.com/x",
        "What is the price of this book?",
        freshness_checker=None,
    )

    answer = str(result.get("answer") or "")
    assert "Category 3 link" not in answer, "the raw page came back as the answer"
    if answer.strip():
        assert "51.77" in answer, answer[:120]
    else:
        assert result.get("stop_reason") == "no_answer_found"


@pytest.mark.asyncio
async def test_the_guard_leaves_the_replay_labels_alone() -> None:
    """THE BOUND. `_guard_run_answer` may correct the CLAIM but must not touch
    `status`/`success` -- callers branch on them, and a replay must still
    announce itself as a replay even when its answer was a dump."""
    sdk = _sdk_with_replay([_step(_DUMP)])

    result = await sdk._try_replay_fast_path(
        "https://books.toscrape.com/x", "What is the price?", freshness_checker=None
    )

    assert result["status"] == "replayed"
    assert result["success"] is True
    assert result["replayed"] is True
    assert result["cache_hit"] is True
