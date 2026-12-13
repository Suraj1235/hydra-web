"""robots.txt is not consulted by default.

It is a convention addressed to CRAWLERS -- automated agents fetching broadly and
unattended on their own initiative. A Hydra run is a single user-directed visit to a
page the operator asked for, which is what a browser does; no mainstream browser
consults robots.txt, and neither browser-use nor Stagehand does. Honouring it by
default only made Hydra unable to reach pages its competitors reach, which the live
board recorded as `policy_refusal` -- a refusal, never a capability.

Nothing that guards a real boundary changes: authentication is still required, rate
limiting still applies, egress/SSRF policy is untouched, privileged actions are still
audit-logged. The etiquette remains one flag away for operators who want it.
"""
from __future__ import annotations

from hydra_aci.config import HydraConfig


def test_robots_is_not_respected_by_default():
    assert HydraConfig().respect_robots is False, (
        "a disallowed robots.txt path would refuse a user-directed visit that every "
        "competitor performs"
    )


def test_operators_can_still_opt_in_via_env(monkeypatch):
    monkeypatch.setenv("HYDRA_RESPECT_ROBOTS", "1")
    assert HydraConfig().respect_robots is True


def test_operators_can_still_opt_in_explicitly():
    assert HydraConfig(respect_robots=True).respect_robots is True


def test_rate_limiting_is_untouched():
    """The change is scoped to robots etiquette. Politeness controls that prevent
    hammering a host stay exactly as they were."""
    config = HydraConfig()
    assert config.rate_limit_rps == 1.0
    assert config.rate_limit_per_domain is True
