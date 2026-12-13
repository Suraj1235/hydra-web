from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from hydra_aci.challenges.credentials import (
    bootstrap_provider_secrets,
    provider_secret_name,
)
from hydra_aci.challenges.engine import ChallengeSolver
from hydra_aci.challenges.models import ChallengeDescriptor, ChallengeKind, SolutionLease
from hydra_aci.heads.head6_vault import SecurityVault


class Provider:
    def __init__(self, name: str, outcome=None, *, delay: float = 0.0) -> None:
        self.name = name
        self.outcome = outcome
        self.delay = delay
        self.keys: list[str] = []

    async def solve(self, descriptor, api_key, *, proxy=None):
        self.keys.append(api_key)
        if self.delay:
            await asyncio.sleep(self.delay)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def config(**values):
    defaults = {
        "captcha_provider": None,
        "captcha_provider_timeout": 0.2,
        "captcha_total_timeout": 0.5,
        "captcha_failure_threshold": 2,
        "captcha_cooldown_seconds": 30.0,
    }
    defaults.update(values)
    return SimpleNamespace(**defaults)


def descriptor() -> ChallengeDescriptor:
    return ChallengeDescriptor(
        kind=ChallengeKind.TURNSTILE,
        page_url="https://example.test/login",
        site_key="0x-key",
    )


@pytest.mark.asyncio
async def test_solver_uses_h6_secrets_and_falls_through_to_next_provider() -> None:
    vault = SecurityVault(key=b"1" * 32)
    vault.set_secret(provider_secret_name("capsolver"), "CAP_CANARY", tool="captcha:capsolver")
    vault.set_secret(provider_secret_name("twocaptcha"), "TWO_CANARY", tool="captcha:twocaptcha")
    first = Provider("capsolver", None)
    second_solution = SolutionLease(
        provider="twocaptcha", task_id="2", values={"token": "TOKEN_CANARY"}
    )
    second = Provider("twocaptcha", second_solution)
    solver = ChallengeSolver([first, second])

    result = await solver.solve(descriptor(), config(), vault=vault)

    assert result is second_solution
    assert first.keys == ["CAP_CANARY"]
    assert second.keys == ["TWO_CANARY"]
    rendered = repr(solver) + repr(result.public_dict())
    assert "CAP_CANARY" not in rendered
    assert "TWO_CANARY" not in rendered
    assert "TOKEN_CANARY" not in rendered


@pytest.mark.asyncio
async def test_solver_preference_moves_configured_provider_to_front() -> None:
    vault = SecurityVault(key=b"2" * 32)
    for name in ("capsolver", "twocaptcha"):
        vault.set_secret(provider_secret_name(name), f"{name}-key", tool=f"captcha:{name}")
    calls: list[str] = []

    class RecordingProvider(Provider):
        async def solve(self, descriptor, api_key, *, proxy=None):
            calls.append(self.name)
            return SolutionLease(provider=self.name, task_id="1", values={"token": "ok"})

    result = await ChallengeSolver(
        [RecordingProvider("capsolver"), RecordingProvider("twocaptcha")]
    ).solve(descriptor(), config(captcha_provider="twocaptcha"), vault=vault)

    assert result is not None
    assert calls == ["twocaptcha"]


@pytest.mark.asyncio
async def test_solver_bounds_each_provider_and_continues_after_timeout() -> None:
    vault = SecurityVault(key=b"3" * 32)
    for name in ("capsolver", "twocaptcha"):
        vault.set_secret(provider_secret_name(name), f"{name}-key", tool=f"captcha:{name}")
    slow = Provider("capsolver", delay=1.0)
    fast = Provider(
        "twocaptcha",
        SolutionLease(provider="twocaptcha", task_id="2", values={"token": "ok"}),
    )

    result = await ChallengeSolver([slow, fast]).solve(
        descriptor(),
        config(captcha_provider_timeout=0.01, captcha_total_timeout=0.2),
        vault=vault,
    )

    assert result is not None
    assert result.provider == "twocaptcha"


@pytest.mark.asyncio
async def test_solver_never_swallows_cancellation() -> None:
    vault = SecurityVault(key=b"4" * 32)
    vault.set_secret(provider_secret_name("capsolver"), "key", tool="captcha:capsolver")
    provider = Provider("capsolver", asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await ChallengeSolver([provider]).solve(descriptor(), config(), vault=vault)


@pytest.mark.asyncio
async def test_solver_opens_circuit_for_repeatedly_failing_provider() -> None:
    vault = SecurityVault(key=b"6" * 32)
    for name in ("capsolver", "twocaptcha"):
        vault.set_secret(provider_secret_name(name), "key", tool=f"captcha:{name}")
    failed = Provider("capsolver", RuntimeError("provider down"))

    class HealthyProvider(Provider):
        async def solve(self, descriptor, api_key, *, proxy=None):
            self.keys.append(api_key)
            return SolutionLease(
                provider=self.name,
                task_id=str(len(self.keys)),
                values={"token": "ok"},
            )

    healthy = HealthyProvider("twocaptcha")
    solver = ChallengeSolver([failed, healthy])
    cfg = config(captcha_failure_threshold=1, captcha_cooldown_seconds=60.0)

    first = await solver.solve(descriptor(), cfg, vault=vault)
    second = await solver.solve(descriptor(), cfg, vault=vault)

    assert first is not None and second is not None
    assert failed.keys == ["key"]
    assert healthy.keys == ["key", "key"]
    assert solver.health()["capsolver"]["circuit"] == "open"


def test_legacy_provider_keys_are_imported_to_h6_then_removed_from_config() -> None:
    # Task 3A: DependencyMode.BUILTIN (the immutable default) now refuses to
    # import a specialized solver-vendor key at all -- pass an explicit
    # AUGMENTED mode to exercise the legacy import-then-clear mechanic this
    # test was written for. See
    # tests/security/test_no_specialized_provider_egress.py for the BUILTIN-
    # mode-refuses coverage.
    from hydra_aci.runtime.dependency_mode import DependencyMode

    vault = SecurityVault(key=b"5" * 32)
    cfg = SimpleNamespace(
        capsolver_api_key="CAP_CANARY",
        twocaptcha_api_key=None,
        capmonster_api_key=None,
        anticaptcha_api_key=None,
        nopecha_api_key=None,
    )

    imported = bootstrap_provider_secrets(vault, cfg, mode=DependencyMode.AUGMENTED)

    assert imported == ["capsolver"]
    assert cfg.capsolver_api_key is None
    assert vault.get_secret(
        provider_secret_name("capsolver"), tool="captcha:capsolver"
    ) == "CAP_CANARY"
    assert "CAP_CANARY" not in repr(cfg)
