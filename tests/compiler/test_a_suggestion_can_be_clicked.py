"""APP-11 / FORM-04 / FORM-31: the suggestion you have to click is the one
thing an autocomplete gives you, and Hydra could not click it.

Every custom picker on the web -- a React-Select destination box, a search
suggestions dropdown, a command palette -- renders its choices as
``role="option"`` inside a ``role="listbox"``. Head 4's click branch was
``["button", "link", "checkbox", "radio", "switch"]``, so those choices
compiled to NOTHING. The measured consequence (census APP-11/FORM-04/FORM-31,
all three UPHELD): typing "Par" into a destination box worked, and then the
run had no tool that could pick "Paris, France" -- the type action was the
whole capability and the selection half was missing.

THE TRAP THIS TEST GUARDS. A native ``<select>`` ALSO exposes ``role=option``
children, one per choice. Making every option clickable would emit one click
tool per country on every country dropdown -- against ``MAX_TOKENS_DEFAULT``
(4000) that evicts real page tools, so the "fix" would cost more capability
than it adds. A native select already compiles to ONE ``select_*`` tool that
sets the value directly, so its options must stay silent.
"""
from __future__ import annotations

from hydra_aci.heads.head4_schema import SchemaEngine


def _tools(tree: dict) -> list[dict]:
    return SchemaEngine().compile_schema(tree)


def _clicks(tools: list[dict]) -> list[str]:
    return [t["name"] for t in tools if t.get("meta", {}).get("action") == "click"]


def _custom_autocomplete() -> dict:
    return {
        "role": "RootWebArea",
        "name": "demo",
        "children": [
            {"role": "combobox", "name": "Destination", "dom_tag": "input", "dom_id": "dest"},
            {
                "role": "listbox",
                "name": "Suggestions",
                "children": [
                    {"role": "option", "name": "Paris, France", "dom_tag": "li", "dom_id": "opt-fr"},
                    {"role": "option", "name": "Paris, Texas", "dom_tag": "li", "dom_id": "opt-tx"},
                ],
            },
        ],
    }


def test_a_custom_autocomplete_suggestion_compiles_to_a_click() -> None:
    """THE DEFECT: two visible, named suggestions, zero ways to pick one."""
    tools = _tools(_custom_autocomplete())
    clicks = _clicks(tools)

    assert any("paris" in name.lower() and "france" in name.lower() for name in clicks), clicks
    assert any("paris" in name.lower() and "texas" in name.lower() for name in clicks), clicks


def test_the_suggestion_click_targets_that_exact_suggestion() -> None:
    """Two suggestions differing only in their tail: a tool that resolves to
    "whichever option matches 'Paris'" would silently book the wrong city.
    Silent wrongness is the worst outcome available."""
    tools = _tools(_custom_autocomplete())
    france = next(
        t for t in tools
        if t.get("meta", {}).get("action") == "click" and "france" in t["name"].lower()
    )

    assert france["meta"]["role"] == "option"
    assert france["meta"]["target_name"] == "Paris, France"
    assert france["meta"]["selector"] == '[id="opt-fr"]'


def test_a_native_select_does_not_explode_into_one_click_per_option() -> None:
    """The regression this fix could easily have been: 40 countries becoming
    40 click tools, evicting the page's real controls from a 4000-token
    budget. The native select already has a `select_*` tool that sets the
    value in one call."""
    native = {
        "role": "RootWebArea",
        "name": "native",
        "children": [
            {
                "role": "combobox",
                "name": "Country",
                "dom_tag": "select",
                "dom_id": "country",
                "children": [
                    {"role": "option", "name": f"Country {i}", "dom_tag": "option"}
                    for i in range(40)
                ],
            }
        ],
    }

    tools = _tools(native)

    assert any(t["name"] == "select_country" for t in tools)
    assert _clicks(tools) == [], "a native select's options must not become click tools"


def test_a_roving_tabindex_menu_item_is_clickable() -> None:
    """The roving-tabindex pattern (one item at tabindex=0, every other at -1)
    is how ARIA composite widgets manage focus. The inactive items are the
    ones you need to click, and they are exactly the ones a
    `[tabindex]:not([tabindex="-1"])` sweep cannot see."""
    tree = {
        "role": "RootWebArea",
        "name": "menu",
        "children": [
            {"role": "button", "name": "Sort", "dom_tag": "button", "dom_id": "sort"},
            {
                "role": "menu",
                "name": "Sort by",
                "children": [
                    {"role": "menuitem", "name": "Price: low to high", "dom_id": "sort-asc"},
                    {"role": "menuitem", "name": "Price: high to low", "dom_id": "sort-desc"},
                ],
            },
        ],
    }

    clicks = _clicks(_tools(tree))

    assert any("low_to_high" in name for name in clicks), clicks
    assert any("high_to_low" in name for name in clicks), clicks


def test_a_nameless_option_is_still_skipped() -> None:
    """Unchanged rule: a control with no accessible name cannot be described
    to a planner, so it is not offered as a tool."""
    tree = {
        "role": "RootWebArea",
        "name": "demo",
        "children": [
            {"role": "listbox", "name": "x", "children": [{"role": "option", "name": ""}]},
        ],
    }

    assert _clicks(_tools(tree)) == []
