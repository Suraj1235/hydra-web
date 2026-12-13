"""Task 0 regression: probe navigation fails CLOSED (plan.md boundary
invariant -- H5 is the ONLY owner of browser navigation).

``hydra_aci.probe._perform_navigate``/``run_probe_loop`` must never promote a
capability, and must never call a bare ``page.goto`` escape hatch, when:
  (a) ``session["camouflage"]`` is absent,
  (b) ``camouflage.human_navigate`` is missing/not callable (malformed H5),
  (c) ``is_probe_action_permitted("navigate")`` returns False (policy denial).

In every case a bare ``page.goto`` mock must never be invoked, and
``stop_reason`` must signal the refusal rather than silently proceeding as if
navigation had succeeded.
"""
from __future__ import annotations

from unittest.mock import Mock

import hydra_aci.probe as probe_module
from hydra_aci.probe import ProbeBudget, run_probe_loop

from tests.probe.xhr_fixture import FakePage


def _make_session(*, camouflage=None, include_camouflage_key: bool = True) -> dict:
    session: dict = {
        "capabilities": [],
        "route_plan": {"route": None},
        "target": "https://spa.example",
    }
    if include_camouflage_key:
        session["camouflage"] = camouflage
    return session


def _budget() -> ProbeBudget:
    return ProbeBudget(seconds=30, max_actions=5, max_requests=50)


def test_navigation_refuses_when_camouflage_absent():
    page = FakePage(url="https://spa.example/app")
    page.goto = Mock()
    session = _make_session(include_camouflage_key=False)
    session["page"] = page

    result = run_probe_loop("https://spa.example", session, _budget())

    page.goto.assert_not_called()
    assert result.stop_reason == "h5_unavailable"
    assert result.direct_capabilities == []
    assert session["capabilities"] == []


def test_navigation_refuses_when_human_navigate_missing():
    page = FakePage(url="https://spa.example/app")
    page.goto = Mock()

    class _MalformedCamouflage:
        """Has no human_navigate attribute at all."""

    session = _make_session(camouflage=_MalformedCamouflage())
    session["page"] = page

    result = run_probe_loop("https://spa.example", session, _budget())

    page.goto.assert_not_called()
    assert result.stop_reason == "h5_unavailable"
    assert result.direct_capabilities == []
    assert session["capabilities"] == []


def test_navigation_refuses_when_human_navigate_not_callable():
    page = FakePage(url="https://spa.example/app")
    page.goto = Mock()

    class _MalformedCamouflage2:
        human_navigate = None  # present but not callable

    session = _make_session(camouflage=_MalformedCamouflage2())
    session["page"] = page

    result = run_probe_loop("https://spa.example", session, _budget())

    page.goto.assert_not_called()
    assert result.stop_reason == "h5_unavailable"
    assert result.direct_capabilities == []
    assert session["capabilities"] == []


def test_navigation_refuses_when_policy_denies(monkeypatch):
    page = FakePage(url="https://spa.example/app")
    page.goto = Mock()

    class _WorkingCamouflage:
        async def human_navigate(self, page, url):  # pragma: no cover - must never run
            raise AssertionError(
                "human_navigate must never be called once "
                "is_probe_action_permitted('navigate') denies the action"
            )

    monkeypatch.setattr(probe_module, "is_probe_action_permitted", lambda *a, **k: False)

    session = _make_session(camouflage=_WorkingCamouflage())
    session["page"] = page

    result = run_probe_loop("https://spa.example", session, _budget())

    page.goto.assert_not_called()
    assert result.stop_reason == "policy_denied"
    assert result.direct_capabilities == []
    assert session["capabilities"] == []
