"""ITEM 63 -- ARCHIVE WARMTH MUST NOT BE A HIDDEN VARIABLE IN A RUN RESULT.

Board 19 vs board 18 proved that H8 warmth alone flips a benchmark class (C2
went `dump_grep` -> `answered` on ARCHIVE WARMTH with no capability code changed
between the boards). That makes "which archive db, and did it already know this
domain" an independent variable in every number this project reports -- and
nothing in a run result named it. MEASURED before this change:

    grep -rn "archive_state" .        ->  0 hits, repo-wide

So a caller holding a result could not tell a cold run from a warm one, and two
runs whose only difference was a warm profile were indistinguishable on paper.

THE BOUND: this is REPORTING ONLY. It must not change control flow, must not
change any other key, and must never raise out of the boundary that promises it
never raises. And warmth is measured at run ENTRY -- a run that saves its own
profile on the way out must still report itself cold, or the field would be
tautologically warm and worth nothing.
"""

from __future__ import annotations

import importlib
from unittest.mock import AsyncMock

import pytest

from hydra_aci.egress import EgressDecision, EgressDenied, EgressReason
from hydra_aci.sdk import HydraSDK


orchestrator_module = importlib.import_module("hydra_aci.runtime.orchestrator")


MOUNTED = {
    "session_id": "archive-state-session",
    "status": "mounted",
    "route_plan": {"primary": None, "fallbacks": [], "runtime_fallbacks": []},
    "browser_launched": False,
}

_LOOP_RESULT = {
    "session_id": "archive-state-session",
    "status": "completed",
    "stop_reason": None,
    "steps": 1,
    "trace": [],
    "results": [{"answer": "ok"}],
    "catalog_id": None,
    "route_plan": {"primary": None, "fallbacks": [], "runtime_fallbacks": []},
    "browser_launched": False,
    "verification": {"status": "passed", "passed": True, "reason": "ok", "evidence": {}},
    "run_id": "archive-state-run",
    "run_status": "verified",
    "answer": "ok",
    "data": None,
    "destinations": (),
    "provenance": (),
    "route_summary": {},
    "recoverable": False,
    "resume_token": None,
    "error": None,
}

TARGET = "https://archive-state.test/page"
DOMAIN = "archive-state.test"


def _orch(sdk, loop_result=None):
    orch = orchestrator_module.RuntimeOrchestrator(sdk)
    orch.mount = AsyncMock(return_value=dict(MOUNTED))
    orch._agent_loop = AsyncMock(return_value=dict(loop_result or _LOOP_RESULT))
    return orch


def _warm_the_archive(sdk, domain: str = DOMAIN) -> None:
    sdk.archive.save_profile(
        domain,
        "fingerprint-1",
        {"role": "Root", "name": "", "children": []},
        [{"name": "read_page", "meta": {"action": "web_read"}}],
        [],
    )


@pytest.mark.asyncio
async def test_a_cold_run_names_its_archive_and_says_it_was_cold() -> None:
    """THE DEFECT: the result never named the db or the warmth it ran under."""
    sdk = HydraSDK()
    orch = _orch(sdk)
    try:
        result = await orch.run("read the page", TARGET)
    finally:
        await sdk.stop()

    state = result.get("archive_state")
    assert isinstance(state, dict), "every run result must name the archive it ran under"
    assert state["db_path"] == str(sdk.config.archive_db_path)
    assert state["domain"] == DOMAIN
    assert state["checked"] == "domain"
    assert state["warm"] is False, "a fresh pinned db is COLD and must say so"


@pytest.mark.asyncio
async def test_a_warm_domain_is_reported_warm() -> None:
    sdk = HydraSDK()
    _warm_the_archive(sdk)
    orch = _orch(sdk)
    try:
        result = await orch.run("read the page", TARGET)
    finally:
        await sdk.stop()

    state = result["archive_state"]
    assert state["warm"] is True
    assert state["domain"] == DOMAIN
    assert state["db_path"] == str(sdk.config.archive_db_path)


@pytest.mark.asyncio
async def test_warmth_is_measured_at_entry_not_at_exit() -> None:
    """A run that warms the archive ITSELF must still report itself cold.

    Measured at exit, the field would read `warm: True` for every run that saved
    a profile -- tautologically warm, and useless as the independent variable it
    exists to expose.
    """
    sdk = HydraSDK()
    orch = _orch(sdk)

    async def _loop_that_warms(*a, **kw):
        _warm_the_archive(sdk)
        return dict(_LOOP_RESULT)

    orch._agent_loop = _loop_that_warms
    try:
        first = await orch.run("read the page", TARGET)
        second = await orch.run("read the page", TARGET)
    finally:
        await sdk.stop()

    assert first["archive_state"]["warm"] is False, "the run's OWN write must not warm it"
    assert second["archive_state"]["warm"] is True, "the NEXT run is genuinely warm"


@pytest.mark.asyncio
async def test_the_policy_denied_exit_carries_archive_state_too() -> None:
    """Every exit of run(), including the fail-closed one, is a run RESULT.

    Also pins the positional-RunRequest call shape: `run(RunRequest(...))` lands
    the request in `goal` with `target=None`, so the entry-side domain must come
    from the ONE normalizer, not from the `target` parameter.
    """
    sdk = HydraSDK()
    _warm_the_archive(sdk)
    orch = _orch(sdk)

    denial = EgressDenied(
        EgressDecision(
            False,
            EgressReason.DNS_FAILURE,
            TARGET,
            host=DOMAIN,
            detail="DNS resolution failed",
        )
    )

    async def _denying_mount(target, goal=None, probe=None, **kw):
        raise denial

    orch.mount = _denying_mount
    try:
        result = await orch.run(
            orchestrator_module.RunRequest(goal="read the page", target=TARGET)
        )
    finally:
        await sdk.stop()

    assert result["stop_reason"] == "policy_denied", "the refusal itself is unchanged"
    state = result["archive_state"]
    assert state["domain"] == DOMAIN, "the domain comes from the normalized request"
    assert state["warm"] is True


@pytest.mark.asyncio
async def test_an_unavailable_archive_is_reported_not_guessed() -> None:
    """Silent wrongness is the worst outcome: unknown warmth says UNKNOWN."""
    sdk = HydraSDK()
    orch = _orch(sdk)
    real_archive = sdk.archive
    sdk.archive = None  # type: ignore[assignment]
    try:
        result = await orch.run("read the page", TARGET)
    finally:
        sdk.archive = real_archive
        await sdk.stop()

    state = result["archive_state"]
    assert state["warm"] is None, "no archive means UNKNOWN warmth, never False"
    assert state["checked"] == "unavailable"
    assert result["status"], "the run itself is unaffected by a reporting miss"


@pytest.mark.asyncio
async def test_stamping_adds_exactly_one_key_and_changes_nothing_else() -> None:
    """REPORTING ONLY: no other key of the result may move."""
    sdk = HydraSDK()
    orch = _orch(sdk)
    try:
        result = await orch.run("read the page", TARGET)
    finally:
        await sdk.stop()

    without = {k: v for k, v in result.items() if k != "archive_state"}
    baseline = dict(_LOOP_RESULT)
    for key, value in baseline.items():
        if key in ("route_plan", "destinations", "provenance", "route_summary"):
            continue
        assert without.get(key) == value, f"{key} must be untouched by the stamp"
