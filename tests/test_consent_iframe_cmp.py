"""A false-positive same-frame consent click must not mask a real iframe CMP.

Live root cause for board C17d (Guardian newsletter, F-02). After mount the
sourcepoint CMP iframe was STILL visible:
    {"src": "https://sourcepoint.theguardian.com/index.html?...consentUUID=",
     "visible": true}
and the newsletter email field -- which exists and has a proper <label> reading
"Enter your email" -- reported visible:false because the CMP covered the page. With
no visible input, head2's input scan (which requires width>20/height>8) emits
nothing, so Head 4 compiled 47 click tools and ZERO `type` tools. The driver then
clicked 5 times and quit without typing: exactly the F-02 signature.

_dismiss_consent_overlay tries same-frame JS first and RETURNS as soon as that JS
reports a click. Its selector list is deliberately broad
('[class*="cookie" i]', '[id*="consent" i]', ...), so it can match a benign
cookie-policy element, report success, and skip the cross-origin iframe path that
handles the actual CMP.
"""
from __future__ import annotations

import pytest

from hydra_aci.sdk import HydraSDK


class _Btn:
    def __init__(self, recorder, label):
        self._recorder, self._label = recorder, label

    async def count(self):
        # Only the real CMP accept label is present in the iframe.
        return 1 if self._label == "Yes, I'm happy" else 0

    @property
    def first(self):
        return self

    async def click(self, timeout=None):
        self._recorder.append(self._label)


class _FrameLocator:
    def __init__(self, recorder):
        self._recorder = recorder

    @property
    def first(self):
        return self

    def get_by_role(self, role, name=None, exact=False):
        return _Btn(self._recorder, name)


class _Page:
    """Same-frame JS reports a (false-positive) click, AND a CMP iframe exists."""

    def __init__(self, recorder):
        self.recorder = recorder

    async def evaluate(self, _js):
        return "cookie-policy-link"  # benign element, not the real CMP

    def frame_locator(self, _sel):
        return _FrameLocator(self.recorder)

    async def wait_for_timeout(self, _ms):
        return None


@pytest.mark.asyncio
async def test_iframe_cmp_is_dismissed_even_when_same_frame_js_reported_a_click():
    recorder: list[str] = []
    sdk = HydraSDK()
    await sdk._dismiss_consent_overlay(_Page(recorder))
    assert recorder, (
        "a truthy same-frame result short-circuited the iframe CMP path -- the real "
        "cross-origin consent dialog was left covering the page"
    )
    assert recorder[0] == "Yes, I'm happy"
