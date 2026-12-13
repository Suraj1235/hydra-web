"""A second `start()` returns the running page; it does not launch a second browser.

MEASURED at 2671c0b. `BrowserEnclave.start()` goes straight to backend
resolution with no check for an already-running browser, so calling it twice
launches TWO. Every backend path then reassigns `self.page` and `self.browser`,
so the first browser is orphaned -- still running, no longer referenced, never
closed.

FOUND BY REGRESSING C12. An on-demand `enclave.start()` added at the executor
call site (to break the navigate deadlock -- navigate is refused for want of the
page it creates) flipped the target case but broke C12:

    C12  with the on-demand start   fail, 0 steps, browser=True
    C12  without it                 PASS, 1 step,  browser=True

Note `browser=True` in BOTH legs: C12 already launches a browser and passes in
ONE step. The change did not cause a launch, it caused a SECOND one, and the
session's page was replaced underneath the run. That patch was reverted whole.

Idempotence is worth having on its own merits -- an orphaned browser is a leaked
process and, on a constrained machine, leaked memory and disk. It is also the
prerequisite for any future on-demand launch: without it, escalating on `navigate`
can always race the normal launch path.

BOUNDEDNESS (consequence 3): a leaked browser per double-start is unbounded
growth in a long unattended run, which is exactly what the standing order forbids.
"""

from __future__ import annotations

import pytest

from hydra_aci.enclave import BrowserEnclave


class _FakePage:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.is_closed_flag = False

    def is_closed(self) -> bool:
        return self.is_closed_flag


@pytest.mark.asyncio
class TestStartIsIdempotent:
    async def test_a_second_start_returns_the_same_page(self) -> None:
        enc = BrowserEnclave.__new__(BrowserEnclave)
        enc.page = _FakePage("first")
        enc.browser = object()
        again = await BrowserEnclave.start(enc)
        assert again is enc.page
        assert again.tag == "first", "a second browser was launched over the running one"

    async def test_it_does_not_reassign_the_browser(self) -> None:
        enc = BrowserEnclave.__new__(BrowserEnclave)
        enc.page = _FakePage("first")
        original_browser = object()
        enc.browser = original_browser
        await BrowserEnclave.start(enc)
        assert enc.browser is original_browser, "the running browser was orphaned"


@pytest.mark.asyncio
class TestAClosedPageStillRelaunches:
    """Idempotence must not become 'never launch again'."""

    async def test_a_closed_page_is_not_reused(self) -> None:
        enc = BrowserEnclave.__new__(BrowserEnclave)
        stale = _FakePage("stale")
        stale.is_closed_flag = True
        enc.page = stale
        enc.browser = object()
        # A closed page must NOT short-circuit -- the caller needs a live one, so
        # this must fall through to a real launch. Here that raises, which is the
        # correct signal that it did not short-circuit.
        with pytest.raises(Exception):
            await BrowserEnclave.start(enc)

    async def test_no_page_falls_through_to_a_launch(self) -> None:
        enc = BrowserEnclave.__new__(BrowserEnclave)
        enc.page = None
        enc.browser = None
        with pytest.raises(Exception):
            await BrowserEnclave.start(enc)
