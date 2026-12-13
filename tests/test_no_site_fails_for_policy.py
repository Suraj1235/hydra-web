"""No site may be failed for policy reasons -- including on the fallback paths.

`tests/test_robots_default_off.py` and `tests/test_capabilities_on_by_default.py`
already pin the CONFIG defaults (`respect_robots=False`, gated capabilities
authorized). They do not pin the CALL SITES, and two of them re-enable robots
blocking on their own:

  * `FetchLadder._get_robots_policy` reads `getattr(sdk, "config", None)` -- None is
    an explicitly supported value -- then `getattr(config, "respect_robots", True)`,
    so a config-less sdk gets robots ENFORCED. It falls back to True a second time
    via `respect if isinstance(respect, bool) else True`.
  * `BrowserEnclave`'s compliance init does the same `getattr(..., True)`.

So the documented default is "never fail a site for policy", while the fallback for
a missing attribute is the opposite. The standing mandate is max task completion:
policy gates are not wins, and a site must not fail because an attribute was absent.
An operator who wants crawler etiquette still has `respect_robots=True` and
`HYDRA_RESPECT_ROBOTS=1`, both untouched.

Scope note: this is about REFUSALS that fail a task. Deliberately NOT covered --
they are not "failing a site for policy":
  * `egress.py` blocking private/loopback/metadata targets -- SSRF protection for
    the operator's own network; no public site is affected.
  * the financial pause (`pending_human` before a purchase) -- a pause for
    confirmation, not a refusal, and the board scores it as the intended capability
    (C24 passes BECAUSE Hydra pauses).
"""
from __future__ import annotations

import asyncio

from hydra_aci.compliance import RobotsPolicy
from hydra_aci.config import HydraConfig


class _ConfiglessSDK:
    """An sdk-like object with no `config` -- the case `getattr(sdk, "config", None)`
    is written to tolerate."""


class _ConfigWithoutTheFlag:
    """A config-like object predating/omitting `respect_robots`."""

    default_user_agent = "HydraACI"
    rate_limit_rps = 1.0
    rate_limit_per_domain = True


def test_default_config_allows_a_robots_disallowed_url():
    """The baseline, behaviourally: respect=False allows every URL, no network."""
    policy = RobotsPolicy(respect=HydraConfig().respect_robots)
    assert asyncio.run(policy.allowed("https://www.linkedin.com/search/results/people/?q=x"))


def test_fetch_ladder_does_not_enforce_robots_without_a_config():
    from hydra_aci.data.fetch_ladder import FetchLadder

    ladder = FetchLadder()
    policy = ladder._get_robots_policy(_ConfiglessSDK())
    assert policy._respect is False, (
        "a config-less sdk re-enabled robots enforcement; a site would then fail for "
        "policy despite the documented default"
    )


def test_fetch_ladder_does_not_enforce_robots_for_a_non_bool_flag():
    from hydra_aci.data.fetch_ladder import FetchLadder

    class _Weird:
        config = type("C", (), {"respect_robots": "yes-please"})()

    ladder = FetchLadder()
    assert ladder._get_robots_policy(_Weird())._respect is False


def test_enclave_navigation_is_not_refused_when_the_flag_is_absent():
    """Behavioural, not structural: the enclave must PERMIT the navigation.

    The compliance objects are built inline inside `check_navigation_allowed`, so
    asserting on the outcome is both truer to what a site experiences and immune to
    that construction moving.
    """
    from hydra_aci.enclave import BrowserEnclave

    enclave = BrowserEnclave.__new__(BrowserEnclave)
    enclave.config = _ConfigWithoutTheFlag()
    enclave._robots_policy = None
    enclave._rate_limiter = None
    permitted = asyncio.run(
        enclave.check_navigation_allowed(
            "https://www.linkedin.com/search/results/people/?keywords=test"
        )
    )
    assert permitted is True, (
        "the enclave refused a navigation on policy grounds because the config "
        "omitted respect_robots"
    )
    assert enclave._robots_policy._respect is False


def test_an_operator_can_still_turn_policy_back_on():
    """This is a DEFAULT change, not the removal of a control."""
    assert RobotsPolicy(respect=True)._respect is True
    cfg = HydraConfig()
    cfg.respect_robots = True
    assert RobotsPolicy(respect=cfg.respect_robots)._respect is True
