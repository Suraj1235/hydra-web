from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hydra_aci.challenges.models import SolutionLease
from hydra_aci.heads.head6_vault import SecurityVault
from hydra_aci.heads.head7_router import HitlRouter


class Page:
    url = "https://example.test/login?token=URL_CANARY"

    async def evaluate(self, _script: str):
        return {
            "url": self.url,
            "signals": ["turnstile"],
            "siteKey": "0x-site-key",
            "action": "login",
            "cData": "opaque-cdata",
        }

    async def query_selector(self, _selector: str):
        return None


class Solver:
    def __init__(self) -> None:
        self.descriptor = None

    async def solve(self, descriptor, config, *, vault, proxy=None):
        self.descriptor = descriptor
        return SolutionLease(
            provider="capsolver",
            task_id="task-1",
            values={"token": "TOKEN_CANARY"},
        )


class Camouflage:
    def __init__(self) -> None:
        self.applied = None

    async def apply_challenge_solution(self, page, descriptor, material):
        self.applied = (page, descriptor, material.values["token"])
        return True


@pytest.mark.asyncio
async def test_router_detects_typed_challenge_solves_and_applies_through_h5() -> None:
    vault = SecurityVault(key=b"6" * 32)
    transient_bundle = AsyncMock(wraps=vault.use_transient_secret_bundle_async)
    vault.use_transient_secret_bundle_async = transient_bundle
    camouflage = Camouflage()
    solver = Solver()
    router = HitlRouter(vault=vault, camouflage=camouflage)
    router.challenge_solver = solver
    config = SimpleNamespace(is_capability_allowed=lambda _domain: True)
    page = Page()

    detected = await router.detect_challenge(page)
    with patch.object(
        SolutionLease,
        "consume",
        side_effect=AssertionError("H7 must consume provider material through H6"),
    ):
        resolved = await router.resolve_challenge(page, detected, config)

    assert detected == "turnstile"
    assert resolved is True
    assert solver.descriptor.kind.value == "turnstile"
    assert solver.descriptor.page_url == "https://example.test/login"
    assert camouflage.applied == (page, solver.descriptor, "TOKEN_CANARY")
    transient_bundle.assert_awaited_once()


@pytest.mark.asyncio
async def test_router_fails_closed_when_h5_cannot_apply_provider_solution() -> None:
    vault = SecurityVault(key=b"7" * 32)
    camouflage = Camouflage()
    solver = Solver()
    router = HitlRouter(vault=vault, camouflage=camouflage)
    router.challenge_solver = solver
    camouflage.apply_challenge_solution = _cannot_apply
    config = SimpleNamespace(is_capability_allowed=lambda _domain: True)

    assert await router.resolve_challenge(Page(), "turnstile", config) is False


@pytest.mark.asyncio
async def test_router_uses_call_scoped_vault_for_transient_solver_output() -> None:
    vault = SecurityVault(key=b"8" * 32)
    camouflage = Camouflage()
    router = HitlRouter(camouflage=camouflage)
    router.challenge_solver = Solver()
    config = SimpleNamespace(is_capability_allowed=lambda _domain: True)

    resolved = await router.resolve_challenge(
        Page(),
        "turnstile",
        config,
        vault=vault,
    )

    assert resolved is True
    assert camouflage.applied is not None


async def _cannot_apply(*_args, **_kwargs) -> bool:
    return False
