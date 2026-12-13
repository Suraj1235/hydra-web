"""A compare-across-platforms goal must SHOW the driver the other platforms.

Live, the flight case ("cheapest Air India VTZ->DEL, check more than one booking
platform, compare the fares") resolved five platforms -- and the driver never
opened a second one. It called static_data_query three times against a single
schedule page with no fares and gave up.

The reason is not a missing tool: a browserless mount exposes `read_web_page`, and
the doctrine already says to use it for a second source. The reason is that
`alternate_destinations` lived only in orchestrator.py -- `_build_prompt(goal,
tools, history)` never receives it, so the driver had no idea the other platforms
existed. It cannot compare what it was never shown.

The tool list IS the driver's menu, so the alternates belong in the menu entry that
can open them.
"""
from __future__ import annotations

import importlib

from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK


def _orch():
    mod = importlib.import_module("hydra_aci.runtime.orchestrator")
    return mod.RuntimeOrchestrator(HydraSDK(config=HydraConfig()))


def _tools():
    return [
        {"name": "direct_fetch_data", "description": "search the mounted page",
         "meta": {"action": "static_data_query"}},
        {"name": "read_web_page", "description": "Read a DIFFERENT url.",
         "meta": {"action": "web_read"}},
    ]


def test_alternates_are_named_in_the_read_tool_the_driver_can_see():
    orch = _orch()
    tools = _tools()
    orch._offer_alternate_destinations(
        tools, ["https://www.goibibo.com/flights", "https://www.kayak.com/flights"]
    )
    read = next(t for t in tools if t["name"] == "read_web_page")
    assert "goibibo.com" in read["description"]
    assert "kayak.com" in read["description"]


def test_the_other_tools_are_untouched():
    orch = _orch()
    tools = _tools()
    before = tools[0]["description"]
    orch._offer_alternate_destinations(tools, ["https://www.goibibo.com/flights"])
    assert tools[0]["description"] == before


def test_no_alternates_changes_nothing():
    orch = _orch()
    tools = _tools()
    before = [dict(t) for t in tools]
    orch._offer_alternate_destinations(tools, [])
    assert tools == before


def test_a_missing_read_tool_is_not_an_error():
    """A browser-only catalog may not carry read_web_page -- must not raise."""
    orch = _orch()
    tools = [{"name": "click_x", "description": "click", "meta": {"action": "click"}}]
    orch._offer_alternate_destinations(tools, ["https://a.example"])
    assert tools[0]["description"] == "click"


def test_the_offer_is_bounded():
    """Ten platforms must not bloat every prompt."""
    orch = _orch()
    tools = _tools()
    orch._offer_alternate_destinations(
        tools, [f"https://site{i}.example/x" for i in range(10)]
    )
    read = next(t for t in tools if t["name"] == "read_web_page")
    assert read["description"].count("https://") <= 4


def test_doctrine_tells_the_driver_to_read_more_than_one_source():
    from hydra_aci.config import load_doctrine_text

    text = load_doctrine_text().lower()
    assert "compare" in text
    assert "more than one" in text or "second source" in text
