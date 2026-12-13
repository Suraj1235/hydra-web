from __future__ import annotations

from dataclasses import dataclass

from hydra_aci.runtime.runtime_selector import select_engine


@dataclass
class Config:
    browser_backend: str = "chromium"
    stealth_mode: bool = False
    stealth_preferred: bool = True
    lightpanda_url: str | None = None
    cdp_endpoint: str | None = None


def test_default_policy_prefers_patchright_over_standard_browser() -> None:
    assert select_engine(
        {
            "config": Config(),
            "goal_complexity": "interactive",
            "available_backends": {"chromium", "patchright"},
        }
    ) == "patchright"


def test_default_policy_prefers_patchright_so_the_cdp_compile_survives() -> None:
    """Default (stealth PREFERRED, no observed hostility) must pick the
    CDP-capable stealth engine.

    Was: camoufox. But camoufox is a Firefox fork and Playwright's CDP endpoint is
    Chromium-only, so Head 2's `Accessibility.getFullAXTree` failed on EVERY
    browser mount and compiled an empty stub tree -- the driver got a degraded
    tool menu on every interactive class (observed live: books.toscrape logged
    "CDP session is only available in Chromium" -> "compiling to an EMPTY stub
    tree"). Patchright is a patched Chromium: same anti-detection intent, working
    CDP. Maximum-evasion camoufox is still chosen the moment hostility is actually
    observed -- see test_hostile_prefers_camoufox_when_available."""
    assert select_engine(
        {
            "config": Config(),
            "goal_complexity": "read_only",
            "available_backends": {"chromium", "patchright", "camoufox", "lightpanda"},
        }
    ) == "patchright"


def test_observed_hostility_still_takes_camoufox_max_evasion() -> None:
    """The CDP-first default must NOT weaken evasion where it matters: once H7 has
    seen anti-automation signals, camoufox's engine-level fingerprint spoofing
    wins again even though it costs the CDP compile."""
    assert select_engine(
        {
            "config": Config(),
            "hostile": True,
            "goal_complexity": "interactive",
            "available_backends": {"chromium", "patchright", "camoufox"},
        }
    ) == "camoufox"


def test_standard_browser_is_an_autonomous_fallback_when_stealth_is_unavailable() -> None:
    assert select_engine(
        {
            "config": Config(),
            "goal_complexity": "interactive",
            "available_backends": {"chromium"},
        }
    ) == "chromium"


def test_operator_can_disable_stealth_preference_without_disabling_autonomy() -> None:
    config = Config(stealth_preferred=False)
    assert select_engine(
        {
            "config": config,
            "goal_complexity": "read_only",
            "available_backends": {"chromium", "lightpanda", "camoufox"},
        }
    ) == "lightpanda"

