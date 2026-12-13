"""Hydra could not go back.

"Open the third result, then go back and try the second" is one of the most
ordinary things anyone does on the web, and there was no action for it: the
executor dispatched navigate/click/type/scroll/... and nothing else, so the only
way back was to re-navigate by URL -- which loses POST results, scroll position
and any state the previous page held, and is impossible at all when the previous
page's URL was never seen (a form POST, a redirect chain, a search result page
reached by clicking).

The browser already keeps this history. Nothing was asking it for it.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.heads.head4_schema import _CONTROL_PRIMITIVE_TOOLS


def _primitive(action: str) -> dict:
    for tool in _CONTROL_PRIMITIVE_TOOLS:
        if (tool.get("meta") or {}).get("action") == action:
            return tool
    raise AssertionError(f"no control primitive compiles the {action!r} action")


def test_go_back_and_forward_are_offered_as_tools():
    back = _primitive("go_back")
    forward = _primitive("go_forward")

    assert "back" in back["description"].lower()
    # Page-independent: they stay valid whatever the page shows, so they must be
    # reserved rather than ranked against goal-term overlap like a page element.
    assert back["meta"]["always_available"] is True
    assert forward["meta"]["always_available"] is True


@pytest.mark.asyncio
async def test_go_back_uses_the_browsers_own_history():
    from hydra_aci.action_executor import ActionExecutor

    page = MagicMock()
    page.go_back = AsyncMock()
    page.url = "https://example.com/results?q=hydra"

    result = await ActionExecutor(MagicMock())._go_back(page, {})

    page.go_back.assert_awaited_once()
    assert result["success"] is True
    # Where it LANDED -- the same rule navigate follows, because going back one
    # entry can land anywhere a redirect chain decides.
    assert result["url"] == "https://example.com/results?q=hydra"


@pytest.mark.asyncio
async def test_going_back_past_the_first_page_is_reported_not_crashed():
    """Playwright returns None when there is nothing to go back to. Reporting
    success there would tell the driver it had moved when it had not, and the
    repeat-action guard would then see a "successful" no-op forever."""
    from hydra_aci.action_executor import ActionExecutor

    page = MagicMock()
    page.go_back = AsyncMock(return_value=None)
    page.url = "https://example.com/start"

    result = await ActionExecutor(MagicMock())._go_back(page, {})

    assert result["success"] is False
    assert "history" in result["error"].lower()


@pytest.mark.asyncio
async def test_go_forward_is_the_same_capability_in_the_other_direction():
    from hydra_aci.action_executor import ActionExecutor

    page = MagicMock()
    page.go_forward = AsyncMock()
    page.url = "https://example.com/next"

    result = await ActionExecutor(MagicMock())._go_forward(page, {})

    page.go_forward.assert_awaited_once()
    assert result["success"] is True and result["url"] == "https://example.com/next"


def test_the_tool_can_actually_be_bound_and_not_just_offered():
    """A tool the compiler emits but the binding layer refuses is worse than no
    tool: `_BROWSER_ACTIONS` decides whether an action can become a
    BrowserBinding at all, and anything missing from it raises "unsupported
    legacy action" at execution time -- after the driver has already chosen it.
    """
    from hydra_aci.runtime.bindings import executable_from_legacy_tool

    for action in ("go_back", "go_forward"):
        binding = executable_from_legacy_tool(
            {"name": action, "meta": {"action": action}},
            namespace="test",
            origin="https://example.com",
        )
        assert binding is not None, f"{action} compiles to a tool nothing can execute"


def test_history_navigation_is_a_read_only_side_effect():
    """Going back re-displays a page already visited; classifying it as a write
    would make the safety gate refuse an ordinary navigation."""
    from hydra_aci.side_effects import classify_tool_operation

    assert classify_tool_operation({"action": "go_back"}).value == "read_only"
    assert classify_tool_operation({"action": "go_forward"}).value == "read_only"
