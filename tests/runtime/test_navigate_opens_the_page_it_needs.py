"""`navigate` is not refused for want of the page it exists to create.

MEASURED at `2671c0b` by running the C20 goal directly (quotes.toscrape.com/js)::

    status: failed   browser_launched: False   stop_reason: no_route
      query_semantic_data  success=False
      navigate             success=False
      query_semantic_data  success=False

    NAVIGATE result: {"code": "no_active_page", "message": "Browser action
      'navigate' requires an active page and none is open yet. Call `navigate`
      with the target URL first to open one..."}

`navigate` is in `_BROWSER_ACTIONS`, so the `page is None` guard at
action_executor.py:2189 refuses it -- and navigate is what CREATES the page. It
is told to call itself. Nothing can ever open a page, every later browser action
fails, and the run ends `no_route`.

This is why C19/C20/C21 fail INTERMITTENTLY: when the mount happens to open with
a page (most runs) everything works; when it opens browserless, the run can never
escalate.

THE DISTINCTION THE FIX RESTS ON. Of the helper tools, `navigate` CREATES a page;
`semantic_extract`, `visual_mark`, `evaluate_js`, `scroll` and `extract_content`
REQUIRE one that already exists. Only the second group can be refused -- and for
them the refusal now names navigate as the remedy, which becomes TRUE once
navigate works.

ATTEMPT 1 (reverted) broke the deadlock and regressed C12: 0 steps, browser=True
in BOTH legs. `browser=True` on the passing leg was the tell -- the change did
not cause a launch, it caused a SECOND one, because `BrowserEnclave.start()` had
no already-running check and every backend branch reassigns `self.page`. That is
fixed at the shared seam in `bfc73c7`, so the cost attempt 1 died on is gone.
C12 is re-measured live regardless; this file only guards the routing rule.
"""

from __future__ import annotations

from unittest import mock

import pytest

from hydra_aci.sdk import _PAGE_CREATING_ACTIONS


class TestOnlyNavigateIsPageCreating:
    def test_navigate_is_page_creating(self) -> None:
        assert "navigate" in _PAGE_CREATING_ACTIONS

    @pytest.mark.parametrize(
        "action",
        ["semantic_extract", "visual_mark", "evaluate_js", "scroll", "extract_content"],
    )
    def test_page_requiring_actions_are_not(self, action: str) -> None:
        # These must keep their refusal -- escalating on them would launch a
        # browser for an action that cannot use one yet.
        assert action not in _PAGE_CREATING_ACTIONS


@pytest.mark.asyncio
class TestAPageIsOpenedForNavigate:
    async def _run(self, sdk, action, page_before):
        enclave = mock.MagicMock()
        enclave.page = page_before
        opened = mock.MagicMock(name="opened-page")

        async def _start(*_a, **_k):
            enclave.page = opened
            return opened

        enclave.start = mock.AsyncMock(side_effect=_start)
        session = {"enclave": enclave}
        executor = mock.AsyncMock(return_value={"success": True})
        sdk.executor = mock.MagicMock()
        sdk.executor.execute = executor
        return enclave, opened, session, executor

    async def test_navigate_with_no_page_opens_one_first(self) -> None:
        from hydra_aci.sdk import HydraSDK

        sdk = HydraSDK.__new__(HydraSDK)
        enclave, opened, session, executor = await self._run(sdk, "navigate", None)
        await HydraSDK._open_page_if_action_creates_one(session, "navigate")
        enclave.start.assert_awaited_once()
        assert enclave.page is opened

    async def test_a_page_requiring_action_does_not_launch(self) -> None:
        from hydra_aci.sdk import HydraSDK

        sdk = HydraSDK.__new__(HydraSDK)
        enclave, _opened, session, _executor = await self._run(sdk, "scroll", None)
        await HydraSDK._open_page_if_action_creates_one(session, "scroll")
        enclave.start.assert_not_awaited()

    async def test_navigate_with_a_page_already_open_does_not_launch(self) -> None:
        from hydra_aci.sdk import HydraSDK

        sdk = HydraSDK.__new__(HydraSDK)
        existing = mock.MagicMock(name="existing-page")
        enclave, _opened, session, _executor = await self._run(sdk, "navigate", existing)
        await HydraSDK._open_page_if_action_creates_one(session, "navigate")
        enclave.start.assert_not_awaited()
        assert enclave.page is existing

    async def test_a_missing_enclave_is_not_an_error(self) -> None:
        # A browserless mount with no enclave at all must not raise here; the
        # executor's own guard still refuses the action with its remedy.
        from hydra_aci.sdk import HydraSDK

        await HydraSDK._open_page_if_action_creates_one({}, "navigate")

    async def test_a_launch_failure_does_not_crash_the_run(self) -> None:
        # If the browser will not start, the action still reaches the executor
        # and is refused there with a typed, retryable envelope -- an exception
        # escaping here would end the run instead.
        from hydra_aci.sdk import HydraSDK

        enclave = mock.MagicMock()
        enclave.page = None
        enclave.start = mock.AsyncMock(side_effect=RuntimeError("no chromium here"))
        await HydraSDK._open_page_if_action_creates_one({"enclave": enclave}, "navigate")
        enclave.start.assert_awaited_once()
