"""A page that wedges its JS context must not hold an unattended run open.

`_capture_completion_evidence` (`orchestrator.py:4313`) ends in
`self.sdk.executor._extract_content(page)`, which is
`page.evaluate(JS_EXTRACT_CONTENT)`. `page.evaluate` takes no timeout, and
`grep -rn "set_default_timeout" hydra_aci/` returns NOTHING -- no default page
timeout is configured anywhere in this repo. All three call sites (:6507, :7540,
:7556) were bare awaits, and :7556 runs in teardown, AFTER the wall check has
already passed.

Every other long await in `_agent_loop` is bounded -- the driver decision by the
remaining wall, `call_tool` by `step_timeout`, the post-nav recompile by its own
timeout. This one was not. The vision's third consequence is explicit: unattended
means every loop needs a deadline. A readback that cannot time out is a way for a
finished run to hang forever on someone else's broken page.

⚠ THE CAPTURE'S OWN CONTRACT IS PRESERVED: it is best-effort and "must never
become a new way for an otherwise-finished run to fail". A timeout is therefore a
MISSING OBSERVATION -- the function returns, appends nothing, and the caller
proceeds exactly as it does when the page had no content. It does not raise.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from hydra_aci.runtime.orchestrator import HydraOrchestrator


class _WedgedExecutor:
    """An `_extract_content` that never returns -- a page whose JS context hung."""

    async def _extract_content(self, page):  # noqa: ANN001
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")


def _orchestrator_with(executor) -> HydraOrchestrator:  # noqa: ANN001
    orch = object.__new__(HydraOrchestrator)
    session = {"enclave": SimpleNamespace(page=SimpleNamespace())}
    orch.sdk = SimpleNamespace(
        kernel=SimpleNamespace(sessions={"s": session}),
        executor=executor,
    )
    return orch


@pytest.mark.asyncio
async def test_a_wedged_page_cannot_hold_the_run_open() -> None:
    """THE DEFECT: this await had no bound, so it ran until the process died."""
    orch = _orchestrator_with(_WedgedExecutor())
    orch._COMPLETION_READBACK_TIMEOUT_SECONDS = 0.25  # keep the test fast

    history: list[dict] = []
    started = time.monotonic()
    await orch._capture_completion_evidence("s", history)
    elapsed = time.monotonic() - started

    assert elapsed < 3.0, f"the readback ran for {elapsed:.1f}s"


@pytest.mark.asyncio
async def test_a_timeout_is_a_missing_observation_not_a_failure() -> None:
    """The capture's stated contract: best-effort, never a new failure path."""
    orch = _orchestrator_with(_WedgedExecutor())
    orch._COMPLETION_READBACK_TIMEOUT_SECONDS = 0.25

    history: list[dict] = []
    await orch._capture_completion_evidence("s", history)  # must not raise

    assert history == [], history


@pytest.mark.asyncio
async def test_a_healthy_page_is_still_read_back() -> None:
    """THE BOUND. Bounding it must not stop it doing its job."""

    class _Healthy:
        async def _extract_content(self, page):  # noqa: ANN001
            return {"content": "the produced page says ORDER CONFIRMED"}

    orch = _orchestrator_with(_Healthy())
    history: list[dict] = []
    await orch._capture_completion_evidence("s", history)

    assert len(history) == 1, history
    assert "ORDER CONFIRMED" in str(history[0]["result"]["content"])
    assert history[0]["readback"] is True


def test_the_timeout_is_configured_on_the_class() -> None:
    """A bound that lives only in a test is not a bound."""
    assert HydraOrchestrator._COMPLETION_READBACK_TIMEOUT_SECONDS > 0
    assert HydraOrchestrator._COMPLETION_READBACK_TIMEOUT_SECONDS <= 30.0
