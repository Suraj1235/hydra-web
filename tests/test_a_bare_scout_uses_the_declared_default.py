"""A literal fallback must not shadow the declared default.

`ProtocolScout.__init__` reads its tunables with
`getattr(config, "<name>", <literal>)`. When `config` is None -- every caller that
builds a scout without one, and every test -- `getattr` returns the LITERAL. So a
literal that disagrees with `HydraConfig`'s declared default silently wins, and
the configuration is a lie for those callers.

MEASURED while briefly raising `scout_max_concurrent` from 3 to 8:

    HydraConfig().scout_max_concurrent      ->  8
    ProtocolScout().max_concurrent          ->  3      # the literal
    ProtocolScout(HydraConfig()).max_...    ->  8

Production passes a config (`sdk.py:389`) so it was unaffected, but every test and
every other caller got a number the configuration never declared. Same shape as a
hardcoded production constant: the code and the config disagreed, and only the
code ran.

⚠ The concurrency raise that exposed this was itself REVERTED -- eight blind
probes starve a slow host's spec fetch (petstore3.swagger.io: 19 API tools -> 0,
A/B/A/B). This test survives the revert because the defect it pins is
independent: it is about the two defaults AGREEING, whatever their value.
"""

from __future__ import annotations

from hydra_aci.config import HydraConfig
from hydra_aci.heads.head1_scout import ProtocolScout

#: Every tunable `ProtocolScout` reads with a literal fallback, and the config
#: attribute it must agree with.
_TUNABLES = (
    ("max_concurrent", "scout_max_concurrent"),
    ("request_timeout", "scout_timeout_seconds"),
    ("max_retries", "scout_max_retries"),
    ("discovery_budget_seconds", "scout_discovery_budget_seconds"),
)


def test_a_bare_scout_agrees_with_the_configuration() -> None:
    """THE MEASURED CASE, generalised to every tunable rather than the one that
    happened to diverge -- the next divergence will be a different field."""
    config = HydraConfig()
    bare = ProtocolScout()

    divergent = [
        (attr, getattr(bare, attr), getattr(config, knob))
        for attr, knob in _TUNABLES
        if getattr(bare, attr) != getattr(config, knob)
    ]

    assert not divergent, (
        "a literal fallback disagrees with the declared default, so a scout "
        f"built without a config uses a number nobody configured: {divergent}"
    )


def test_a_configured_scout_honours_the_configuration() -> None:
    """The other half: passing a config must actually change the tunable, or the
    knob is decorative in the opposite direction."""
    config = HydraConfig()
    config.scout_max_concurrent = 5
    config.scout_max_retries = 3

    scout = ProtocolScout(config)

    assert scout.max_concurrent == 5
    assert scout.max_retries == 3
