"""ITEM 34 -- the guard-guidance cut threw away the only actionable sentence.

Guard guidance is the SOLE corrective channel to the driver. `llm_policy`
renders it as `err.strip()[:_STEP_NOTE_RENDER_LIMIT]` -- a blind HEAD cut at 600
characters -- and Hydra's remedies are APPENDED to a machine failure message, so
the remedy is always the part at the END:

    action_executor.py:4555   f"Click failed: {e}{hint}"
    action_executor.py:6319   f"select_option failed: {e}{hint}"
    action_executor.py:6390   f"hover failed: {e}{hint}"
    action_executor.py:3099   f"read_web_page failed for {url}: {exc}{browser_hint}"

MEASURED, statically, over every Hydra-authored guidance literal in the package
(AST scan of `"error"`/`"guidance"`/`"note"` dict values and of the guidance
builders' returns):

    guidance literals > 120 chars .............. 20
    of those over the 600-char cut ............. 0     <- the STATIC text fits
    longest builder skeleton ................... 490   (build_repeated_call_refusal)
    longest appended remedy .................... 204   (_hidden_control_hint)

So nothing overflows on its own. What overflows is the machine text the remedy
is glued to. `{e}` here is a Playwright actionability error, and Playwright
appends a multi-line retry log to EVERY one of them --
`playwright/_impl/_connection.py:673`:

    return "\\nCall log:\\n" + "\\n".join(log) + "\\n"

which on a 10s select_option timeout is dozens of near-identical retry lines.
The composed note runs to thousands of characters, the remedy sits at the very
end, and the driver is shown 600 characters of "retrying ... attempt #17".

That is the same defect as `_history_output_snippet` (item 33): the cut kept the
chrome and dropped the value. Fixed the same way -- CONTENT-AWARE, not a bigger
number. The rendered note still costs at most `_STEP_NOTE_RENDER_LIMIT`
characters of prompt.
"""

from __future__ import annotations

import pytest

from hydra_aci.action_executor import ActionExecutor
from hydra_aci.llm_policy import _STEP_NOTE_RENDER_LIMIT, _build_prompt

# ---------------------------------------------------------------------------
# A Playwright actionability failure, reconstructed in Playwright's own format
# (`format_call_log`, one retry block per actionability poll).
# ---------------------------------------------------------------------------


def _playwright_timeout_text(attempts: int = 24) -> str:
    log = [
        '  - waiting for locator(\'select[name="t"]\')',
        "  -   locator resolved to <select name=\"t\" id=\"t\" class=\"form-control\">…</select>",
        "  - attempting select option action",
        "  -   waiting for element to be visible, enabled and stable",
        "  -   element is not visible",
    ]
    for i in range(1, attempts + 1):
        log.append(f"  - retrying select option action, attempt #{i}")
        log.append("  -   waiting 500ms")
        log.append("  -   waiting for element to be visible, enabled and stable")
        log.append("  -   element is not visible")
    return (
        "Page.select_option: Timeout 10000ms exceeded.\nCall log:\n"
        + "\n".join(log)
        + "\n"
    )


class _Camouflage:
    """H5 stand-in that fails the way Playwright really fails -- WITH its log.

    The existing channel check in `test_a_hidden_control_says_it_is_hidden.py`
    raises a 45-character `TimeoutError`, which is why it never saw this: a
    45-char prefix leaves the remedy comfortably inside 600.
    """

    async def human_select_option(self, page, selector, value):
        raise TimeoutError(_playwright_timeout_text())


class _Element:
    async def bounding_box(self):
        return None  # in the DOM, zero-sized -> the hidden-control diagnosis


class _Page:
    async def query_selector(self, selector):
        return _Element()


def _meta():
    return {
        "selector": 'select[name="t"]',
        "target_name": "t",
        "_camouflage": _Camouflage(),
    }


async def _real_note() -> str:
    result = await ActionExecutor(sdk=None)._select_option(
        _Page(), _meta(), {"value": "20 results"}
    )
    assert result["success"] is False
    return str(result["error"])


def _rendered_note(err: str, goal: str = "set results per page to 20") -> str:
    """The `note:` line as the driver actually receives it, taken out of the
    real prompt -- computing the guidance is not delivering it."""
    prompt = _build_prompt(
        goal,
        [],
        [
            {"step": 1, "tool": "select_t", "status": "failed", "error": err},
            # A following step bounds the note in the rendered history block, so
            # this reads the note ONLY -- not the rest of the prompt.
            {"step": 2, "tool": "recompile_page", "status": "ok"},
        ],
    )
    assert "note: " in prompt, prompt[-400:]
    return prompt.split("note: ", 1)[1].split("\n  step 2:", 1)[0]


@pytest.mark.asyncio
async def test_the_remedy_survives_the_cut() -> None:
    """THE DEFECT. Hydra diagnosed the control as hidden and named the fix, and
    the render boundary threw the whole sentence away."""
    note = await _real_note()
    assert len(note) > _STEP_NOTE_RENDER_LIMIT, len(note)
    assert "collapsed" in note.lower(), "premise gone: the remedy is not in `error`"
    # The blind head cut is what this test exists to reject.
    assert "collapsed" not in note[:_STEP_NOTE_RENDER_LIMIT].lower()

    rendered = _rendered_note(note)

    assert "collapsed" in rendered.lower(), rendered[:400]
    assert "retry this control" in rendered.lower(), rendered[-400:]


@pytest.mark.asyncio
async def test_the_failure_identity_survives_too() -> None:
    """Keeping the tail must not cost the head: a driver told only "open the
    collapsed section" cannot tell which control failed or why."""
    rendered = _rendered_note(await _real_note())

    assert "select_option failed" in rendered
    assert "Timeout 10000ms exceeded" in rendered


@pytest.mark.asyncio
async def test_the_prompt_cost_is_not_raised() -> None:
    """The fix is a better cut, NOT a bigger one. Raising the number is what
    this unit was told not to do."""
    rendered = _rendered_note(await _real_note()).strip()

    assert len(rendered) <= _STEP_NOTE_RENDER_LIMIT, len(rendered)


@pytest.mark.asyncio
async def test_the_repeated_machine_filler_is_what_gets_dropped() -> None:
    """Content-aware means the DUPLICATED lines go first. Playwright repeats one
    four-line retry block per poll; twenty-four of them carry no more
    information than one."""
    rendered = _rendered_note(await _real_note())

    # Both halves, in one assertion pair: the duplicates are gone AND the room
    # they were occupying went to the remedy. Either alone passes trivially --
    # a blind 600-char head cut also holds only two copies.
    assert rendered.lower().count("element is not visible") <= 2, rendered
    assert "collapsed" in rendered.lower(), rendered


def test_a_note_that_already_fits_is_rendered_verbatim() -> None:
    """THE BOUND. Every Hydra-authored guidance string measured in the package
    is under the limit already; none of them may change by one character."""
    short = (
        "The page was ALREADY rebuilt after your last action and the tool list "
        "you can see is the current one -- rebuilding it again returns the same "
        "tools and costs you a step you need."
    )
    assert len(short) <= _STEP_NOTE_RENDER_LIMIT

    assert _rendered_note(short).strip() == short


def test_addresses_that_differ_only_by_a_digit_are_not_collapsed() -> None:
    """THE BOUND on the dedupe. Normalising digits is right for "attempt #17"
    and WRONG for `.../page/1` vs `.../page/2` -- they normalise to one key and
    they are different places. Losing an address is the exact failure this cut
    exists to stop, so a url line collapses only against an exact duplicate."""
    urls = [f"  - could not read https://example.org/archive/page/{i}" for i in range(1, 9)]
    note = "read_web_page failed for the archive:\n" + "\n".join(urls) + "\n" + "x " * 100
    assert len(note) > _STEP_NOTE_RENDER_LIMIT

    rendered = _rendered_note(note)

    assert "page/1" in rendered, rendered
    assert "page/2" in rendered, rendered


def test_the_repeated_read_refusal_still_leads_with_its_address() -> None:
    """The correction that ITEM 34 names -- `build_repeated_call_refusal` exists
    in its current shape only because the address fell past this cut. Reshaping
    the cut must not undo the ordering fix, and must not lose the second way out
    of the loop, which sits in the MIDDLE of the string."""
    from hydra_aci.runtime.orchestrator import build_repeated_call_refusal

    url = "https://fiscaldata.treasury.gov/datasets/debt-to-the-penny/debt-to-the-penny"
    seven_tools = (
        "click_marked_element, direct_fetch_data, evaluate_javascript, "
        "mark_visual_elements, read_web_page, recompile_page, semantic_extract"
    )
    refusal = build_repeated_call_refusal(seven_tools, url)
    assert len(refusal) > _STEP_NOTE_RENDER_LIMIT, len(refusal)

    rendered = _rendered_note(refusal)

    assert url in rendered
    assert "reply done" in rendered.lower()
