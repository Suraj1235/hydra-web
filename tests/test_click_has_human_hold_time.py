"""A click with zero hold time is a bot signal on every click Hydra makes.

`human_mouse_click_at` walks a Bezier path with Perlin jitter -- real work -- and
then calls `page.mouse.click(x, y)`. Playwright's default is `delay=0`, so mousedown
and mouseup land in the SAME event-loop tick: a press duration of ~0ms. No human
produces that; real clicks hold roughly 50-150ms, and the gap is trivially
measurable from page JS (`mousedown` -> `mouseup` timestamp delta).

It undoes the path work it sits behind: an organic approach followed by an
instantaneous press is a stronger tell than a straight-line approach would be,
because the two signals disagree.

Cross-checked against CloakBrowser's MIT human/ module before writing this, which
uses explicit down -> sleep -> up with separate hold distributions for text inputs
vs buttons (a longer aim-and-hold on a field than on a button). Same idea, applied
here through Playwright's own `delay=` so no second mechanism is introduced.
"""
from __future__ import annotations

import asyncio

from hydra_aci.heads.head5_camouflage import BiometricCamouflage


class _RecordingMouse:
    def __init__(self):
        self.moves = []
        self.clicks = []

    async def move(self, x, y, **kw):
        self.moves.append((x, y))

    async def click(self, x, y, **kw):
        self.clicks.append({"x": x, "y": y, **kw})

    async def down(self, **kw):
        self.clicks.append({"event": "down", **kw})

    async def up(self, **kw):
        self.clicks.append({"event": "up", **kw})


class _FakePage:
    def __init__(self):
        self.mouse = _RecordingMouse()


def _engine():
    try:
        return BiometricCamouflage()
    except TypeError:
        return BiometricCamouflage(None)


def test_click_holds_the_button_for_a_human_duration():
    page = _FakePage()
    eng = _engine()
    asyncio.run(eng.human_mouse_click_at(page, 120.0, 240.0))

    assert page.mouse.clicks, "no click was issued"
    press = page.mouse.clicks[-1]
    delay = press.get("delay")
    assert delay is not None, (
        "mouse.click() was called without a hold time, so mousedown and mouseup land "
        f"in the same tick (~0ms press). call was: {press!r}"
    )
    assert 30 <= float(delay) <= 250, f"hold time outside the human range: {delay!r}"


def test_hold_time_is_not_a_constant():
    """A fixed hold is its own fingerprint -- every click identical to the millisecond."""
    page = _FakePage()
    eng = _engine()
    for _ in range(12):
        asyncio.run(eng.human_mouse_click_at(page, 50.0, 60.0))
    delays = [c.get("delay") for c in page.mouse.clicks if c.get("delay") is not None]
    assert len(set(delays)) > 1, f"every click used the same hold time: {delays[:5]}"


def test_the_bezier_approach_still_happens():
    """Guard: the hold must be added WITHOUT losing the organic approach path."""
    page = _FakePage()
    eng = _engine()
    asyncio.run(eng.human_mouse_click_at(page, 400.0, 300.0))
    assert len(page.mouse.moves) > 5, (
        f"the Bezier approach path was lost: only {len(page.mouse.moves)} move(s)"
    )
