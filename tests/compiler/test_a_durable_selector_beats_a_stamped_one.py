"""A selector that survives a page load beats one stamped onto this document.

The other half of `test_an_enriched_control_carries_its_dom_identity`. That one
makes H2 hand back the DOM identity a control was found by; this one makes H4
USE it.

MEASURED LIVE on https://www.mojeek.com/preferences, opening the tab through
Hydra and reloading the page:

    before:  select_t selector = '[data-hydra-in="3"]'
             resolves now      = True
             survives a reload = False
    after:   select_t selector = 'input[name="t"], textarea[name="t"], select[name="t"]'
             resolves now      = True
             survives a reload = True

`data-hydra-in` is an attribute H2 WRITES onto the live document to give a
control a handle when it has no id. It is unique and it resolves -- while that
document lives. C17c navigates back to the preferences page mid-run, so a tool
compiled from a stamp is dead exactly when it is needed.

⚠ THESE TWO CHANGES ARE A PAIR, and the order matters historically: this
preference was written first, measured INERT, and reverted -- because until H2
threaded `dom_name`/`dom_id`, no enriched node ever carried a durable identity to
prefer. The revert was right; the change was premature, not wrong. See
`hydra-stamped-selectors-die-on-navigation`.

⚠ THE BOUND: only a selector built from a REAL DOM identity outranks the hint.
With no dom_name/dom_id, `_input_selector` falls back to an `[aria-label*=...]`
probe built from the ACCESSIBLE name -- the guess its own docstring says "can
never match the real DOM attribute". A stamped handle that definitely resolves
beats a derived one that probably does not, so a bare contenteditable keeps its
stamp.
"""

from __future__ import annotations

from hydra_aci.heads.head4_schema import SchemaEngine


def _tool(tools, fragment):
    return next(t for t in tools if fragment in t["name"])


#: The mojeek `t` shape AS H2 NOW EMITS IT: stamped (no id) but carrying the DOM
#: name it was found by.
TREE_NAMED = {
    "role": "RootWebArea",
    "name": "p",
    "children": [
        {
            "role": "combobox",
            "name": "Results per page",
            "dom_tag": "select",
            "dom_name": "t",
            "selector_hint": '[data-hydra-in="3"]',
            "children": [{"role": "option", "name": "20 results"}],
        }
    ],
}

#: The case the stamp exists for: nothing else can identify it.
TREE_UNNAMED = {
    "role": "RootWebArea",
    "name": "p",
    "children": [
        {
            "role": "textbox",
            "name": "editor",
            "dom_tag": "div",
            "selector_hint": '[data-hydra-ce="0"]',
        }
    ],
}


def test_a_named_control_uses_the_durable_selector() -> None:
    """THE DEFECT: the stamped handle outranked a real DOM attribute."""
    selector = _tool(SchemaEngine().compile_schema(TREE_NAMED), "select_")["meta"]["selector"]

    assert "data-hydra-in" not in selector, selector
    assert 'select[name="t"]' in selector, selector


def test_the_stamped_handle_is_still_recorded() -> None:
    """Not discarded -- it stays in `dom_identity`, which `_select_option`
    already reads as a fallback when there is no compiled selector."""
    meta = _tool(SchemaEngine().compile_schema(TREE_NAMED), "select_")["meta"]

    assert meta["dom_identity"]["selector_hint"] == '[data-hydra-in="3"]'


def test_a_control_with_no_other_identity_keeps_its_stamp() -> None:
    """THE BOUND. A bare contenteditable has no name and no id; the stamp is the
    only thing that can find it, and an accessible-name probe is a guess."""
    selector = _tool(SchemaEngine().compile_schema(TREE_UNNAMED), "input_")["meta"]["selector"]

    assert selector == '[data-hydra-ce="0"]', selector


def test_a_control_with_no_stamp_is_unchanged() -> None:
    """The common path: no hint was ever involved."""
    tree = {
        "role": "RootWebArea",
        "name": "p",
        "children": [
            {"role": "combobox", "name": "lang", "dom_tag": "select", "dom_name": "lang"}
        ],
    }
    selector = _tool(SchemaEngine().compile_schema(tree), "select_")["meta"]["selector"]

    assert 'select[name="lang"]' in selector, selector
