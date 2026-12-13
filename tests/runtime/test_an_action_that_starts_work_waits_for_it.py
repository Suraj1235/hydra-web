"""After asking a site to do work, the agent read the page before it was done.

MEASURED on board 13's C26 -- a regression caused by the progress guard landed
one commit earlier:

    board 12:  4 steps, verified PDF transfer
    board 13: 14 steps, `download_is_not_pdf, run_not_completed`

    1. upload_file_upload    2. extract_page_content
    3. recompile_page  4. recompile_page  6. recompile_page
    5. scroll_page     7. mark_visual_elements
    8. evaluate_javascript   9. evaluate_javascript
   10. upload_file_upload    <- uploaded a SECOND time
   11. recompile_page  12. mark_visual_elements
   13. click_marked_element  14. click_download_compressed_pdf  success

The click succeeded and the file was not a PDF. iLovePDF needs a few seconds to
compress; the run found nothing actionable in that window, and the guard from
dca16f5/71df2e9 -- correctly refusing to let it re-read the same page -- pushed
it to ESCALATE instead. It scrolled, recompiled, marked, probed, re-uploaded,
and finally clicked download against a page that was never ready.

"Do not re-read this page" and "do not act yet" are DIFFERENT RULES, and the
guard conflated them. An agent stuck on an unfinished page has three options and
only had two: look again, or do something else. The missing one is WAIT.

Every submit, upload, compress, search and checkout on the live web has a
processing interval that is invisible in the DOM until it resolves. Polling
through it is cheap; escalating through it is expensive and destructive -- C26
did not merely waste steps, it re-uploaded a file and corrupted its own output.
That is how an agent double-submits an order in production.

Implemented on the existing seam: the executor already brackets an action with
`_visible_text_snapshot` before and after. The wait goes between them, so the
"after" evidence describes a settled page rather than a half-rendered one.

Bounded, and it exits as soon as the page has changed AND held still -- a fast
page costs one poll interval, not the deadline.
"""
from __future__ import annotations

import asyncio

from hydra_aci.action_executor import ActionExecutor


class _Page:
    """A page whose visible text changes after `changes_after` reads."""

    def __init__(self, texts):
        self._texts = list(texts)
        self.reads = 0

    async def evaluate(self, _script):
        value = self._texts[min(self.reads, len(self._texts) - 1)]
        self.reads += 1
        return value


def _executor():
    return ActionExecutor.__new__(ActionExecutor)


def _settle(page, before, **kw):
    ex = _executor()
    return asyncio.run(
        ex._settle_after_server_work(page, before, interval=0.0, **kw)
    )


def test_the_helper_exists():
    assert hasattr(ActionExecutor, "_settle_after_server_work"), (
        "an action that starts server-side work has no way to wait for it"
    )


def test_it_waits_until_the_page_changes():
    """THE REGRESSION -- the compressed file appears seconds after the click."""
    ex = _executor()
    before = ex._text_snapshot("uploading...")
    page = _Page(["uploading...", "uploading...", "Download compressed PDF",
                  "Download compressed PDF"])
    evidence = _settle(page, before)
    assert evidence["changed"] is True
    assert evidence["settled"] is True


def test_it_stops_as_soon_as_the_page_settles():
    """A fast page must cost a poll interval, not the deadline."""
    ex = _executor()
    before = ex._text_snapshot("before")
    page = _Page(["done", "done"])
    evidence = _settle(page, before)
    assert evidence["polls"] <= 3, evidence


def test_a_page_that_never_changes_gives_up_at_the_deadline():
    """Waiting forever is its own failure -- the click may simply have done
    nothing, and the run must be allowed to continue and find that out."""
    ex = _executor()
    before = ex._text_snapshot("unchanged")
    page = _Page(["unchanged"])
    evidence = _settle(page, before, deadline=0.0)
    assert evidence["changed"] is False
    assert evidence["settled"] is False


def test_it_requires_two_matching_samples_before_calling_it_settled():
    """A page mid-render changes between reads; the first change is not the end
    of the work. C26 clicked download on exactly such a page."""
    ex = _executor()
    before = ex._text_snapshot("start")
    page = _Page(["rendering 1", "rendering 2", "final", "final"])
    evidence = _settle(page, before)
    assert evidence["settled"] is True
    assert page.reads >= 3, "it accepted the first change without confirming"


def test_a_page_without_evaluate_is_not_fatal():
    """A mock page, a closing page, a non-browser session -- none may raise."""
    ex = _executor()
    evidence = _settle(object(), ex._text_snapshot("x"))
    assert evidence["changed"] is False


def test_no_before_snapshot_is_not_fatal():
    evidence = _settle(_Page(["a", "a"]), None)
    assert isinstance(evidence, dict)


def test_only_work_starting_actions_wait():
    """A hover must not cost fifteen seconds. The wait is for actions that ask a
    server to do something."""
    assert ActionExecutor._action_starts_server_work("upload_file", "upload_file_x")
    assert ActionExecutor._action_starts_server_work("submit_form", "submit_form_x")
    assert ActionExecutor._action_starts_server_work(
        "click", "click_download_compressed_pdf"
    )
    assert ActionExecutor._action_starts_server_work("click", "click_search")
    assert not ActionExecutor._action_starts_server_work("hover", "hover_menu")
    assert not ActionExecutor._action_starts_server_work("click", "click_about_us")
