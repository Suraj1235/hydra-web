"""A "Load more" BUTTON list is not an exhausted list (REG-NAV28-falseend).

MEASURED LIVE on https://webscraper.io/test-sites/e-commerce/more/computers/laptops
(117 laptops behind an `<a class="...scroll-more">More</a>` control)::

    details: Scrolled to the end of the list in 3 round(s) (6 elements, 1567px)
             -- the list stopped growing
    scroll_stop_reason: scroll_exhausted
    scroll_exhausted: True
    item_count: 6

Six of a hundred and seventeen, reported as the END OF THE LIST. The loop only
wheeled; wheeling a button-paged list never grows it, so two flat rounds looked
exactly like exhaustion -- a FALSE END, which is the wrong answer that looks
like a right one, on the very axis `until='stable'` advertises.

Two invariants, and the second matters more than the first:

1. the harvest CLICKS the load-more control, so the list actually loads;
2. when the control is still on the page and the list did not grow, the result
   says `complete=False` with the reason. Never `scroll_exhausted=True`.
"""
from __future__ import annotations

from typing import Any, Dict, Optional
from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.data.pagination import (
    LOAD_MORE_MARK,
    SCROLL_MAX_ROUNDS,
    SCROLL_MAX_SECONDS,
    SCROLL_SETTLE_SECONDS,
    STOP_SCROLL_EXHAUSTED,
    STOP_SCROLL_LOAD_MORE_STALLED,
)


class _ButtonPage:
    """A list that grows ONLY when its load-more control is clicked."""

    def __init__(self, total: int = 117, per_click: int = 6, clickable: bool = True):
        self.total = total
        self.per_click = per_click
        self.loaded = per_click
        self.clickable = clickable
        self.clicks = 0
        self.wheels = 0

    # -- the DOM side -------------------------------------------------------
    async def evaluate(self, expression: str, *_a: Any) -> Any:
        if LOAD_MORE_MARK in expression:
            # The control is on the page for as long as items remain.
            if self.loaded >= self.total:
                return {"found": False}
            return {"found": True, "text": "More", "tag": "A", "score": 3}
        if "scrollHeight" in expression:
            return 800 + self.loaded * 60
        return self.loaded

    async def wait_for_load_state(self, *_a: Any, **_kw: Any) -> None:
        return None

    def locator(self, selector: str) -> "_Locator":
        return _Locator(self, selector)

    # -- the input side -----------------------------------------------------
    class _Mouse:
        def __init__(self, page: "_ButtonPage") -> None:
            self.page = page

        async def wheel(self, _x: int, _y: int) -> None:
            self.page.wheels += 1  # wheeling alone NEVER grows a button list

    @property
    def mouse(self) -> "_ButtonPage._Mouse":
        return _ButtonPage._Mouse(self)

    def click_load_more(self) -> None:
        if not self.clickable:
            raise TimeoutError("element is not enabled")
        self.clicks += 1
        self.loaded = min(self.total, self.loaded + self.per_click)


class _Locator:
    def __init__(self, page: _ButtonPage, selector: str) -> None:
        self.page = page
        self.selector = selector

    async def click(self, **_kw: Any) -> None:
        self.page.click_load_more()


class _Camouflage:
    """Head 5 is the named owner of a click, exactly as it is of a scroll."""

    def __init__(self) -> None:
        self.clicks = 0

    async def human_scroll(self, page: Any, _x: int, _y: int) -> None:
        page.wheels += 1

    async def human_click_locator(
        self,
        _page: Any,
        scope: Any,
        *,
        selector: Optional[str] = None,
        target_name: str = "",
    ) -> None:
        self.clicks += 1
        scope.page.click_load_more()


def _executor() -> ActionExecutor:
    return ActionExecutor(MagicMock())


async def _scroll(page: Any, **arguments: Any) -> Dict[str, Any]:
    meta = {"_camouflage": _Camouflage()}
    return await _executor()._scroll(page, meta, {"until": "stable", **arguments})


@pytest.mark.asyncio
async def test_the_harvest_clicks_the_load_more_control() -> None:
    """THE REGRESSION: 6 of 117 reported as the whole list."""
    page = _ButtonPage(total=117, per_click=6)

    out = await _scroll(page)

    assert page.clicks > 1, "the loop must click the control, not only wheel past it"
    assert out["item_count"] == 117, "6 of 117 was reported as the end of the list"
    assert out["scroll_exhausted"] is True
    assert out["complete"] is True
    assert out["scroll_stop_reason"] == STOP_SCROLL_EXHAUSTED


@pytest.mark.asyncio
async def test_a_control_that_will_not_click_is_not_an_exhausted_list() -> None:
    """The honesty half: we could not work the control, so we do not get to say
    we saw the end. `complete=False` with the reason, never
    `scroll_exhausted=True`."""
    page = _ButtonPage(total=117, per_click=6, clickable=False)

    out = await _scroll(page)

    assert out["scroll_exhausted"] is False, "a false end is the worst outcome available"
    assert out["complete"] is False
    assert out["scroll_stop_reason"] == STOP_SCROLL_LOAD_MORE_STALLED
    assert out["item_count"] == 6, "what was collected is still returned"
    assert "lower bound" in out["details"].lower()
    assert "load-more" in out["details"].lower()
    assert out["load_more_error"], "the reason the control did not work is named"


@pytest.mark.asyncio
async def test_a_list_with_no_control_still_reaches_the_end() -> None:
    """No control on the page is the infinite-scroll case, unchanged: a flat
    list really is exhausted there, and this must keep saying so."""

    class _NoControlPage(_ButtonPage):
        async def evaluate(self, expression: str, *_a: Any) -> Any:
            if LOAD_MORE_MARK in expression:
                return {"found": False}
            return await super().evaluate(expression)

        class _Mouse:  # wheeling DOES grow an infinite-scroll list
            def __init__(self, page: Any) -> None:
                self.page = page

            async def wheel(self, _x: int, _y: int) -> None:
                self.page.wheels += 1
                self.page.loaded = min(
                    self.page.total, self.page.loaded + self.page.per_click
                )

        @property
        def mouse(self) -> Any:
            return _NoControlPage._Mouse(self)

    page = _NoControlPage(total=30, per_click=10)

    out = await _scroll(page)

    assert out["item_count"] == 30
    assert out["scroll_exhausted"] is True
    assert out["complete"] is True
    assert page.clicks == 0, "nothing to click, so nothing was clicked"


def test_the_wall_clock_can_cover_a_real_button_paged_list() -> None:
    """MEASURED live: the whole 117-item list is 19 batches of 6 and takes 21.9s
    of wall, because a round that must work a button costs a real gesture. At the
    old 20s a harvest that had actually FINISHED still reported the wall bound,
    so every real button list came back under-claimed. This asserts the
    calibration, with headroom for a slower box."""
    assert SCROLL_MAX_SECONDS >= 30.0, (
        "a click-driven harvest cannot finish a real button list inside this"
    )
    assert SCROLL_MAX_ROUNDS * SCROLL_SETTLE_SECONDS > SCROLL_MAX_SECONDS, (
        "the wall clock must still be the binding bound, not the round count"
    )


@pytest.mark.asyncio
async def test_a_bound_stop_stays_incomplete_and_says_so() -> None:
    """A list longer than the budget keeps the existing honest report, and now
    carries the same `complete` flag `harvest_pages` uses."""
    page = _ButtonPage(total=100_000, per_click=6)

    out = await _scroll(page)

    assert out["scroll_exhausted"] is False
    assert out["complete"] is False
    assert out["scroll_stop_reason"] in {"scroll_max_rounds", "scroll_max_seconds"}
    assert "lower bound" in out["details"].lower()
