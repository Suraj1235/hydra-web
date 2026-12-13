"""A dropdown that hides its own options makes the driver guess.

MEASURED LIVE on `https://www.mojeek.com/preferences`. The AXTree carries every
option as a child of the combobox:

    COMBOBOX theme  children: [('option','Light'), ('option','Dark'),
                               ('option','Default (detect automatically)')]
    COMBOBOX hp     children: [('option','Default'), ('option','Minimal')]

...and the compiled tool throws them away:

    select_theme  parameters.properties.value =
        {"type": "string", "description": "The text value to enter"}

Two defects in one line. The option list -- a CLOSED domain the page itself
declares -- is discarded, and the description is the TEXT-INPUT one, copied
verbatim onto a control that accepts nothing but its own options. A driver is
told to "enter text" into a dropdown and left to guess the exact option string:
"20", "20 results", "Default (10 results)"?

This is the recorded rule that no action may compute evidence and hide it -- the
same shape as `visual_mark` computing `{id: {label, tag, disabled}}` and
rendering only "Take a screenshot", and as a download click that knew whether a
file arrived and said nothing.

⚠ THE BOUND: a TEXT input has no closed domain, so it must NOT gain an enum.
Inventing one would be worse than the omission -- it would refuse legitimate
values the page accepts. Pinned below.

⚠ SCOPE, stated because a bigger claim would be false: this does not fix C17c.
Measured in a real browser, 7 of mojeek's 9 selects (including `t`, the one C17c
needs) have a **0x0 bounding box** -- they live in collapsed CSS-tab panels and
are correctly absent from the AXTree until a tab is opened. That is a separate
defect about opening the panel. This fixes the dropdowns Hydra CAN see.
"""

from __future__ import annotations

from hydra_aci.heads.head4_schema import SchemaEngine


def _tool(tools, name_fragment: str):
    return next(t for t in tools if name_fragment in t["name"])


#: The shape H2 actually produces for a native <select>, measured on mojeek.
TREE = {
    "role": "RootWebArea",
    "name": "prefs",
    "children": [
        {
            "role": "combobox",
            "name": "theme",
            "dom_tag": "select",
            "dom_name": "theme",
            "children": [
                {"role": "option", "name": "Light"},
                {"role": "option", "name": "Dark"},
                {"role": "option", "name": "Default (detect automatically)"},
            ],
        },
        {
            "role": "textbox",
            "name": "Search",
            "dom_tag": "input",
            "dom_name": "q",
        },
    ],
}


def test_a_dropdown_states_the_options_it_accepts() -> None:
    """THE DEFECT: the page declared three options and the tool said nothing."""
    tools = SchemaEngine().compile_schema(TREE)
    value = _tool(tools, "select_theme")["parameters"]["properties"]["value"]

    assert value.get("enum") == ["Light", "Dark", "Default (detect automatically)"], value


def test_the_dropdowns_description_is_not_the_text_input_one() -> None:
    """"The text value to enter" is a text-box instruction. A dropdown accepts
    nothing but its own options, and the driver has to be told so."""
    tools = SchemaEngine().compile_schema(TREE)
    description = _tool(tools, "select_theme")["parameters"]["properties"]["value"]["description"]

    assert "enter" not in description.lower(), description
    assert "Light" in description, description


def test_the_driver_actually_sees_the_options() -> None:
    """THE HALF THAT SHIPPED BROKEN IN 9c4abed, and the reason this test exists.

    `llm_policy._render_tool_summary_line` renders a tool as
    ``name: <tool-level description> (params: <property NAMES>)``. It renders
    neither `parameters.properties.value.enum` NOR that property's description --
    so putting the options only there left the driver exactly as blind as before.
    The options have to reach the TOOL-LEVEL description, which is the string the
    prompt actually carries.

    Measured on the shipped code:
        - select_theme: Selects an option in the dropdown 'theme' (params: value)
    """
    from hydra_aci.llm_policy import _render_tool_summary_line

    tools = SchemaEngine().compile_schema(TREE)
    line = _render_tool_summary_line(_tool(tools, "select_theme"))

    assert "Light" in line, line
    assert "Dark" in line, line


def test_a_long_option_list_does_not_flood_the_prompt() -> None:
    """THE BOUND on making it visible. A `lang` or country select can carry 200
    options; every one of them in every prompt would evict the page's real tools
    from the 20-slot menu. Cap it and say the total."""
    from hydra_aci.llm_policy import _render_tool_summary_line

    tree = {
        "role": "RootWebArea",
        "name": "p",
        "children": [
            {
                "role": "combobox",
                "name": "lang",
                "dom_tag": "select",
                "children": [
                    {"role": "option", "name": f"Language {i}"} for i in range(200)
                ],
            }
        ],
    }
    line = _render_tool_summary_line(_tool(SchemaEngine().compile_schema(tree), "select_lang"))

    assert len(line) < 700, len(line)
    assert "200" in line, line


def test_a_text_input_gains_no_enum() -> None:
    """THE BOUND. A free-text field has no closed domain -- inventing one would
    refuse values the page accepts, which is worse than saying nothing."""
    tools = SchemaEngine().compile_schema(TREE)
    value = _tool(tools, "input_search")["parameters"]["properties"]["value"]

    assert "enum" not in value, value
    assert value["description"] == "The text value to enter"


def test_a_dropdown_with_no_options_gains_no_enum() -> None:
    """An empty or JS-populated select declares no domain yet. An empty enum
    would refuse EVERY value -- strictly worse than the original silence."""
    tree = {
        "role": "RootWebArea",
        "name": "p",
        "children": [{"role": "combobox", "name": "empty", "dom_tag": "select", "children": []}],
    }
    value = _tool(SchemaEngine().compile_schema(tree), "select_empty")["parameters"]["properties"]["value"]

    assert "enum" not in value, value


def test_the_tool_is_otherwise_unchanged() -> None:
    """The common path must not move: same name, same action, same required."""
    tools = SchemaEngine().compile_schema(TREE)
    tool = _tool(tools, "select_theme")

    assert tool["meta"]["action"] == "select_option"
    assert tool["parameters"]["required"] == ["value"]
    assert tool["parameters"]["properties"]["value"]["type"] == "string"
