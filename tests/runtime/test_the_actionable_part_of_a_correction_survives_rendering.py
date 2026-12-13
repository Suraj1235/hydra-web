"""The one actionable line of the repeated-read correction was truncated away.

`llm_policy` renders a history step's Hydra-authored guidance as
`err.strip()[:_STEP_NOTE_RENDER_LIMIT]` (600 chars). The repeated-read refusal
appended its concrete next address LAST:

    ... -- read that instead. Read this page next: https://…

MEASURED by rebuilding the refusal exactly as the orchestrator does:

    no tools listed              len= 523  address visible
    typical 3 tools              len= 586  address visible
    realistic mount (7 tools)    len= 710  ADDRESS CUT
    tool list at its 400 cap     len= 966  ADDRESS CUT

So on any real mount the driver never saw it. 92d0ae3 went to some trouble to
compute a good address -- live, `https://en.wikipedia.org/wiki/Nginx` for a
status-499 goal -- and the render boundary threw it away.

Third time the same theme has cost something in this codebase: a mechanism
works and its output is discarded one layer downstream (`a081cbd` had the
address code but no `links` input; the dump compressor compressed and returned
a dump anyway; now the address is computed and never shown).

Fixed by ORDERING, not by raising the cap: the address leads, so it survives
any truncation, including future ones. The cap itself is now a named constant
in `llm_policy` and this test imports it, so the two cannot drift apart
silently.
"""
from __future__ import annotations

import pytest

from hydra_aci.llm_policy import _STEP_NOTE_RENDER_LIMIT
from hydra_aci.runtime.orchestrator import build_repeated_call_refusal

URL = "https://fiscaldata.treasury.gov/datasets/debt-to-the-penny/debt-to-the-penny"
SEVEN_TOOLS = (
    "click_marked_element, direct_fetch_data, evaluate_javascript, "
    "mark_visual_elements, read_web_page, recompile_page, semantic_extract"
)


@pytest.mark.parametrize(
    "offered",
    ["", "direct_fetch_data, read_web_page", SEVEN_TOOLS, "x" * 400],
)
def test_the_address_survives_the_render_limit(offered):
    """THE REGRESSION -- at 7 tools the refusal was 710 chars and the address
    sat past the 600-char cut."""
    text = build_repeated_call_refusal(offered, URL)
    rendered = text[:_STEP_NOTE_RENDER_LIMIT]
    assert URL in rendered, f"address cut at {len(text)} chars: ...{rendered[-70:]!r}"


def test_the_choice_instruction_also_survives():
    """Naming a page must not push out "reply done with what you already read" --
    that is the other way out of the loop."""
    rendered = build_repeated_call_refusal(SEVEN_TOOLS, URL)[:_STEP_NOTE_RENDER_LIMIT]
    assert "reply done" in rendered.lower()


def test_the_available_tools_are_still_offered_when_they_fit():
    rendered = build_repeated_call_refusal("read_web_page", URL)[:_STEP_NOTE_RENDER_LIMIT]
    assert "read_web_page" in rendered


def test_without_an_address_the_correction_is_unchanged_in_substance():
    """No candidate is the common case on a browserless mount; the refusal must
    still tell the driver its two options."""
    rendered = build_repeated_call_refusal(SEVEN_TOOLS, None)[:_STEP_NOTE_RENDER_LIMIT]
    assert "reply done" in rendered.lower()
    assert "DIFFERENT arguments" in rendered
    assert "Read this page next" not in rendered


def test_the_render_limit_is_a_shared_constant_not_a_literal():
    """The invariant this file pins is a RELATIONSHIP between two modules. If
    the cap goes back to being an inline literal, they can drift silently."""
    import inspect

    from hydra_aci import llm_policy

    source = inspect.getsource(llm_policy._build_decision_prompt) if hasattr(
        llm_policy, "_build_decision_prompt"
    ) else ""
    assert isinstance(_STEP_NOTE_RENDER_LIMIT, int) and _STEP_NOTE_RENDER_LIMIT > 0
    if source:
        assert "[:600]" not in source, "the cap was re-inlined as a literal"
