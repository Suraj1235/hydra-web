"""A degenerate cached profile must not suppress a real mount forever.

The H8 profile cache is keyed by DOMAIN, and a cache hit deliberately skips
_launch() entirely ("a cache hit needs no browser"). That is right for a rich
profile and wrong for a degenerate one.

Live, this cost a whole capability. Before the SPA-shell fix, kayak.co.in mounted
browserlessly and cached a profile with ONE tool. Afterwards `_looks_like_spa`
correctly rejected the shell and `_direct_structured_fetch` returned None -- yet
every later mount STILL returned 1 tool with no browser, because the poisoned
cache short-circuited ahead of the fix. Proven by running the identical mount
against a fresh archive: 71 tools and a real browser page.

So a cached profile carrying no usable page tools must be ignored rather than
served: the cost of re-mounting is one mount, the cost of serving it is that the
domain can never work again.
"""
from __future__ import annotations


from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK


def _sdk() -> HydraSDK:
    return HydraSDK(config=HydraConfig())


def _tool(name: str, action: str) -> dict:
    return {"name": name, "description": name, "meta": {"action": action}}


def test_a_profile_with_no_page_tools_is_rejected():
    """Only helpers cached -> the page contributed nothing -> re-mount."""
    sdk = _sdk()
    helpers_only = [_tool("read_web_page", "web_read")]
    assert sdk._cached_tools_are_usable(helpers_only) is False


def test_an_empty_profile_is_rejected():
    sdk = _sdk()
    assert sdk._cached_tools_are_usable([]) is False
    assert sdk._cached_tools_are_usable(None) is False


def test_a_real_profile_is_still_served():
    """The common path must be untouched -- this is the whole point of the cache."""
    sdk = _sdk()
    real = [
        _tool("search_flights", "type"),
        _tool("click_results", "click"),
        _tool("read_web_page", "web_read"),
    ]
    assert sdk._cached_tools_are_usable(real) is True


def test_a_single_page_derived_tool_is_enough():
    """Not a quality bar -- only a check that the page contributed something."""
    sdk = _sdk()
    assert sdk._cached_tools_are_usable([_tool("direct_fetch_data", "static_data_query")]) is True


def test_malformed_entries_do_not_raise():
    sdk = _sdk()
    assert sdk._cached_tools_are_usable([None, "nonsense", {}]) is False
