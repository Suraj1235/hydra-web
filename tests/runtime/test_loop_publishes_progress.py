"""A hard-killed run must report the steps it actually completed, not zeros.

`_agent_loop` keeps `history` in a LOCAL variable and assembles the result only when it
returns. So when the caller's outer `asyncio.wait_for` cancels it, every completed step
is lost: the run reports `steps=0, trace=[], browser_launched=None`.

This is board-visible. C17d on the Guardian ran ELEVEN steps in one run (300.4s) and
recorded 0 in another (414.9s, hard-killed at 390) -- same class, same work, and the
zero-step record is indistinguishable from "never started". Note the graceful wall
budget cannot cover this: the loop's clamp is a BETWEEN-TURNS check, so a step that
hangs inside mount or a wedged browser teardown blows straight past it, which is exactly
what the harness's own error string says ("Hydra's own wall budget did not stop it").

The cadence file frames this as harness legibility, but the harness CANNOT fix it: on a
hard kill there is genuinely nothing to salvage because nothing was ever published. So
the loop publishes its progress-so-far into the session each turn, where the caller (which
still holds the sdk) can read it after a cancellation.

Cheap by construction: one dict assignment per turn, no serialisation, no copy of step
payloads.
"""
from __future__ import annotations

import pytest

from hydra_aci.sdk import HydraSDK


@pytest.mark.asyncio
async def test_progress_is_published_into_the_session_each_turn():
    """The key that survives cancellation must exist and grow as steps complete."""
    from hydra_aci.runtime import orchestrator as om

    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    assert hasattr(orch, "_publish_loop_progress"), (
        "no seam for publishing in-loop progress; a cancelled run still reports steps=0"
    )

    session: dict = {}
    orch._publish_loop_progress(session, [{"tool": "a", "status": "success"}])
    assert session.get(om.LOOP_PROGRESS_KEY), (
        f"nothing published; session keys={list(session)}"
    )
    assert len(session[om.LOOP_PROGRESS_KEY]) == 1

    orch._publish_loop_progress(
        session, [{"tool": "a", "status": "success"}, {"tool": "b", "status": "success"}]
    )
    assert len(session[om.LOOP_PROGRESS_KEY]) == 2, "published progress must grow"
    await sdk.stop()


@pytest.mark.asyncio
async def test_publishing_never_raises_on_a_hostile_session():
    """Losing the run to a bookkeeping error would be worse than losing the record."""
    from hydra_aci.runtime import orchestrator as om

    sdk = HydraSDK()
    orch = om.RuntimeOrchestrator(sdk)
    orch._publish_loop_progress(None, [{"tool": "a"}])          # no session
    orch._publish_loop_progress({}, None)                        # no history
    await sdk.stop()


def test_the_loop_actually_calls_it():
    """Guard: the seam must be wired into the loop, not just defined."""
    import inspect

    from hydra_aci.runtime import orchestrator as om

    src = inspect.getsource(om.RuntimeOrchestrator._agent_loop)
    assert "_publish_loop_progress" in src, (
        "the publisher exists but _agent_loop never calls it"
    )
