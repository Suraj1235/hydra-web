"""Automatic escalation into the logged-in profile browser when a run is walled.

A run that hits an anti-bot wall or a sign-in page cannot get past it by trying
harder anonymously. What gets past it is a browser already signed in (and already
cleared by the site) as a human. Hydra keeps such a profile (see
runtime/profile_browser.py) and reaches it over CDP -- `cdp_url` already threads
end-to-end from mount() to the enclave, so escalation needs no new plumbing on the
hot path.

Every guard here exists so escalation stays an ENHANCEMENT: opt-in, bounded to one
retry, never fired on a healthy run, and never able to turn a good result into a
worse one.
"""
from __future__ import annotations

import importlib

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK


def _orch(profile_dir=None):
    cfg = HydraConfig()
    if profile_dir is not None:
        object.__setattr__(cfg, "persistent_profile_dir", profile_dir)
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(HydraSDK(config=cfg))


WALLED = {"status": "pending_human", "error": {"message": "Challenge blocked action 'click' at pre: datadome"}}
CLEAN = {"status": "completed", "steps": 5, "trace": [{"action": "click"}]}


def test_walled_run_with_a_profile_configured_is_escalatable(tmp_path):
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile(WALLED) is True


def test_no_escalation_without_a_configured_profile():
    """Opt-in: with no profile there is nothing to escalate into."""
    orch = _orch(None)
    assert orch._should_escalate_to_profile(WALLED) is False


def test_no_escalation_for_a_healthy_run(tmp_path):
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile(CLEAN) is False


def test_no_escalation_for_a_plain_failure_that_is_not_a_wall(tmp_path):
    """max_steps_reached is not a wall -- a logged-in browser would not help."""
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile(
        {"status": "max_steps_reached", "steps": 16}
    ) is False


def test_a_pending_human_without_a_challenge_signal_does_not_escalate(tmp_path):
    """A financial/destructive confirmation pause is a HUMAN decision, not a wall."""
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile(
        {"status": "pending_human", "pending": {"reason": "financial confirmation"}}
    ) is False


def test_blocked_status_with_a_challenge_also_escalates(tmp_path):
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile(
        {"status": "blocked", "error": {"message": "challenge: arkose"}}
    ) is True


@pytest.mark.asyncio
async def test_escalation_is_bounded_to_one_retry(tmp_path, monkeypatch):
    """A second wall must NOT trigger a third attempt."""
    orch = _orch(str(tmp_path / "prof"))
    monkeypatch.setattr(
        "hydra_aci.runtime.profile_browser.profile_browser_cdp_url",
        lambda cfg: "http://127.0.0.1:9333",
    )
    attempts = {"n": 0}

    async def retry(*a, **kw):
        attempts["n"] += 1
        return dict(WALLED)  # still walled

    out = await orch._escalate_once(WALLED, retry)
    assert attempts["n"] == 1, "escalation must retry exactly once"
    assert out["status"] == "pending_human"


@pytest.mark.asyncio
async def test_escalation_returns_the_better_outcome(tmp_path, monkeypatch):
    orch = _orch(str(tmp_path / "prof"))
    monkeypatch.setattr(
        "hydra_aci.runtime.profile_browser.profile_browser_cdp_url",
        lambda cfg: "http://127.0.0.1:9333",
    )

    async def retry(*a, **kw):
        return dict(CLEAN)

    out = await orch._escalate_once(WALLED, retry)
    assert out["status"] == "completed"
    assert out.get("escalated_to_profile_browser") is True


@pytest.mark.asyncio
async def test_a_worse_retry_never_replaces_the_original(tmp_path, monkeypatch):
    """Escalation must not be able to make a result worse than not escalating."""
    orch = _orch(str(tmp_path / "prof"))
    monkeypatch.setattr(
        "hydra_aci.runtime.profile_browser.profile_browser_cdp_url",
        lambda cfg: "http://127.0.0.1:9333",
    )

    async def retry(*a, **kw):
        raise RuntimeError("profile browser exploded")

    out = await orch._escalate_once(WALLED, retry)
    assert out is WALLED, "a failed escalation must return the original result"


@pytest.mark.asyncio
async def test_no_browser_available_means_no_escalation(tmp_path, monkeypatch):
    orch = _orch(str(tmp_path / "prof"))
    monkeypatch.setattr(
        "hydra_aci.runtime.profile_browser.profile_browser_cdp_url", lambda cfg: None
    )
    called = {"n": 0}

    async def retry(*a, **kw):
        called["n"] += 1
        return dict(CLEAN)

    out = await orch._escalate_once(WALLED, retry)
    assert called["n"] == 0
    assert out is WALLED


def test_an_immediate_antibot_failure_also_escalates(tmp_path):
    """C18's shape: a 403 anti-bot wall reports `failed` at FETCH, before H7 ever
    sees a page, so it never becomes pending_human. Measured live: status=failed,
    steps=0, browser=True. A logged-in browser is exactly what could get past it."""
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile({
        "status": "failed", "steps": 0,
        "error": {"message": "403 Forbidden (datadome)"},
    }) is True


def test_an_ordinary_failure_with_progress_does_not_escalate(tmp_path):
    """The widening must stay narrow: a run that DID work and then failed is not a
    wall, and re-running it in a profile would just double the wall clock."""
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile({
        "status": "failed", "steps": 7,
        "error": {"message": "403 Forbidden (datadome)"},
    }) is False


def test_an_immediate_failure_without_an_antibot_signal_does_not_escalate(tmp_path):
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile({
        "status": "failed", "steps": 0,
        "error": {"message": "DNS resolution failed"},
    }) is False


def test_a_403_navigation_failure_is_a_wall_signal(tmp_path):
    """The REAL C18 shape, captured live: the message names an HTTP 403 and carries
    no captcha/challenge keyword at all, so a keyword-only signal misses it.
    A door-level 403/429 with zero progress is precisely what a logged-in,
    already-cleared browser could get past."""
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile({
        "status": "failed", "steps": 0,
        "error": {
            "type": "navigation_failed",
            "message": (
                "Navigation to https://www.wine.com/list/wine/7155 returned HTTP 403 "
                "-- this is an error page, not the content you wanted."
            ),
        },
    }) is True


def test_a_404_is_not_a_wall(tmp_path):
    """Missing is not blocked -- a logged-in browser cannot conjure a 404 page."""
    orch = _orch(str(tmp_path / "prof"))
    assert orch._should_escalate_to_profile({
        "status": "failed", "steps": 0,
        "error": {"type": "navigation_failed", "message": "returned HTTP 404"},
    }) is False
