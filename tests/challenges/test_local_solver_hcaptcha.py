"""Typed outcomes for the keyless local challenge solver."""
from types import SimpleNamespace

import pytest

from hydra_aci.challenges.local import local_solver
from hydra_aci.challenges.local import LocalChallengeSolver


def _desc(kind_value: str) -> SimpleNamespace:
    return SimpleNamespace(kind=SimpleNamespace(value=kind_value))


@pytest.mark.asyncio
async def test_hcaptcha_declines_honestly_without_dep_or_on_failure():
    # The package is not provisioned in the hermetic environment, so the local
    # route must ask for a human instead of collapsing every decline to False.
    solver = LocalChallengeSolver()
    camouflage = SimpleNamespace(govern_page_actions=lambda page: page)

    out = await solver.solve_on_page(
        SimpleNamespace(), _desc("hcaptcha"), camouflage
    )

    assert out is local_solver.LocalChallengeOutcome.HUMAN_REQUIRED
    assert bool(out) is False


@pytest.mark.asyncio
async def test_hcaptcha_kind_dispatches_to_hcaptcha_solver(monkeypatch):
    solver = LocalChallengeSolver()
    seen = {}

    async def fake_hc(page, camouflage):
        seen["called"] = True
        return local_solver.LocalChallengeOutcome.SOLVED

    monkeypatch.setattr(solver, "_hcaptcha_challenger", fake_hc)
    out = await solver.solve_on_page(
        SimpleNamespace(), _desc("hcaptcha"), SimpleNamespace()
    )
    assert out is local_solver.LocalChallengeOutcome.SOLVED
    assert bool(out) is True
    assert seen.get("called") is True


@pytest.mark.asyncio
async def test_recaptcha_v2_still_routes_to_audio(monkeypatch):
    solver = LocalChallengeSolver()
    seen = {}

    async def fake_audio(page, cam):
        seen["audio"] = True
        return local_solver.LocalChallengeOutcome.SOLVED

    monkeypatch.setattr(solver, "_recaptcha_v2_audio", fake_audio)
    out = await solver.solve_on_page(
        SimpleNamespace(), _desc("recaptcha_v2"), SimpleNamespace()
    )
    assert out is local_solver.LocalChallengeOutcome.SOLVED
    assert bool(out) is True
    assert seen.get("audio") is True


@pytest.mark.asyncio
async def test_arkose_and_unknown_decline():
    solver = LocalChallengeSolver()
    for kind in ("arkose", "datadome", "geetest_v4", "unknown"):
        out = await solver.solve_on_page(SimpleNamespace(), _desc(kind))
        assert out is local_solver.LocalChallengeOutcome.UNSUPPORTED
        assert bool(out) is False
