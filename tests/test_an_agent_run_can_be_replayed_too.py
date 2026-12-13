"""The agent loop never asked the archive whether it had been here before.

MEASURED: an instrumented full `sdk.run()` against a real URL recorded
**`REPLAY_FASTPATH_CALLS = 0`**. `_try_replay_fast_path` is consulted only by
`execute()` (sdk.py:987); `run()` delegates straight to `orchestrator.run`
(sdk.py:4730) and re-derives everything every time.

So the ~49% saving measured in `a23b72c` lands only on the single-capability
surface, while the agent loop -- where this project measures ~85% of wall time
going to driver round-trips -- pays full price on every repeat visit. Item 66
("the second visit to a site should be dramatically cheaper -- the economics of
an accessibility layer") is unmet on the path that matters most.

THE SEAM is symmetric with `execute()`: consult before delegating, fall straight
through on any miss. Reuses `_try_replay_fast_path` verbatim, so everything
already proven about it carries over unchanged -- the stored-column gating, the
honest `replayed`/`cache_hit` labels, the derived-and-GUARDED answer from
`a23b72c`, and the policy gate below.

⚠ SAFETY, VERIFIED BY EXECUTION RATHER THAN BY READING THE DOCSTRING.
`_replay_action_sequence` policy-gates every step through `_replay_step_policy`,
and a denial aborts the whole replay before any session opens:

    click            -> allowed=False  consequential_replay_rejected
    extract_content  -> allowed=True

That gate is what makes this safe to extend from single-capability `execute()`
to a full agent run: a stored trace containing a mutation can never be re-run,
it falls through to full discovery instead.

⚠ AND TWO BOUNDS THE AGENT SURFACE ADDS THAT `execute()` DOES NOT HAVE.
`run()` accepts `attachments`/`download_dir` and a caller `policy`. A file
transfer is not a pure read, and a caller who supplied their own policy asked to
control the run -- neither may be silently short-circuited by a cached plan.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hydra_aci import HydraSDK

REPLAYED = {
    "status": "replayed",
    "success": True,
    "replayed": True,
    "cache_hit": True,
    "route": "replay_fast_path",
    "answer": "£51.77",
    "steps": 1,
    "trace": [],
}


def _sdk_with(monkeypatch, *, hit: bool):
    sdk = HydraSDK()
    calls = {"fast": 0}

    async def _fast(*a, **k):
        calls["fast"] += 1
        return dict(REPLAYED) if hit else None

    sdk._try_replay_fast_path = _fast
    sdk.orchestrator = SimpleNamespace(
        run=AsyncMock(return_value={"status": "completed", "answer": "fresh"})
    )
    return sdk, calls


@pytest.mark.asyncio
async def test_an_agent_run_consults_the_archive_before_re_deriving() -> None:
    """THE DEFECT: measured `REPLAY_FASTPATH_CALLS = 0` on a real run."""
    sdk, calls = _sdk_with(None, hit=True)

    try:
        result = await sdk.run("What is the price of this book?", "https://books.toscrape.com/x")
    finally:
        await sdk.stop()

    assert calls["fast"] == 1, "run() never consulted the archive"
    assert result["replayed"] is True
    assert "51.77" in str(result.get("answer") or "")
    sdk.orchestrator.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_miss_delegates_exactly_as_before() -> None:
    """THE BOUND THAT PROTECTS EVERY EXISTING CALLER.
    `test_sdk_run_delegates_without_reshaping` pins that `run()` is a thin,
    unreshaped passthrough. A replay MISS must leave that byte-identical."""
    sdk, calls = _sdk_with(None, hit=False)

    try:
        result = await sdk.run("list products", "https://shop.example", max_steps=7)
    finally:
        await sdk.stop()

    assert calls["fast"] == 1
    sdk.orchestrator.run.assert_awaited_once_with(
        "list products", "https://shop.example", max_steps=7, policy=None
    )
    assert result["answer"] == "fresh"


@pytest.mark.asyncio
async def test_a_file_transfer_run_never_replays() -> None:
    """A run carrying attachments or a download dir is not a pure read, and a
    cached read plan cannot stand in for one."""
    sdk, calls = _sdk_with(None, hit=True)

    try:
        result = await sdk.run(
            "upload this", "https://shop.example", download_dir="/tmp/dl"
        )
    finally:
        await sdk.stop()

    assert calls["fast"] == 0, "a file-transfer run consulted replay"
    assert result["answer"] == "fresh"


@pytest.mark.asyncio
async def test_a_caller_supplied_policy_is_never_short_circuited() -> None:
    """A caller who passed their own policy asked to control this run."""
    sdk, calls = _sdk_with(None, hit=True)

    async def _policy(*a, **k):  # pragma: no cover - never invoked here
        return None

    try:
        result = await sdk.run("list products", "https://shop.example", policy=_policy)
    finally:
        await sdk.stop()

    assert calls["fast"] == 0, "a policy-driven run consulted replay"
    assert result["answer"] == "fresh"


@pytest.mark.asyncio
async def test_a_run_with_no_target_never_replays() -> None:
    """The plan is keyed on (domain, goal); with no target there is no domain,
    and guessing one would serve another site's plan."""
    sdk, calls = _sdk_with(None, hit=True)

    try:
        await sdk.run("what is the weather")
    finally:
        await sdk.stop()

    assert calls["fast"] == 0


@pytest.mark.asyncio
async def test_a_replayed_agent_run_still_reports_its_token_usage() -> None:
    """`run()` stamps `token_usage` on every result it returns; a replay must
    not become the one exit that omits it -- a caller branching on cost would
    read a missing key as an error rather than as 'this cost nothing'."""
    sdk, _calls = _sdk_with(None, hit=True)

    try:
        result = await sdk.run("What is the price?", "https://books.toscrape.com/x")
    finally:
        await sdk.stop()

    assert "token_usage" in result


@pytest.mark.asyncio
async def test_a_partially_constructed_sdk_still_runs() -> None:
    """⚠ REGRESSION GUARD, EARNED. The first version of this wiring read
    `self.config` BEFORE the cheap `target` check, so a targetless run on a bare
    `HydraSDK.__new__(HydraSDK)` -- which `test_a_run_reports_what_it_spent.py`
    drives through `run()` -- raised AttributeError and turned the gate RED.

    An SDK with no archive has nothing to consult; falling through is the
    correct behaviour, not a workaround."""
    sdk = HydraSDK.__new__(HydraSDK)
    sdk.orchestrator = SimpleNamespace(
        run=AsyncMock(return_value={"status": "completed", "answer": "fresh"})
    )
    sdk._journal_run_result = lambda *a, **k: None

    result = await HydraSDK.run(sdk, "what is the capital of France")

    assert result["answer"] == "fresh"
