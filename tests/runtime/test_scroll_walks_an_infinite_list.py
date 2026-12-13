"""One scroll per driver turn never reaches the end of an infinite list.

`scroll` moved the viewport ~250px and returned, so a hundred-item lazy-loaded
list cost one LLM round trip (~85% of wall) per screenful and the step budget
ran out long before the list did. `until='stable'` is a BOUNDED loop inside the
same action -- no new tool, and the bounds are the ones `data.pagination` owns,
so an operator reading a trace sees one budget and not two.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.data.pagination import SCROLL_MAX_ROUNDS


class _LazyPage:
    """A list that loads 10 more items per scroll until it runs out."""

    def __init__(self, total: int = 100, per_scroll: int = 10):
        self.total = total
        self.per_scroll = per_scroll
        self.loaded = per_scroll
        self.scrolls = 0

    async def evaluate(self, expression: str):
        if "scrollHeight" in expression:
            return 800 + self.loaded * 60
        return self.loaded

    async def wait_for_load_state(self, *_a, **_kw):
        return None


class _Camouflage:
    def __init__(self, page: _LazyPage):
        self.page = page
        self.calls = 0

    async def human_scroll(self, _page, _x, _y):
        self.calls += 1
        self.page.scrolls += 1
        self.page.loaded = min(self.page.total, self.page.loaded + self.page.per_scroll)


def _executor() -> ActionExecutor:
    sdk = MagicMock()
    return ActionExecutor(sdk)


@pytest.mark.asyncio
async def test_scroll_until_stable_loads_the_whole_list_in_one_call():
    page = _LazyPage(total=100, per_scroll=10)
    meta = {"_camouflage": _Camouflage(page)}

    out = await _executor()._scroll(page, meta, {"until": "stable"})  # type: ignore[arg-type]

    assert out["success"] is True
    assert out["item_count"] == 100, "the loop must reach the end of the list"
    assert out["scroll_exhausted"] is True
    assert out["scroll_stop_reason"] == "scroll_exhausted"
    assert page.scrolls > 1, "one scroll is not a loop"


@pytest.mark.asyncio
async def test_a_list_longer_than_the_bound_says_items_may_remain():
    """The bound fired, so the answer says so IN WORDS. A count stated from a
    partly-loaded list is a lower bound, and calling it a total is the
    wrong-answer-that-looks-right."""
    page = _LazyPage(total=100_000, per_scroll=10)
    meta = {"_camouflage": _Camouflage(page)}

    out = await _executor()._scroll(page, meta, {"until": "stable"})  # type: ignore[arg-type]

    assert out["scroll_exhausted"] is False
    assert out["scroll_stop_reason"] == "scroll_max_rounds"
    assert out["scroll_rounds"] == SCROLL_MAX_ROUNDS, "the named bound, not a happy accident"
    assert "lower bound" in out["details"].lower()


@pytest.mark.asyncio
async def test_the_exhaust_loop_does_not_pay_biometric_easing_per_pixel():
    """MEASURED live on quotes.toscrape.com/scroll: Head 5's biometric scroll
    costs ~13.4 ms PER PIXEL (250px -> 3.37s, 2000px -> 26.89s), so the first
    round alone blew the 20s budget and the loop stopped at 20 of 100 quotes.
    `page.mouse.wheel` is the same trusted-input event at 0.02s. The bound was
    not wrong -- the step was, and widening the budget to fit an animation
    would have been weakening the test to make it pass.

    The one-shot `scroll` action keeps biometric easing; only the loop differs.
    """
    page = _LazyPage(total=40, per_scroll=10)
    camouflage = _Camouflage(page)
    wheeled: list[int] = []

    class _Mouse:
        async def wheel(self, _x, y):
            wheeled.append(y)
            camouflage.page.loaded = min(page.total, page.loaded + page.per_scroll)

    page.mouse = _Mouse()  # type: ignore[attr-defined]
    meta = {"_camouflage": camouflage}

    out = await _executor()._scroll(page, meta, {"until": "stable"})  # type: ignore[arg-type]

    assert out["item_count"] == 40
    assert wheeled, "the loop must use the cheap real-input wheel when there is one"
    assert camouflage.calls == 0, "no per-pixel easing inside the loop"
    assert len(set(wheeled)) > 1, "jittered, so the loop is not a metronome"


@pytest.mark.asyncio
async def test_a_page_without_a_mouse_still_scrolls_through_camouflage():
    """No capability lost where the fast path does not exist."""
    page = _LazyPage(total=30, per_scroll=10)
    camouflage = _Camouflage(page)

    out = await _executor()._scroll(page, camouflage_meta := {"_camouflage": camouflage}, {"until": "stable"})  # type: ignore[arg-type]

    assert camouflage_meta["_camouflage"].calls > 1
    assert out["item_count"] == 30


@pytest.mark.asyncio
async def test_a_slow_loader_is_not_mistaken_for_the_end_of_the_list():
    """CAUGHT BY THE LIVE GUARD, not by a unit test: the same page that reached
    100/100 quotes standalone reported `scroll_exhausted` at 60/100 when the box
    was busy. Two rounds of a fixed sleep expired while the loader's fetch was
    still in flight, so "has not grown YET" was read as "did not grow" and the
    loop claimed the end of a list it was two-fifths of the way down.

    A flat round is only evidence after the round has WAITED."""

    class _SlowPage(_LazyPage):
        """Each batch lands only after the count has been polled a few times."""

        def __init__(self):
            super().__init__(total=50, per_scroll=10)
            self.polls_since_scroll = 0
            self.pending = False

        async def evaluate(self, expression: str):
            if "scrollHeight" in expression:
                return 800 + self.loaded * 60
            self.polls_since_scroll += 1
            if self.pending and self.polls_since_scroll >= 3:
                self.loaded = min(self.total, self.loaded + self.per_scroll)
                self.pending = False
            return self.loaded

    class _SlowCamouflage(_Camouflage):
        async def human_scroll(self, _page, _x, _y):
            self.calls += 1
            self.page.polls_since_scroll = 0
            self.page.pending = self.page.loaded < self.page.total

    page = _SlowPage()
    out = await _executor()._scroll(page, {"_camouflage": _SlowCamouflage(page)}, {"until": "stable"})  # type: ignore[arg-type]

    assert out["item_count"] == 50, "a slow loader is not an exhausted list"
    assert out["scroll_exhausted"] is True


@pytest.mark.asyncio
async def test_a_plain_scroll_is_untouched():
    """Pure addition: without `until`, one scroll and one result, as before."""
    page = _LazyPage()
    meta = {"_camouflage": _Camouflage(page)}

    out = await _executor()._scroll(page, meta, {"y": 300})  # type: ignore[arg-type]

    assert out == {"success": True, "details": "Viewport scrolled by offset (0, 300)"}
    assert page.scrolls == 1
