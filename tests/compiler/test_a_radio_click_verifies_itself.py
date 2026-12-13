"""FORM-C17a: a radio click that changes nothing must not report success.

MEASURED on the C17a board class (kff.org ACA subsidy calculator), the run that
died at its 16-step ceiling::

    step  4  click_no_employer_coverage -> success   "Clicked 'No'"
    step  9  evaluate_js  readback      -> employer-coverage unset
    step 11  click_no_employer_coverage -> success   "Clicked 'No'"
    step 12  evaluate_js  readback      -> employer-coverage unset
    step 14  click_no_employer_coverage -> success   "Clicked 'No'"
    step 15  evaluate_js  ...           -> budget gone

Three identical clicks, three success claims, and the page disagreeing with all
three. The driver is doing exactly what the operator doctrine tells it to do
("read back every requested value before finishing and repair any value that
changed"), so it repairs, re-reads, repairs -- until the step budget is gone.

THE HOLE IS NOT THE VERIFIER, IT IS THE GATE IN FRONT OF IT. Head 4 already
knows how to self-verify a checkable control: it stamps a ``checked_equals``
postcondition, and ``ActionExecutor._evaluate_postconditions`` already flips a
click to ``success: False`` on a genuine mismatch (element found, state wrong)
while treating an unresolvable selector as INDETERMINATE. All of that machinery
was in place and simply never armed here, because
``_expected_checked_after_click`` opens with::

    current_checked = cls._checked_state(current)
    if current_checked is None:
        return None          # <-- no postcondition, bare "success" goes out

and an AXTree node whose ``checked`` property is absent answers None.

For a RADIO that gate asks a question the answer does not depend on. Read the
branch: ``if role == "radio": return True`` -- the prior state is never used.
A radio's post-click state is checked=True whether or not the tree told us what
it was before. So the absence of a prior reading silently disabled a check whose
expectation that reading could not have altered.

The gate stays for ``checkbox``/``switch``, where it is load-bearing: their
expectation is ``not current_checked``, which is genuinely unknowable without a
prior state. An ARIA tristate (``checked="mixed"``) also stays unverified -- a
click on it lands somewhere this code cannot predict, and guessing would
manufacture the false failures this fix exists to avoid.
"""
from __future__ import annotations

from typing import Any, Optional

from hydra_aci.heads.head4_schema import SchemaEngine


def _tree(children: list[dict]) -> dict:
    return {"role": "RootWebArea", "name": "kff subsidy calculator", "children": children}


def _click_meta(tools: list[dict], name_fragment: str) -> Optional[dict]:
    for tool in tools:
        meta = tool.get("meta") or {}
        if meta.get("action") != "click":
            continue
        if name_fragment in str(tool.get("name") or ""):
            return meta
    return None


def _checked_expectation(meta: dict) -> Any:
    """The expected post-click checked state this meta will be graded against."""
    postcondition = meta.get("postcondition")
    if not isinstance(postcondition, dict):
        return None
    check = postcondition.get("checked_equals")
    if not isinstance(check, dict):
        return None
    return check.get("expected")


def test_a_radio_with_no_declared_checked_state_still_verifies_itself() -> None:
    """The C17a shape: a radio the AXTree never reported a checked state for.

    This is the whole defect. Before the fix this meta carried NO postcondition
    at all, so ``_evaluate_postconditions`` had nothing to grade and the click
    returned a bare ``{"success": True, "details": "Clicked 'No'"}`` however
    little the page changed.
    """
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "radio",
                    "name": "No",
                    "dom_tag": "input",
                    "dom_id": "employer-coverage-no",
                    "field_context": "employer-coverage",
                    # NOTE: no "checked" key -- exactly what kff.org's tree gives.
                }
            ]
        )
    )
    meta = _click_meta(tools, "no")
    assert meta is not None, "the radio must still compile to a click tool"
    assert _checked_expectation(meta) is True, (
        "a radio click must be graded against checked=True even when the tree "
        "declared no prior checked state -- otherwise a click that changes "
        f"nothing reports success. meta.postcondition={meta.get('postcondition')!r}"
    )
    assert (meta.get("verifier") or {}).get("checks") == ["checked_equals"]


def test_a_radio_that_declares_its_state_is_unchanged() -> None:
    """The pre-existing behaviour must survive: a declared radio still expects True."""
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "radio",
                    "name": "Yes",
                    "dom_tag": "input",
                    "dom_id": "employer-coverage-yes",
                    "checked": False,
                }
            ]
        )
    )
    meta = _click_meta(tools, "yes")
    assert meta is not None
    assert _checked_expectation(meta) is True


def test_a_checkbox_with_no_declared_state_stays_unverified() -> None:
    """The gate is load-bearing for a toggle and must NOT be widened to it.

    A checkbox's post-click state is ``not current`` -- unknowable without a
    prior reading. Guessing True here would fail every click that correctly
    UNCHECKED a ticked box: a false failure, which is the mirror image of the
    silent success this fix removes.
    """
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "checkbox",
                    "name": "Email me the results",
                    "dom_tag": "input",
                    "dom_id": "optin",
                }
            ]
        )
    )
    meta = _click_meta(tools, "email")
    assert meta is not None
    assert _checked_expectation(meta) is None, (
        "a checkbox with no prior state has no predictable post-click state"
    )


def test_a_declared_checkbox_still_expects_the_toggle() -> None:
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "checkbox",
                    "name": "Email me the results",
                    "dom_tag": "input",
                    "dom_id": "optin",
                    "checked": True,
                }
            ]
        )
    )
    meta = _click_meta(tools, "email")
    assert meta is not None
    assert _checked_expectation(meta) is False


def test_a_tristate_radio_is_not_guessed_at() -> None:
    """``checked="mixed"`` is genuinely indeterminate and stays that way."""
    assert SchemaEngine._expected_checked_after_click("radio", "mixed") is None


def test_a_button_is_untouched() -> None:
    """Only checkable roles gain a checked postcondition."""
    assert SchemaEngine._expected_checked_after_click("button", None) is None
    assert SchemaEngine._expected_checked_after_click("link", None) is None


def test_a_radio_we_cannot_address_exactly_is_not_graded() -> None:
    """VERIFY ONLY WHAT YOU CAN ADDRESS. The boundary that keeps this safe.

    With no ``dom_id`` and no ``selector_hint``, ``_control_selector`` builds a
    FUZZY probe list -- ``input[type="radio"][name*="No"], ...`` -- and
    ``document.querySelector`` returns the first match in document order across
    that union. On a group whose radios share a ``name`` containing the word,
    that can easily resolve to a DIFFERENT radio than the one clicked, and the
    postcondition would then fail a click that landed perfectly.

    A false failure is the mirror image of the silent success this file exists
    to remove, and it would be worse: it fires on the 28 classes that were never
    broken. So an un-declared radio is graded only when the selector addresses
    exactly the element the click was aimed at (a real DOM id, or a compiler
    ``selector_hint``). A radio that DECLARES its state keeps the pre-existing
    behaviour either way -- that population is unchanged by this fix.
    """
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "radio",
                    "name": "No",
                    "dom_tag": "input",
                    # no dom_id, no selector_hint -> fuzzy probe list
                }
            ]
        )
    )
    meta = _click_meta(tools, "no")
    assert meta is not None, "the radio must still compile to a click tool"
    assert _checked_expectation(meta) is None, (
        "a fuzzy selector cannot be trusted to grade the element we clicked; "
        f"meta.selector={meta.get('selector')!r}"
    )


def test_a_selector_hint_counts_as_exact() -> None:
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "radio",
                    "name": "No",
                    "dom_tag": "input",
                    "selector_hint": 'input[name="employer-coverage"][value="0"]',
                }
            ]
        )
    )
    meta = _click_meta(tools, "no")
    assert meta is not None
    assert _checked_expectation(meta) is True


def test_a_fuzzy_radio_that_declared_its_state_is_unchanged() -> None:
    """The pre-existing population keeps its pre-existing grading."""
    tools = SchemaEngine().compile_schema(
        _tree(
            [
                {
                    "role": "radio",
                    "name": "No",
                    "dom_tag": "input",
                    "checked": False,
                }
            ]
        )
    )
    meta = _click_meta(tools, "no")
    assert meta is not None
    assert _checked_expectation(meta) is True
