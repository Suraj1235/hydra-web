"""A control a human operates BY ITS LABEL must be compiled, even when the
input itself is invisible.

MEASURED LIVE at `84956d6` on https://www.mojeek.com/preferences, the C17c
target. The page uses the CSS-only tab pattern:

    <input type="radio" name="tab" value="search" id="search">
    <label for="search">Search Results</label>

and the browser reports, for every one of the four tab radios::

    id=search              display=none  0x0   label='Search Results'  (visible)
    id=location-language   display=none  0x0   label='Location & Language'
    id=privacy             display=none  0x0   label='Privacy'
    select[name=t]         display=block 0x0   (inside the closed panel)

The radio is `display:none`; the LABEL is what a human clicks. Playwright's AX
tree omits `display:none` nodes, and `_NAMED_CLICKABLES_JS` selects only
`a[href], button, [role=button], input[type=submit], input[type=button]` -- no
`label`. So NOTHING in the menu could switch tabs.

THE CONSEQUENCE, measured: C17c compiled 53 tools, of which ~35 were footer
chrome (`click_careers`, `click_substack`, `click_press_media`...), and:

    want 'results per page' -> 0 hits
    want 'safe'             -> 0 hits
    want 'search results'   -> 0 hits
    want 'save'             -> 2 hits  ['click_save', 'submit_form_save']

The driver was handed a Save button and nothing to change. Its entire run was::

    navigate -> mojeek.com/preferences   success
    click_save -> 'Save'                 success

then it stopped: answered=False, changed_results=False, changed_safe=False.
Everything on the other three tabs was permanently unreachable.

THE PRECEDENT IS ALREADY IN THIS FILE. `_DOM_INPUTS_JS` keeps a hidden
`input[type=file]` on exactly this reasoning:

    "Production upload widgets normally hide the native <input type=file> behind
     a styled button. Playwright can still set files on that exact input, so
     visibility is not a valid reason to omit this capability."

A CSS tab, a styled radio, a toggle switch and a segmented control are the same
shape: the operable surface is the label, not the input.

SCOPED DELIBERATELY. A label is compiled ONLY when its control is unreachable on
its own. A normal visible checkbox already compiles from the AX tree, and
emitting its label too would hand the driver two tools for one control.
"""

from __future__ import annotations

from hydra_aci.heads.head2_compiler import AXTreeCompiler


class TestTheSelectorReachesLabels:
    def test_a_pass_exists_for_label_operated_controls(self) -> None:
        js = AXTreeCompiler._LABEL_CONTROLS_JS
        assert "label[for]" in js, (
            "a visible <label for=...> over a hidden control is the only operable "
            "surface for the CSS-tab pattern and is not selected"
        )

    def test_it_runs_on_the_healthy_path_not_only_the_stub(self) -> None:
        # The defect is NOT a thin AXTree: the tree is complete and correct, and
        # a display:none radio is simply not in it. `_enrich_named_clickables` is
        # called only from the empty-stub fallback, so putting the rule there
        # would have been dead code on every real page -- measured: it was.
        import inspect

        src = inspect.getsource(AXTreeCompiler)
        assert src.count("_enrich_label_operated_controls(") >= 5, (
            "the label pass must run on every compile path, not just the stub"
        )

    def test_the_existing_clickable_kinds_are_untouched(self) -> None:
        js = AXTreeCompiler._NAMED_CLICKABLES_JS
        for sel in ("a[href]", "button", '[role="button"]', 'input[type="submit"]'):
            assert sel in js, f"{sel} was dropped from the clickable selector"


class TestALabelIsOnlyUsedWhenItHasTo:
    """Scope: the label is a FALLBACK, never a duplicate of a reachable control."""

    def test_it_checks_whether_the_control_is_reachable(self) -> None:
        js = AXTreeCompiler._LABEL_CONTROLS_JS
        # The guard must consult the labelled control, not just emit every label.
        assert "htmlFor" in js or "getAttribute('for')" in js, (
            "nothing resolves the label's control, so a visible checkbox would "
            "compile twice -- once from the AX tree and once from its label"
        )

    def test_the_visibility_rule_is_still_applied_to_the_label(self) -> None:
        # An invisible label is not an operable surface either.
        js = AXTreeCompiler._LABEL_CONTROLS_JS
        assert "vis(lab)" in js

    def test_it_is_bounded_so_it_cannot_evict_page_controls(self) -> None:
        # Head 4 drops tools at a 4,000-token budget; an unbounded enricher
        # would push the page's real controls out of the menu.
        js = AXTreeCompiler._LABEL_CONTROLS_JS
        assert "out.length >= 8" in js


class TestTheFileInputPrecedentIsIntact:
    """The reasoning this change extends must not be broken by it."""

    def test_a_hidden_file_input_is_still_kept(self) -> None:
        js = AXTreeCompiler._DOM_INPUTS_JS
        assert "'file'" in js and "inputType !== 'file'" in js
