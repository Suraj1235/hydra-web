"""Timeout knobs must be REAL: declared, env-overridable, and single-valued.

Three defects, all "the knob looks tunable but isn't":

1. HYDRA_BROWSER_LAUNCH_TIMEOUT had TWO readers with DIFFERENT defaults --
   config.browser_launch_timeout_seconds (60.0, declared and documented) and
   enclave._browser_launch_timeout() (env or a hardcoded 90). Both live in the launch
   path: enclave.py:847 uses the config field while the bounds added for
   new_context()/new_page() use the function, so the SAME conceptual ceiling was 60
   in one place and 90 in another, and setting the declared knob did not affect the
   function at all.

2. config.recompile_settle_timeout_s -- read via getattr(config, ..., 8.0) in
   sdk.refresh_schemas but never declared, so it is permanently 8.0.

3. config.ax_total_deadline_seconds -- read via getattr(config, ..., ax_timeout*4) in
   head2_compiler but never declared, so it is permanently the fallback.

A phantom knob is worse than no knob: it invites tuning that silently does nothing.
"""
from __future__ import annotations

from hydra_aci.config import HydraConfig
from hydra_aci.enclave import _browser_launch_timeout


def test_launch_timeout_honours_the_declared_config_field():
    cfg = HydraConfig()
    object.__setattr__(cfg, "browser_launch_timeout_seconds", 42.0)
    assert _browser_launch_timeout(cfg) == 42.0, (
        "_browser_launch_timeout ignored the declared config knob -- the launch path "
        "had two different ceilings for the same thing"
    )


def test_launch_timeout_default_is_single_valued():
    """With no override, the function and the config field must AGREE."""
    cfg = HydraConfig()
    assert _browser_launch_timeout(cfg) == cfg.browser_launch_timeout_seconds


def test_launch_timeout_env_override_still_applies(monkeypatch):
    monkeypatch.setenv("HYDRA_BROWSER_LAUNCH_TIMEOUT", "7")
    assert HydraConfig().browser_launch_timeout_seconds == 7.0
    # and with no config supplied, the function still reads the env directly
    assert _browser_launch_timeout() == 7.0


def test_recompile_settle_timeout_is_a_declared_env_overridable_field(monkeypatch):
    assert hasattr(HydraConfig(), "recompile_settle_timeout_s")
    monkeypatch.setenv("HYDRA_RECOMPILE_SETTLE_TIMEOUT", "3.5")
    assert HydraConfig().recompile_settle_timeout_s == 3.5


def test_ax_total_deadline_is_a_declared_env_overridable_field(monkeypatch):
    assert hasattr(HydraConfig(), "ax_total_deadline_seconds")
    monkeypatch.setenv("HYDRA_AX_TOTAL_DEADLINE", "25")
    assert HydraConfig().ax_total_deadline_seconds == 25.0
