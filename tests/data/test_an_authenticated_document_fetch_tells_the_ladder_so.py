"""An authenticated document fetch must SAY SO to the fetch ladder.

THE OMISSION (measured before any code was written)::

    hydra_aci/sdk.py:3056  async def _fetch_document_via_ladder(
    hydra_aci/sdk.py:3057      self, target: str, *, authenticated: bool = False,
    ...
    hydra_aci/sdk.py:3085      ladder = self._get_fetch_ladder()
    hydra_aci/sdk.py:3086      result = await ladder.fetch_document(target, sdk=self)
                                                                     ^^^^^^^^^^
                               `authenticated` is accepted, used for
                               `_cache_scrape_snapshot` at :3099, and then
                               DROPPED on the floor for the ladder call itself.

`FetchLadder.fetch_document` accepts `authenticated` (fetch_ladder.py:972) and
forwards it to every rung (fetch_ladder.py:1007). The sibling caller one level
up already threads it -- `_scrape_via_fetch_ladder` at sdk.py:3650 passes
`authenticated=authenticated` -- so the value arrives at :3086 and dies there.
The method's own docstring claims it is "threaded straight through from the
caller"; it is threaded to the cache-populate call and to nothing else.

PRE-REGISTERED PREDICTION (written before the fix, kept verbatim):

  P1  A spy in place of the ladder, called via
      `_fetch_document_via_ladder(url, authenticated=True)`, records
      `authenticated=False` (the parameter default) rather than `True`.
      Direction after the fix: `True`. REFUTED IF it already records `True`.

  P2  Threading the flag will NOT suppress the reader proxy, because no rung
      BODY in fetch_ladder.py reads `authenticated` -- it appears there only in
      the six rung signatures (1116, 1190, 1280, 1357, 1496, 1633) and the
      three forwarding calls (956, 1007, 1040). `_from_reader_proxy`
      (fetch_ladder.py:1488-1619) never mentions it after its signature.
      So the "a third party learns the authenticated URL" consequence is NOT
      fixed by this change. REFUTED IF a rung declines when authenticated.

  P3  Nothing in `hydra_aci/` reaches :3086 with `authenticated=True` today:
      all three in-package callers gate on `not authenticated` first --
      sdk.py:3341 (extract), sdk.py:3489 (scrape's fast-path gate, which is
      what feeds `_scrape_via_fetch_ladder`), sdk.py:4283. So this is a LATENT
      contract defect, not a live disclosure. REFUTED IF any caller reaches it
      with True.

P2 and P3 both held when measured, so this file does NOT claim to close a live
disclosure. What it closes is the contract: the seam now tells the ladder what
it was told, so the day a rung starts honouring the flag -- or the day a caller
stops pre-gating -- the truth is already flowing to the rung that needs it.
An argument silently dropped is exactly the shape of a guard that looks present
and is not.

The reader-proxy suppression P2 rules out is NOT fixable from sdk.py: the rung
sequence is fixed inside `FetchLadder.fetch_document` and `FetchLadder()` takes
no rung-selection argument, so that fix belongs to fetch_ladder.py's owner.
Deliberately NOT asserted here: that the proxy rung is still visited when
authenticated. Pinning today's inertness would turn the correct fix over there
into a red test over here.
"""
from __future__ import annotations

import inspect

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder
from hydra_aci.sdk import HydraSDK

URL = "https://intranet.example.com/private/report"


class _LadderSpy:
    """Records exactly what the seam hands the ladder."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def fetch_document(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        return None  # decline: this test is about the ASK, not the answer


def _sdk_with_spy(monkeypatch) -> tuple[HydraSDK, _LadderSpy]:
    sdk = HydraSDK()
    spy = _LadderSpy()
    monkeypatch.setattr(sdk, "_get_fetch_ladder", lambda: spy)
    return sdk, spy


def test_the_ladder_actually_accepts_the_flag_being_threaded():
    """The premise. If `fetch_document` ever loses this parameter the rest of
    this file is asserting on a kwarg nobody reads."""
    params = inspect.signature(FetchLadder.fetch_document).parameters
    assert "authenticated" in params, (
        f"FetchLadder.fetch_document no longer takes `authenticated`: "
        f"{list(params)}"
    )


@pytest.mark.asyncio
async def test_an_authenticated_document_fetch_tells_the_ladder_so(monkeypatch):
    """P1. THE DEFECT: the seam is told `authenticated=True` and asks the
    ladder as though the fetch were anonymous."""
    sdk, spy = _sdk_with_spy(monkeypatch)

    await sdk._fetch_document_via_ladder(URL, authenticated=True)

    assert len(spy.calls) == 1, f"expected one ladder call, got {spy.calls}"
    assert spy.calls[0].get("authenticated") is True, (
        "sdk._fetch_document_via_ladder dropped `authenticated` on the way to "
        f"FetchLadder.fetch_document: {spy.calls[0]}"
    )


@pytest.mark.asyncio
async def test_an_anonymous_document_fetch_says_that_too(monkeypatch):
    """The other direction, so the fix cannot be a hardcoded `True`: an
    anonymous fetch must reach the ladder as explicitly anonymous."""
    sdk, spy = _sdk_with_spy(monkeypatch)

    await sdk._fetch_document_via_ladder(URL)

    assert spy.calls[0].get("authenticated") is False, (
        f"an anonymous fetch was not reported as anonymous: {spy.calls[0]}"
    )


@pytest.mark.asyncio
async def test_the_scrape_fast_path_carries_the_flag_the_whole_way(monkeypatch):
    """The chain, not just the last link: `_scrape_via_fetch_ladder` already
    threads the flag to `_fetch_document_via_ladder` (sdk.py:3650), so once the
    last hop is fixed the value survives from the scrape seam to the rung."""
    sdk, spy = _sdk_with_spy(monkeypatch)

    await sdk._scrape_via_fetch_ladder(URL, {"markdown"}, authenticated=True)

    assert spy.calls and spy.calls[0].get("authenticated") is True, (
        f"the scrape fast path lost `authenticated` before the ladder: "
        f"{spy.calls}"
    )


@pytest.mark.asyncio
async def test_an_authenticated_scrape_never_enters_the_ladder_fast_path(monkeypatch):
    """P3, pinned as a guard. This gate (sdk.py:3489, `if not authenticated
    and ...`) is what actually keeps an authenticated URL away from the
    reader proxy today -- the flag cannot, because no rung reads it. Removing
    the gate would send a private URL to r.jina.ai, so the gate is load-bearing
    and gets a test.

    Browserless by construction: `_with_page` is replaced with a raiser, so
    reaching the browser path is observable as that exception and nothing
    launches.
    """
    sdk, spy = _sdk_with_spy(monkeypatch)
    entered: list[str] = []

    async def _never(*a, **kw):
        entered.append("fast_path")
        return None

    monkeypatch.setattr(sdk, "_scrape_via_fetch_ladder", _never)

    def _no_browser(*a, **kw):
        raise RuntimeError("browser path reached")

    monkeypatch.setattr(sdk, "_with_page", _no_browser)

    with pytest.raises(RuntimeError, match="browser path reached"):
        await sdk.scrape(URL, formats=("markdown",), authenticated=True)

    assert entered == [], (
        "an authenticated scrape entered the ladder fast path -- the private "
        "URL is now one declined rung away from a third-party reader proxy"
    )
    assert spy.calls == [], f"the ladder was consulted anyway: {spy.calls}"
