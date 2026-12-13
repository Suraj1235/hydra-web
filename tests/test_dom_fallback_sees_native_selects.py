"""The DOM-enrichment fallback must see a native <select>.

`_DOM_INPUTS_JS` selects on:

    'input, textarea, [role="combobox"], [role="searchbox"]'

`[role="combobox"]` is an ATTRIBUTE selector, so it matches only an element carrying an
explicit role. A native `<select>` has the combobox role IMPLICITLY and therefore never
matches -- the fallback cannot see dropdowns at all.

Why it matters even though the primary path handles them: the AXTree DOES surface a
native select as `combobox`, and that is where KFF's `input_1_select_a_state` /
`input_4_number_of_people_in_family` come from (measured: a clean KFF mount yields 53
page tools including those, and C17a then passes with 7 type actions). This DOM pass
exists precisely as the safety net for when the AXTree is thin or CDP is unavailable --
a degraded compile, which is the failure mode that actually costs board classes (one
C17a run offered the driver 1 page tool where a clean mount offers 53). In exactly that
degraded case, every dropdown on the page is invisible.

Role fidelity matters: the node is emitted as `combobox`, NOT `textbox`, so head4 treats
a fallback-discovered select identically to an AXTree-discovered one (head4 maps
textbox/searchbox/combobox/input alike) instead of inventing a second shape.
"""
from __future__ import annotations

import asyncio

from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.heads.head4_schema import SchemaEngine


class _FakePage:
    def __init__(self, items):
        self._items = items
        self.scripts = []

    async def evaluate(self, script, *args):
        self.scripts.append(script)
        return self._items


def test_the_js_selector_includes_native_select():
    js = AXTreeCompiler._DOM_INPUTS_JS
    assert "'input, textarea, select" in js or '"input, textarea, select' in js or \
        ", select," in js or ", select'" in js, (
        "native <select> is still absent from the querySelectorAll -- "
        "[role=combobox] only matches an EXPLICIT role attribute"
    )


def test_a_select_is_enriched_as_a_combobox_not_a_textbox():
    compiler = AXTreeCompiler()
    simplified = {"role": "document", "name": "x", "children": []}
    page = _FakePage([
        {"selector": "#state", "name": "1. Select a State", "tag": "select"},
        {"selector": "#income", "name": "Yearly income", "tag": "input"},
    ])
    asyncio.run(compiler._enrich_dom_inputs(page, simplified))

    by_name = {c.get("name"): c for c in simplified["children"]}
    assert "1. Select a State" in by_name, (
        f"the select was not enriched at all: {list(by_name)}"
    )
    assert by_name["1. Select a State"]["role"] == "combobox", (
        "a <select> must carry the combobox role so head4 treats it exactly as an "
        f"AXTree-discovered select: got {by_name['1. Select a State']['role']!r}"
    )
    assert by_name["1. Select a State"]["dom_tag"] == "select"
    # Guard: plain inputs keep the role they always had.
    assert by_name["Yearly income"]["role"] == "textbox"

    tools = SchemaEngine().compile_schema(simplified)
    state_tool = next(
        tool for tool in tools
        if tool.get("meta", {}).get("target_name") == "1. Select a State"
    )
    assert state_tool["meta"]["action"] == "select_option"
    assert state_tool["meta"]["selector"] == "#state"
    assert "dropdown" in state_tool["description"].lower()


def test_the_js_census_keeps_hidden_file_inputs():
    js = AXTreeCompiler._DOM_INPUTS_JS

    assert "'file'" in js
    assert "inputType !== 'file'" in js, (
        "file pickers are commonly visually hidden behind a styled button; "
        "the DOM census must not discard them with the ordinary visibility gate"
    )


def test_items_without_a_tag_still_default_to_textbox():
    """Backward compatibility: older payload shapes carried no `tag` key."""
    compiler = AXTreeCompiler()
    simplified = {"role": "document", "name": "x", "children": []}
    page = _FakePage([{"selector": "#q", "name": "Search the site"}])
    asyncio.run(compiler._enrich_dom_inputs(page, simplified))
    assert simplified["children"][0]["role"] == "textbox"


def test_a_file_input_compiles_to_a_typed_upload_capability():
    compiler = AXTreeCompiler()
    simplified = {"role": "document", "name": "x", "children": []}
    page = _FakePage([
        {
            "selector": "#pickfiles",
            "name": "Select PDF files",
            "tag": "input",
            "input_type": "file",
            "accept": ".pdf,application/pdf",
            "multiple": True,
        }
    ])

    asyncio.run(compiler._enrich_dom_inputs(page, simplified))

    field = simplified["children"][0]
    assert field == {
        "role": "fileupload",
        "name": "Select PDF files",
        "value": "",
        "selector_hint": "#pickfiles",
        "dom_tag": "input",
        "input_type": "file",
        "accept": ".pdf,application/pdf",
        "multiple": True,
    }

    tool = SchemaEngine().compile_schema(simplified)[0]
    assert tool["name"].startswith("upload_")
    assert tool["meta"]["action"] == "set_input_files"
    assert tool["meta"]["selector"] == "#pickfiles"
    assert tool["meta"]["verifier"]["checks"] == [
        "allowlisted_attachment_accepted"
    ]
    assert tool["parameters"]["required"] == ["path"]
    assert tool["parameters"]["properties"]["path"]["type"] == "string"


def test_an_unlabelled_file_input_gets_a_truthful_upload_name():
    compiler = AXTreeCompiler()
    simplified = {"role": "document", "name": "x", "children": []}
    page = _FakePage([
        {
            "selector": '[data-hydra-in="0"]',
            "name": "",
            "tag": "input",
            "input_type": "file",
            "submit_name": "Compress PDF",
            "ordinal": 1,
        }
    ])

    asyncio.run(compiler._enrich_dom_inputs(page, simplified))

    assert simplified["children"][0]["name"] == "file upload for Compress PDF"
    assert simplified["children"][0]["role"] == "fileupload"


def test_unlabelled_required_input_uses_truthful_form_context():
    """A visible required field must not disappear just because the site omitted a label.

    The Guardian newsletter form is a real example: its email control is a required
    ``type=text`` input with no accessible name, placeholder, or HTML ``name``.  The
    submit control still gives Hydra enough truthful context to expose the field.
    """
    compiler = AXTreeCompiler()
    simplified = {"role": "document", "name": "x", "children": []}
    page = _FakePage([
        {
            "selector": '[data-hydra-in="0"]',
            "name": "",
            "tag": "input",
            "input_type": "text",
            "required": True,
            "submit_name": "Sign up",
            "ordinal": 1,
        }
    ])

    asyncio.run(compiler._enrich_dom_inputs(page, simplified))

    assert len(simplified["children"]) == 1
    field = simplified["children"][0]
    assert field["role"] == "textbox"
    assert field["name"] == "Required text field for Sign up"
    assert field["selector_hint"] == '[data-hydra-in="0"]'

    tools = SchemaEngine().compile_schema(simplified)
    tool = next(t for t in tools if t.get("meta", {}).get("selector") == field["selector_hint"])
    assert tool["meta"]["action"] == "type"


def test_multiple_unlabelled_inputs_remain_distinct():
    compiler = AXTreeCompiler()
    simplified = {"role": "document", "name": "x", "children": []}
    page = _FakePage([
        {
            "selector": '[data-hydra-in="0"]',
            "name": "",
            "tag": "input",
            "input_type": "text",
            "required": True,
            "submit_name": "Continue",
            "ordinal": 1,
        },
        {
            "selector": '[data-hydra-in="1"]',
            "name": "",
            "tag": "input",
            "input_type": "text",
            "required": True,
            "submit_name": "Continue",
            "ordinal": 2,
        },
    ])

    asyncio.run(compiler._enrich_dom_inputs(page, simplified))

    names = [child["name"] for child in simplified["children"]]
    assert names == [
        "Required text field 1 for Continue",
        "Required text field 2 for Continue",
    ]
