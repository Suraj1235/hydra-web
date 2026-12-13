"""A click that was supposed to download something must say whether it did.

MEASURED ON BOARD 21 (@45a75b0), class `file-import-export`, ilovepdf.com --
14 steps, `max_steps_reached`, no answer. The tail of the trace:

    11  click_download_compressed_pdf   success
    12  click_download_compressed_pdf   success
    13  click_download_compressed_pdf   success   -> out of steps

The driver clicked the same download control three times because **nothing in
the result told it whether a file had arrived.**

`_attach_browser_download_evidence` (`action_executor.py:1135`) is asymmetric:

  * a download that LANDS   -> `result["browser_downloads"]` + `result["artifacts"]`
  * no sink                 -> bare `return`, nothing attached
  * no download recorded    -> bare `return`, nothing attached
  * started but unfinished  -> bare `return`, nothing attached

...unless `require=True`, which is set only for the `download_file` action
(`:2566`). So for an incidental click -- the shape a real "Download" button on a
real page actually takes -- **success is reported and the outcome is silent.**
Presence is visible; absence is not. A driver cannot distinguish "the file
arrived" from "nothing happened", so re-clicking is its only rational move.

This is the recorded rule that no action may compute evidence and hide it -- the
same defect `visual_mark` had when it computed `{id: {label, tag, disabled}}` and
rendered only "Take a screenshot", costing C24 three hand-written steps.

⚠ SUCCESS IS DELIBERATELY NOT FLIPPED, and that bound does not move. The comment
at the call site is explicit: "For download_file the file IS the contract, so a
transfer that never lands must fail the action rather than pass silently as it
does for an incidental click." An ordinary click that happens to trigger no
download has not failed -- it may not have been a download control at all. This
change makes the outcome STATED, not fatal.
"""

from __future__ import annotations

import pathlib

import pytest

from hydra_aci.action_executor import ActionExecutor

PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"


class _Transfer:
    """The session's file-transfer sink, in the two shapes that matter."""

    def __init__(self, records=None):
        self._records = list(records or [])

    def artifacts(self):
        return {"browser_downloads": list(self._records)}

    async def drain(self, timeout=None):
        """Awaited with a timeout by the executor (`action_executor.py:1194`) --
        checked against the call site, not guessed."""
        return {"browser_downloads": list(self._records)}


def _executor(transfer) -> ActionExecutor:
    executor = ActionExecutor(sdk=None)
    executor._get_session = lambda _sid: ({"file_transfer": transfer} if transfer else {})
    return executor


def _landed(tmp_path: pathlib.Path) -> dict:
    path = tmp_path / "compressed.pdf"
    path.write_bytes(PDF)
    return {"browser_download": True, "completed": True, "path": str(path)}


@pytest.mark.asyncio
async def test_a_click_that_downloaded_nothing_says_so(tmp_path) -> None:
    """THE DEFECT: three identical clicks, because nothing said the first two
    produced no file."""
    result = {"success": True}
    await _executor(_Transfer([]))._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is True, "an incidental click has not failed"
    assert result.get("download_outcome") == "none", result


@pytest.mark.asyncio
async def test_a_run_with_no_download_sink_says_so(tmp_path) -> None:
    """The other silent path: there was nowhere for a file to land."""
    result = {"success": True}
    await _executor(None)._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is True
    assert result.get("download_outcome") == "no_sink", result


@pytest.mark.asyncio
async def test_a_download_that_started_but_never_finished_says_so(tmp_path) -> None:
    """An incomplete transfer is the most misleading of the three: something
    visibly happened, and the file still is not there."""
    result = {"success": True}
    started = {"browser_download": True, "completed": False, "path": ""}
    await _executor(_Transfer([started]))._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is True
    assert result.get("download_outcome") == "incomplete", result


@pytest.mark.asyncio
async def test_a_landed_download_is_reported_exactly_as_before(tmp_path) -> None:
    """THE BOUND. The path that already worked must not move -- the driver and
    the class verifiers both read `browser_downloads`."""
    result = {"success": True}
    await _executor(_Transfer([_landed(tmp_path)]))._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    assert result["success"] is True
    assert len(result["browser_downloads"]) == 1
    assert result["browser_downloads"][0]["bytes_verified"] is True
    assert result.get("download_outcome") == "landed", result


@pytest.mark.asyncio
async def test_the_driver_can_actually_see_it(tmp_path) -> None:
    """THE POINT OF THE WHOLE CHANGE, and very nearly missed.

    `llm_policy._snippet_text` renders the FIRST of
    `content / text / extracted_data / markdown / data / answer / value /
    result / details`. A new top-level key is in none of them, so a
    machine-readable `download_outcome` ALONE would be invisible to the driver --
    which is precisely the "computed the evidence and hid it" defect this change
    exists to fix. The statement has to reach `details`.
    """
    from hydra_aci.llm_policy import _snippet_text

    result = {"success": True, "details": "Clicked 'Download compressed PDF'"}
    await _executor(_Transfer([]))._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    rendered = _snippet_text(result)
    assert "Clicked 'Download compressed PDF'" in rendered, rendered
    assert "no file" in rendered.lower(), rendered


@pytest.mark.asyncio
async def test_a_landed_download_tells_the_driver_the_filename(tmp_path) -> None:
    """The positive half must be legible too -- otherwise the driver still
    cannot tell the two apart."""
    from hydra_aci.llm_policy import _snippet_text

    result = {"success": True, "details": "Clicked 'Download'"}
    await _executor(_Transfer([_landed(tmp_path)]))._attach_browser_download_evidence(
        result, "s", since=0, require=False
    )

    rendered = _snippet_text(result)
    assert "compressed.pdf" in rendered, rendered


@pytest.mark.asyncio
async def test_download_file_still_fails_when_nothing_arrives() -> None:
    """THE OTHER BOUND, and the one that must never soften: for `download_file`
    the file IS the contract."""
    result = {"success": True}
    await _executor(_Transfer([]))._attach_browser_download_evidence(
        result, "s", since=0, require=True
    )

    assert result["success"] is False
    assert "no file arrived" in str(result.get("error", "")).lower()


@pytest.mark.asyncio
async def test_download_file_still_fails_with_no_sink() -> None:
    result = {"success": True}
    await _executor(None)._attach_browser_download_evidence(
        result, "s", since=0, require=True
    )

    assert result["success"] is False
