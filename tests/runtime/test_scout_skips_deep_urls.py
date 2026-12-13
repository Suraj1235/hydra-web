"""The ~18s domain-root scout must not run for a DEEP url.

`_scout_worth_attempting` already skips the sweep for action goals. It still runs for
every read/informational goal "on any URL" -- and on a deep url that is 18s spent
describing the wrong page, because the scout fetches the DOMAIN ROOT, not the target.

Measured directly (three separate `sdk._scout` calls, fresh archive, timed):

  target                                        wall    useful output
  api.github.com/repos/python/cpython           19.0s   NOTHING
  linkedin.com/jobs/search?keywords=...         18.7s   NOTHING
  python.org/            (bare domain)          18.4s   app_data_sources -> JSON-LD
                                                        + fallback_tools app_data_json_ld

All three hit the ceiling with discovery_reports status=partial,
reason=wall_clock_budget_exceeded. For the two DEEP urls every productive field --
api_found, api_type, api_schema, sitemaps, sitemap_urls, link_header_specs,
html_spec_refs, llms_txt_refs, app_data_sources, fallback_tools -- came back empty or
false. The bare domain was the only one that produced a usable tool, and it produced
it from the page the scout actually fetched.

So this is structural rather than a sampling accident: on a deep url the scout probes
`https://host/.well-known/...` and reads the root document, neither of which is the
target. C1 therefore cannot be passing BECAUSE of the scout -- its scout output is
empty -- so skipping it cannot change the verdict, only the clock.

Live C23 is the shape this pays off on: 1 step, ~57-75s wall, of which ~18s was this.
"""
from __future__ import annotations

from hydra_aci.runtime.orchestrator import RuntimeOrchestrator

_READ_GOAL = "what is the latest stable python version according to this page"
_ACTION_GOAL = "log in and check out the item in the cart"


def test_deep_url_read_goal_skips_the_domain_root_scout():
    assert not RuntimeOrchestrator._scout_worth_attempting(
        "https://api.github.com/repos/python/cpython", _READ_GOAL
    ), "a deep url still paid the 18s domain-root sweep that returns nothing for it"


def test_deep_url_with_only_a_query_string_also_skips():
    """LinkedIn's shape: path plus query. The query is what makes it page-specific."""
    assert not RuntimeOrchestrator._scout_worth_attempting(
        "https://www.linkedin.com/jobs/search?keywords=python%20developer&location=India",
        _READ_GOAL,
    )


def test_bare_domain_read_goal_still_scouts():
    """The case that MEASURABLY pays: python.org's root carried the JSON-LD that
    became the app_data_json_ld tool. Skipping here would cost real capability."""
    assert RuntimeOrchestrator._scout_worth_attempting("https://www.python.org/", _READ_GOAL)
    assert RuntimeOrchestrator._scout_worth_attempting("https://news.ycombinator.com", _READ_GOAL)


def test_action_goals_still_skip_everywhere():
    """Pre-existing behaviour must be untouched, bare or deep."""
    assert not RuntimeOrchestrator._scout_worth_attempting("https://www.saucedemo.com", _ACTION_GOAL)
    assert not RuntimeOrchestrator._scout_worth_attempting(
        "https://en.wikipedia.org/wiki/Sandbox", _ACTION_GOAL
    )


def test_a_trailing_slash_is_not_a_deep_path():
    """`https://host/` is the root document -- the case that pays -- so it must scout."""
    assert RuntimeOrchestrator._scout_worth_attempting("https://example.com/", _READ_GOAL)
    assert RuntimeOrchestrator._scout_worth_attempting("https://example.com", _READ_GOAL)


def test_a_malformed_target_still_scouts():
    """Never let a parse failure silently disable structured-first discovery."""
    assert RuntimeOrchestrator._scout_worth_attempting("", _READ_GOAL)
    assert RuntimeOrchestrator._scout_worth_attempting("not a url", _READ_GOAL)
