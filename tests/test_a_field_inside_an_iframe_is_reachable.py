"""C-INTERACT 4c (FORM-23, NAV-29): an iframe is not a wall.

MEASURED PREMISE (real Chromium, patchright, headless):

    _resolve_form_input('comment') inside iframe -> None

and ``action_executor.py`` shipped the consequence as a STRING -- the type
failure told the driver the field "may be ... inside an iframe -- try a
different field/selector", an error message standing in for a capability. There
is nothing else to try: every resolution path bottoms out in
``adaptive_locate``, which runs ``page.evaluate_handle`` against the MAIN
DOCUMENT ONLY, and a cross-document child frame is invisible to
``document.querySelectorAll``.

The fix is at the one seam every interaction shares: make ``adaptive_locate``
search the main frame FIRST and child frames only on a MISS, so no page that
resolves today can change behaviour, and a page that resolved to ``None`` gets
one more honest chance.
"""
from __future__ import annotations

import pytest

from hydra_aci.heads.head5_camouflage import (
    MAX_FRAMES_SEARCHED,
    BiometricCamouflage,
)


class _FakeHandle:
    def __init__(self, element):
        self._element = element

    def as_element(self):
        return self._element


class _FakeDocument:
    """One document (a frame or the main frame) holding zero or one match."""

    def __init__(self, name: str, match=None):
        self.name = name
        self.match = match
        self.searched = False

    async def evaluate_handle(self, _js, _args):
        self.searched = True
        return _FakeHandle(self.match)

    async def evaluate(self, _js, handle=None):
        return handle is not None and handle._element is not None


class _FakePage(_FakeDocument):
    def __init__(self, match=None, frames=()):
        super().__init__("main", match)
        self._children = list(frames)

    @property
    def main_frame(self):
        return self

    @property
    def frames(self):
        return [self, *self._children]


@pytest.mark.asyncio
async def test_a_field_only_present_in_a_child_frame_is_found():
    """FORM-23/NAV-29: the field lives in an iframe and nowhere else."""
    inner = object()
    frame = _FakeDocument("inner", inner)
    page = _FakePage(match=None, frames=[frame])

    found = await BiometricCamouflage().adaptive_locate(page, "comment", "textbox")

    assert found is inner, "a field inside an iframe was unreachable"
    assert frame.searched is True


@pytest.mark.asyncio
async def test_the_main_frame_wins_when_both_documents_match():
    """MAIN FRAME FIRST. If the main document resolves the target, no frame is
    even searched -- that is what keeps every currently-passing page byte-for-
    byte unchanged, and stops an advertising iframe from hijacking a field the
    real page already offered."""
    outer, inner = object(), object()
    frame = _FakeDocument("inner", inner)
    page = _FakePage(match=outer, frames=[frame])

    found = await BiometricCamouflage().adaptive_locate(page, "comment", "textbox")

    assert found is outer
    assert frame.searched is False, "a child frame was searched despite a main-frame hit"


@pytest.mark.asyncio
async def test_the_frame_search_is_bounded():
    """Unattended code. An ad-heavy page can carry dozens of frames and each
    search is a round-trip into a separate document; the sweep is capped."""
    frames = [_FakeDocument(f"f{i}") for i in range(MAX_FRAMES_SEARCHED + 12)]
    page = _FakePage(match=None, frames=frames)

    found = await BiometricCamouflage().adaptive_locate(page, "nothing here", "textbox")

    assert found is None
    assert sum(f.searched for f in frames) == MAX_FRAMES_SEARCHED


@pytest.mark.asyncio
async def test_a_dead_frame_does_not_abort_the_sweep():
    """A frame detaches mid-navigation all the time. One exploding document must
    not lose the field that is sitting in the next one."""
    inner = object()

    class _DeadFrame(_FakeDocument):
        async def evaluate_handle(self, _js, _args):
            self.searched = True
            raise RuntimeError("Frame was detached")

    dead = _DeadFrame("dead")
    live = _FakeDocument("live", inner)
    page = _FakePage(match=None, frames=[dead, live])

    found = await BiometricCamouflage().adaptive_locate(page, "comment", "textbox")

    assert found is inner
    assert dead.searched is True


@pytest.mark.asyncio
async def test_a_backend_without_frames_is_unchanged():
    """Not every page object is Playwright's. A backend exposing no ``frames``
    must behave exactly as it did before."""

    class _NoFrames(_FakeDocument):
        pass

    page = _NoFrames("main", None)
    assert await BiometricCamouflage().adaptive_locate(page, "comment", "textbox") is None
