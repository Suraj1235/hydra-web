"""A modal must not hide the whole page from the interface compiler.

Standard modal accessibility practice is to mark the background content
``aria-hidden="true"`` while a dialog is open. Chrome then drops that entire
subtree from the accessibility tree, so Hydra -- which compiles its tool menu from
that tree -- sees the dialog and nothing else. This is not a single-site quirk:
cookie banners, newsletter popups, age gates and sign-in walls all use the pattern.

Measured on a live LinkedIn public job search before writing this:
  * 59 job cards present in the DOM; body inner_text 10,223 chars carrying
    "Python Developer / Infosys / Bengaluru, Karnataka, India"
  * CDP getFullAXTree: 623 nodes, only 49 NOT ignored --
    ignoredReasons = ariaHiddenSubtree 536, ariaHiddenElement 18
  * exactly ONE ancestor div of a job card carried aria-hidden="true"
    (body and main were untouched), set while the sign-in modal was open
  * the resulting mount offered click/input tools for the MODAL only -- Dismiss,
    Continue with google, Sign in with Email, Join now, the cookie/privacy links --
    and not one of the 59 job cards, nor any filter or pagination control

Reading the ignored nodes is NOT a fix: Chrome computes no accessible name for
them (measured: 0 of 574 ignored nodes had a name), so the content is genuinely
absent from the tree rather than merely flagged.

Hence: temporarily clear aria-hidden on background subtrees that hold real content,
compile, then restore the attributes exactly. No dismiss-button click (a Dismiss
click timed out on the live page and dismissal is site-specific), no page
navigation, no visual change -- aria-hidden affects assistive-tech exposure only.

Deliberately narrow, because un-hiding indiscriminately would re-create the noise
problem just fixed in H3: aria-hidden is also the normal way to hide decorative
icons and duplicated navigation, and every spurious node competes for Head 4's
token budget. So it fires only when a dialog is actually open AND the hidden
subtree carries substantial text.
"""
from __future__ import annotations

import asyncio

from hydra_aci.heads.head2_compiler import AXTreeCompiler


class _FakePage:
    """Records evaluate() calls and returns scripted results."""

    def __init__(self, results):
        self._results = list(results)
        self.scripts = []

    async def evaluate(self, script, *args):
        self.scripts.append(script)
        return self._results.pop(0) if self._results else 0


def test_unhide_clears_then_restore_puts_it_back():
    compiler = AXTreeCompiler()
    page = _FakePage([3, None])

    unhidden = asyncio.run(compiler._unhide_background_subtrees(page))
    assert unhidden == 3, "the count of neutralised subtrees must be reported"

    asyncio.run(compiler._restore_background_subtrees(page))
    assert len(page.scripts) == 2, page.scripts
    # The restore script must key off the marker the first script set, so the
    # original attribute state is put back rather than guessed at.
    assert "data-hydra-unhid" in page.scripts[0]
    assert "data-hydra-unhid" in page.scripts[1]
    assert "aria-hidden" in page.scripts[1]


def test_unhide_requires_an_open_dialog():
    """Gate on a dialog: un-hiding decorative aria-hidden nodes on every page
    would re-create the H3 noise problem against Head 4's token budget."""
    compiler = AXTreeCompiler()
    script = asyncio.run(_capture_unhide_script(compiler))
    assert "aria-modal" in script or "role=" in script, script
    # And it must not un-hide trivial subtrees (icons, sr-only duplicates).
    assert "innerText" in script or "textContent" in script, (
        "no content-size condition: this would un-hide decorative icons too"
    )


async def _capture_unhide_script(compiler):
    page = _FakePage([0])
    await compiler._unhide_background_subtrees(page)
    return page.scripts[0]


def test_unhide_never_raises_on_a_hostile_page():
    """A compile must never fail because this optimisation could not run."""

    class _Boom:
        async def evaluate(self, *_a, **_k):
            raise RuntimeError("CSP blocked evaluate")

    compiler = AXTreeCompiler()
    assert asyncio.run(compiler._unhide_background_subtrees(_Boom())) == 0
    # Restore must swallow too, or a failed compile leaves the page mutated.
    asyncio.run(compiler._restore_background_subtrees(_Boom()))
