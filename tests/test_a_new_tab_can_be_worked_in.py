"""C-INTERACT 4d (FORM-22, NAV-19): follow a link that opens a tab, and keep working.

"Click the link, then carry on in the tab it opened" is an ordinary thing to do
on the web, and there was no action for it. Head 3 already OBSERVES popups
(``head3_sniffer.py``); the executor simply could not act inside one, so any
flow that opened a tab stopped there -- the agent kept driving the ORIGINAL page
while the answer sat in a tab it could see and not touch.

The subtle half is ownership. ``ActionExecutor.execute`` is handed the page by
the caller, which reads it from the session's enclave (``sdk.py``: ``page =
getattr(enclave, "page", None)``). So a switch that only changed a local
variable would LOOK like it worked and the very next action would silently run
on the old tab -- a confident wrong answer, which is the worst outcome
available. Hence: no enclave, no switch, said out loud.
"""
from __future__ import annotations

import pytest

from hydra_aci.action_executor import _BROWSER_ACTIONS as EXECUTOR_ACTIONS
from hydra_aci.action_executor import ActionExecutor
from hydra_aci.heads.head4_schema import _CONTROL_PRIMITIVE_TOOLS
from hydra_aci.runtime.bindings import _BROWSER_ACTIONS as BINDING_ACTIONS
from hydra_aci.side_effects import SideEffect, classify_tool_operation
from hydra_aci.verifier import TraceVerifier


class _Tab:
    def __init__(self, url, title, context=None):
        self.url = url
        self._title = title
        self.context = context
        self.fronted = False

    async def title(self):
        return self._title

    async def bring_to_front(self):
        self.fronted = True


class _Context:
    def __init__(self, tabs):
        self.pages = tabs
        for t in tabs:
            t.context = self


class _Enclave:
    def __init__(self, page):
        self.page = page


def _executor(enclave):
    class _Kernel:
        sessions = {"s1": {"enclave": enclave}}

    class _Sdk:
        kernel = _Kernel()

    return ActionExecutor(sdk=_Sdk())


def _two_tabs():
    first = _Tab("https://the-internet.herokuapp.com/windows", "The Internet")
    popup = _Tab("https://the-internet.herokuapp.com/windows/new", "New Window")
    _Context([first, popup])
    return first, popup


def test_switch_page_is_present_in_every_registry():
    assert "switch_page" in EXECUTOR_ACTIONS
    assert "switch_page" in BINDING_ACTIONS, (
        "without this the tool compiles, the driver picks it, and binding raises "
        "'unsupported legacy action' at EXECUTION time"
    )
    assert "switch_page" in TraceVerifier._BROWSER_ACTIONS
    assert any(t["meta"]["action"] == "switch_page" for t in _CONTROL_PRIMITIVE_TOOLS)


def test_switching_tabs_is_read_only():
    """Displaying a tab the browser is already holding submits nothing and
    mutates no site -- same class as go_back. Classifying it as a mutation would
    make 'keep working in the tab that just opened' eligible for a human gate."""
    assert classify_tool_operation({"action": "switch_page"}) is SideEffect.READ_ONLY


@pytest.mark.asyncio
async def test_the_newest_tab_wins_when_nothing_is_named():
    """'The tab that just opened' is what a driver means with no argument."""
    first, popup = _two_tabs()
    enclave = _Enclave(first)

    result = await _executor(enclave)._switch_page(first, {}, {}, "s1")

    assert result["success"] is True, result
    assert enclave.page is popup, "the session's active page did not follow the switch"
    assert popup.fronted is True
    assert result["url"].endswith("/windows/new")


@pytest.mark.asyncio
async def test_a_tab_can_be_chosen_by_url_or_title_substring():
    first, popup = _two_tabs()
    enclave = _Enclave(first)

    # by title
    result = await _executor(enclave)._switch_page(first, {}, {"target": "New Window"}, "s1")
    assert result["success"] is True and enclave.page is popup
    # by url substring
    enclave.page = first
    result = await _executor(enclave)._switch_page(first, {}, {"target": "/windows/new"}, "s1")
    assert result["success"] is True and enclave.page is popup
    # by index, back to the opener
    enclave.page = popup
    result = await _executor(enclave)._switch_page(popup, {}, {"index": 0}, "s1")
    assert result["success"] is True and enclave.page is first


@pytest.mark.asyncio
async def test_a_miss_returns_the_census_rather_than_guessing():
    """Hydra reports what exists and lets the driver choose. Falling back to
    'some other tab' on a miss is how an agent ends up reading the wrong page
    and never knowing."""
    first, _popup = _two_tabs()

    result = await _executor(_Enclave(first))._switch_page(
        first, {}, {"target": "checkout"}, "s1"
    )

    assert result["success"] is False
    assert "checkout" in result["error"]
    urls = [entry["url"] for entry in result["open_pages"]]
    assert urls == [
        "https://the-internet.herokuapp.com/windows",
        "https://the-internet.herokuapp.com/windows/new",
    ]


@pytest.mark.asyncio
async def test_a_switch_that_cannot_stick_is_refused_not_faked():
    """THE load-bearing test. With no enclave the executor cannot change which
    page the NEXT action receives, so reporting success would mean every
    following step silently ran on the old tab."""
    first, _popup = _two_tabs()

    class _Sdk:
        kernel = None

    result = await ActionExecutor(sdk=_Sdk())._switch_page(first, {}, {}, "s1")

    assert result["success"] is False
    assert "enclave" in result["error"]


@pytest.mark.asyncio
async def test_a_single_tab_is_a_named_failure():
    only = _Tab("https://example.test/", "Example")
    _Context([only])

    result = await _executor(_Enclave(only))._switch_page(only, {}, {}, "s1")

    assert result["success"] is False
    assert "only one tab" in result["error"]


@pytest.mark.asyncio
async def test_the_reported_tab_census_is_bounded():
    """A page can spawn popups faster than anyone reads them."""
    tabs = [_Tab(f"https://example.test/{i}", f"tab {i}") for i in range(40)]
    _Context(tabs)

    result = await _executor(_Enclave(tabs[0]))._switch_page(tabs[0], {}, {"index": 1}, "s1")

    assert len(result["open_pages"]) == ActionExecutor.MAX_REPORTED_PAGES
