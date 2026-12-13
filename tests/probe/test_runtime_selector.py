"""Task 8 Wave 2 (R agent) — tests for the pure browser engine selection policy.

``select_engine`` never launches anything; it only names a backend from
``hydra_aci.runtime.runtime_selector.VALID_ENGINES`` for the caller
(eventually ``BrowserEnclave``) to act on. These tests exercise the policy
in isolation, using ``available_backends`` to simulate optional-package /
remote-endpoint availability without needing patchright, camoufox, or a
real Browserbase/Lightpanda endpoint installed in the test environment.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pytest

from hydra_aci.runtime.runtime_selector import VALID_ENGINES, select_engine


@dataclass
class _FakeConfig:
    browser_backend: str = "chromium"
    lightpanda_url: Optional[str] = None
    cdp_endpoint: Optional[str] = None


# ---------------------------------------------------------------------------
# Read-only / probe-compatible work -> lightweight engine
# ---------------------------------------------------------------------------


def test_read_only_prefers_lightpanda_when_available():
    engine = select_engine(
        {
            "goal_complexity": "read_only",
            "hostile": False,
            "available_backends": {"chromium", "lightpanda"},
        }
    )
    assert engine == "lightpanda"


def test_probe_compatible_prefers_lightpanda_when_available():
    engine = select_engine(
        {
            "goal_complexity": "probe_compatible",
            "available_backends": {"chromium", "lightpanda"},
        }
    )
    assert engine == "lightpanda"


def test_read_only_falls_back_to_chromium_when_lightpanda_unavailable():
    engine = select_engine(
        {
            "goal_complexity": "read_only",
            "available_backends": {"chromium"},
        }
    )
    assert engine == "chromium"


def test_read_only_without_any_availability_signal_defaults_chromium():
    # No lightpanda_url / available_backends supplied at all -> lightpanda is
    # not "configured", so selection must not claim it's available.
    engine = select_engine({"goal_complexity": "read_only"})
    assert engine == "chromium"


def test_read_only_honors_lightpanda_url_signal_directly():
    engine = select_engine(
        {
            "goal_complexity": "read_only",
            "lightpanda_url": "ws://localhost:9222",
        }
    )
    assert engine == "lightpanda"


# ---------------------------------------------------------------------------
# Interactive / complex interaction -> full local engine (chromium default)
# ---------------------------------------------------------------------------


def test_complex_interaction_defaults_to_chromium():
    engine = select_engine({"goal_complexity": "complex_interaction", "hostile": False})
    assert engine == "chromium"


def test_interactive_defaults_to_chromium():
    engine = select_engine({"goal_complexity": "interactive"})
    assert engine == "chromium"


def test_unspecified_goal_complexity_defaults_to_chromium():
    assert select_engine({}) == "chromium"


# ---------------------------------------------------------------------------
# Hostile sites -> stealth-capable full engine (camoufox > patchright > chromium)
# ---------------------------------------------------------------------------


def test_hostile_prefers_camoufox_when_available():
    engine = select_engine(
        {
            "hostile": True,
            "available_backends": {"chromium", "patchright", "camoufox"},
        }
    )
    assert engine == "camoufox"


def test_hostile_falls_back_to_patchright_when_camoufox_unavailable():
    engine = select_engine(
        {
            "hostile": True,
            "available_backends": {"chromium", "patchright"},
        }
    )
    assert engine == "patchright"


def test_hostile_falls_back_to_chromium_when_no_stealth_engine_available():
    engine = select_engine(
        {
            "hostile": True,
            "available_backends": {"chromium"},
        }
    )
    assert engine == "chromium"


# ---------------------------------------------------------------------------
# Configured-remote / hostile-with-remote-configured -> browserbase
# ---------------------------------------------------------------------------


def test_remote_scale_flag_selects_browserbase_when_configured():
    engine = select_engine(
        {
            "remote_scale": True,
            "browserbase_api_key": "bb_test_key",
        }
    )
    assert engine == "browserbase"


def test_remote_scale_flag_without_key_falls_back_to_chromium():
    engine = select_engine({"remote_scale": True})
    assert engine == "chromium"


def test_hostile_with_browserbase_configured_prefers_browserbase_over_stealth():
    engine = select_engine(
        {
            "hostile": True,
            "browserbase_api_key": "bb_test_key",
            "available_backends": {"chromium", "patchright", "camoufox", "browserbase"},
        }
    )
    assert engine == "browserbase"


def test_hostile_without_browserbase_key_falls_through_to_stealth_engine():
    engine = select_engine(
        {
            "hostile": True,
            "available_backends": {"chromium", "camoufox"},
        }
    )
    assert engine == "camoufox"


# ---------------------------------------------------------------------------
# Explicit override -> always honored (availability-resolved)
# ---------------------------------------------------------------------------


def test_explicit_override_wins_over_goal_complexity():
    engine = select_engine(
        {
            "goal_complexity": "read_only",
            "engine_override": "firefox",
        }
    )
    assert engine == "firefox"


def test_explicit_override_wins_over_hostile():
    engine = select_engine(
        {
            "hostile": True,
            "engine_override": "chromium",
        }
    )
    assert engine == "chromium"


def test_explicit_override_falls_back_when_unavailable():
    engine = select_engine(
        {
            "engine_override": "patchright",
            "available_backends": {"chromium"},
        }
    )
    assert engine == "chromium"


def test_explicit_override_honored_when_available():
    engine = select_engine(
        {
            "engine_override": "camoufox",
            "available_backends": {"chromium", "camoufox"},
        }
    )
    assert engine == "camoufox"


# ---------------------------------------------------------------------------
# config.browser_backend / config.lightpanda_url overrides (config.py:71,75)
# ---------------------------------------------------------------------------


def test_config_browser_backend_override_is_honored():
    config = _FakeConfig(browser_backend="lightpanda", lightpanda_url="ws://localhost:9222")
    engine = select_engine({"goal_complexity": "complex_interaction", "config": config})
    assert engine == "lightpanda"


def test_config_browser_backend_override_falls_back_when_not_configured():
    # browser_backend says lightpanda but no lightpanda_url anywhere -> not
    # available, so selection falls back to chromium rather than lying.
    config = _FakeConfig(browser_backend="lightpanda")
    engine = select_engine({"config": config})
    assert engine == "chromium"


def test_config_default_backend_does_not_suppress_goal_based_policy():
    # browser_backend left at the "chromium" default should NOT be treated
    # as an explicit override — the goal/hostile policy still applies.
    config = _FakeConfig(browser_backend="chromium")
    engine = select_engine(
        {
            "goal_complexity": "read_only",
            "config": config,
            "available_backends": {"chromium", "lightpanda"},
        }
    )
    assert engine == "lightpanda"


def test_engine_override_takes_priority_over_config_backend():
    config = _FakeConfig(browser_backend="lightpanda", lightpanda_url="ws://localhost:9222")
    engine = select_engine({"engine_override": "webkit", "config": config})
    assert engine == "webkit"


def test_config_cdp_endpoint_makes_cdp_available_via_override():
    config = _FakeConfig(browser_backend="cdp", cdp_endpoint="ws://localhost:1234")
    engine = select_engine({"config": config})
    assert engine == "cdp"


# ---------------------------------------------------------------------------
# Result is always a member of VALID_ENGINES
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "context",
    [
        {},
        {"goal_complexity": "read_only"},
        {"goal_complexity": "complex_interaction"},
        {"hostile": True},
        {"remote_scale": True},
        {"engine_override": "not_a_real_engine"},
        {"engine_override": "browserbase"},
    ],
)
def test_result_is_always_a_valid_engine(context):
    assert select_engine(context) in VALID_ENGINES


def test_unknown_engine_override_falls_back_to_chromium():
    engine = select_engine({"engine_override": "not_a_real_engine"})
    assert engine == "chromium"


# ---------------------------------------------------------------------------
# Object-style context (attributes instead of dict keys) is also supported
# ---------------------------------------------------------------------------


class _ObjectContext:
    goal_complexity = "read_only"
    hostile = False
    available_backends = {"chromium", "lightpanda"}


def test_object_style_context_is_supported():
    assert select_engine(_ObjectContext()) == "lightpanda"


# ---------------------------------------------------------------------------
# Wave-0-declared contract tests (kept here so they run un-skipped; mirror
# the (currently module-skipped) assertions in tests/probe/test_probe_loop.py
# so a future unskip cannot silently diverge from this policy).
# ---------------------------------------------------------------------------


def test_wave0_contract_read_only_probe():
    engine = select_engine({"goal_complexity": "read_only", "hostile": False})
    assert engine in {"lightpanda", "chromium"}


def test_wave0_contract_complex_interaction():
    engine = select_engine({"goal_complexity": "complex_interaction", "hostile": False})
    assert engine in {"chromium", "patchright", "camoufox"}
