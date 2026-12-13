"""A page that was merely slow must not be reported as one Hydra refused.

The mount watchdog exists so a hung launch fails typed instead of hanging the
caller. It raises with:

    {"status": "blocked", "fallback_reason": "mount_watchdog_timeout", ...}

`_browser_nav_error_status_reason` maps `payload_status in {"pending_human",
"blocked"}` to `("blocked", reason, True)`, and `run_contract._map_legacy_status`
turns that into **`RunStatus.BLOCKED`**. That is the same verdict a genuine
policy refusal produces -- an SSRF denial, an egress block, a challenge waiting
on a human.

They are not the same thing, and the difference is the whole point of a typed
outcome. `BLOCKED` tells a calling agent "Hydra refused this on policy grounds":
do not retry, do not route around it, a human or a config change is required. A
host that took longer than the budget is none of those. Retrying it, or trying a
different rung, is exactly the right move -- and a caller told BLOCKED will not.

⚠ The reason field already said `mount_watchdog_timeout`, so the information was
there; the STATUS -- the thing callers branch on -- was wrong. This project has
already paid for that distinction once: `blocked` is reserved for a refusal, and
an unrecognised status deliberately falls closed to it.

⚠ THE BOUND, and it must not move: a real policy denial and a pending-human
challenge STILL report blocked. Widening this to "any BrowserNavigationError is
a failure" would erase the refusal signal that the fail-closed default exists to
protect.
"""

from __future__ import annotations

import asyncio

import pytest

from hydra_aci.runtime.orchestrator import BrowserNavigationError, HydraOrchestrator
from hydra_aci.runtime.run_contract import RunStatus, _map_legacy_status


def _classify(payload: dict) -> tuple[str, str, bool]:
    return HydraOrchestrator._browser_nav_error_status_reason(
        BrowserNavigationError(payload)
    )


async def _trip_the_real_watchdog() -> tuple[str, str, bool]:
    """Drive the ACTUAL watchdog -- a mount that never returns -- and classify
    what it raises, exactly as `run()` does.

    Testing the producer and the classifier as one path is deliberate: the
    defect lived in the handoff between them, and a test aimed at either seam
    alone passes while the pair still disagrees.
    """
    orch = object.__new__(HydraOrchestrator)
    orch._mount_timeout = lambda: 0.01  # type: ignore[method-assign]

    async def _never_returns(*_a: object, **_k: object) -> dict:
        await asyncio.sleep(30)
        raise AssertionError("the watchdog should have fired long before this")

    orch._mount_impl = _never_returns  # type: ignore[method-assign]

    with pytest.raises(BrowserNavigationError) as raised:
        await orch.mount("https://slow.example/")

    return HydraOrchestrator._browser_nav_error_status_reason(raised.value)


@pytest.mark.asyncio
async def test_a_mount_timeout_is_a_failure_not_a_refusal() -> None:
    """THE DEFECT: a slow host and an SSRF refusal were the same verdict."""
    status, reason, blocked = await _trip_the_real_watchdog()

    assert status == "failed", (status, reason)
    assert blocked is False


@pytest.mark.asyncio
async def test_the_timeout_keeps_its_reason() -> None:
    """The cause must survive the reclassification -- a caller that cannot see
    WHY has gained nothing."""
    _status, reason, _blocked = await _trip_the_real_watchdog()

    assert reason == "mount_watchdog_timeout"


@pytest.mark.asyncio
async def test_a_mount_that_returns_in_time_is_untouched() -> None:
    """The common path: the watchdog must be invisible when it does not fire."""
    orch = object.__new__(HydraOrchestrator)
    orch._mount_timeout = lambda: 30.0  # type: ignore[method-assign]

    async def _prompt(*_a: object, **_k: object) -> dict:
        return {"status": "success", "tools": 7}

    orch._mount_impl = _prompt  # type: ignore[method-assign]

    assert await orch.mount("https://fast.example/") == {"status": "success", "tools": 7}


def test_the_public_status_is_no_longer_blocked() -> None:
    """What a calling agent actually branches on."""
    run_status, _recoverable, _token = _map_legacy_status(
        {"status": "failed", "stop_reason": "mount_watchdog_timeout"}
    )

    assert run_status is RunStatus.FAILED
    assert run_status is not RunStatus.BLOCKED


def test_a_policy_denial_is_still_blocked() -> None:
    """THE BOUND. This is the signal `blocked` exists for."""
    status, _reason, blocked = _classify(
        {"status": "blocked", "success": False, "fallback_reason": "policy_denied"}
    )

    assert status == "blocked"
    assert blocked is True


def test_a_challenge_waiting_on_a_human_is_still_blocked() -> None:
    """The other refusal shape: nothing Hydra can do unattended."""
    status, _reason, blocked = _classify(
        {"status": "pending_human", "success": False, "fallback_reason": "challenge"}
    )

    assert status == "blocked"
    assert blocked is True


def test_an_ordinary_navigation_failure_is_unchanged() -> None:
    """The common path must not move."""
    status, reason, blocked = _classify(
        {"status": "failed", "success": False, "fallback_reason": "navigation_failed"}
    )

    assert (status, reason, blocked) == ("failed", "navigation_failed", False)


def test_an_unrecognised_status_still_falls_closed_to_blocked() -> None:
    """The fail-closed default is deliberate and stays: an unknown legacy status
    must never be reported as verified."""
    run_status, _recoverable, _token = _map_legacy_status({"status": "something_new"})

    assert run_status is RunStatus.BLOCKED
