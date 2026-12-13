"""H4 invariant: every emitted tool has a globally unique ``name``.

head4_schema documents this ("so every emitted tool has a globally unique
``name``", at `_assign_tool_identities`) and enforces it for DOM-derived tools via
`_unique_name` -- two identically-labelled buttons become `click_submit` and
`click_submit_2`. Structured/api tools bypassed that pass entirely and kept
whatever name they arrived with, so two could be emitted under one name.

That is the shared root cause beneath BOTH duplicate-tool bugs found live this
session, which were fixed one producer at a time:
  * eb4d631 -- the read-goal enrichment re-fetched THIS target and appended a
    byte-identical second `direct_fetch_data` (the full-page tool it adds is itself
    `static_data_query`, so the gate re-triggered off its own output).
  * 40e3efa -- the netloc-keyed profile served ANOTHER page's full-page tool under
    the same name (a cold rfc9112 mount carried rfc9110's 808,003-char payload).

Two independent producers in one session means more will appear, and the
consequence is not cosmetic: duplicate function names are rejected outright by
native tool-calling APIs (the Kimi route), while the keyless CLI route merely
wastes a menu slot and pays for the larger payload twice. Restoring the invariant
at the emit boundary makes the whole class impossible rather than fixing producers
one at a time.

The FIRST tool keeps its exact name, so the single-tool case -- every structured
mount today -- is byte-identical to before.
"""
from __future__ import annotations

from collections import Counter

from hydra_aci.heads.head4_schema import SchemaEngine

_EMPTY_TREE = {"role": "Root", "name": "", "children": []}


def _api_tool(url: str, name: str = "direct_fetch_data") -> dict:
    return {
        "name": name,
        "description": f"Read the full browserless content of {url}",
        "parameters": {"type": "object", "properties": {}},
        "meta": {
            "action": "static_data_query",
            "app_data_type": "direct_fetch",
            "app_data_name": url,
            "app_data_url": url,
            "app_data": f"PAYLOAD-{url}",
        },
    }


def _names(tools) -> list:
    return [str(t.get("name", "")) for t in tools]


def _duplicates(tools) -> dict:
    return {n: c for n, c in Counter(_names(tools)).items() if c > 1}


def test_dom_tools_get_unique_names():
    """The existing, working half of the invariant -- pinned so it cannot regress."""
    tree = {
        "role": "Root",
        "name": "",
        "children": [
            {"role": "button", "name": "Submit", "children": []},
            {"role": "button", "name": "Submit", "children": []},
        ],
    }
    tools = SchemaEngine().compile_schema(tree, goal="click submit")
    clicks = [n for n in _names(tools) if n.startswith("click")]
    assert len(clicks) == len(set(clicks)), f"DOM tool names collided: {clicks}"


def test_structured_tools_also_get_unique_names():
    """The violated half: two structured tools arriving under one name."""
    tools = SchemaEngine().compile_schema(
        _EMPTY_TREE,
        api_tools=[_api_tool("https://x.test/a"), _api_tool("https://x.test/b")],
        goal="explore",
    )
    assert not _duplicates(tools), (
        f"structured tools were emitted under duplicate names: {_duplicates(tools)} "
        "-- a native tool-calling API rejects this outright"
    )


def test_both_structured_tools_remain_addressable():
    """Uniqueness must RENAME, not drop: both pages' payloads stay reachable, so
    the fix cannot silently lose a capability."""
    tools = SchemaEngine().compile_schema(
        _EMPTY_TREE,
        api_tools=[_api_tool("https://x.test/a"), _api_tool("https://x.test/b")],
        goal="explore",
    )
    payloads = {
        str((t.get("meta") or {}).get("app_data_url"))
        for t in tools
        if (t.get("meta") or {}).get("app_data_type") == "direct_fetch"
    }
    assert payloads == {"https://x.test/a", "https://x.test/b"}


def test_the_first_structured_tool_keeps_its_exact_name():
    """The common case -- one structured tool -- must be byte-identical to before,
    because callers and tests refer to `direct_fetch_data` by name."""
    tools = SchemaEngine().compile_schema(
        _EMPTY_TREE, api_tools=[_api_tool("https://x.test/only")], goal="explore"
    )
    assert "direct_fetch_data" in _names(tools)


def test_no_duplicates_across_dom_structured_and_helper_tools():
    """The invariant stated directly, over a mixed compile."""
    tree = {
        "role": "Root",
        "name": "",
        "children": [
            {"role": "button", "name": "Go", "children": []},
            {"role": "button", "name": "Go", "children": []},
            {"role": "textbox", "name": "Email", "children": []},
        ],
    }
    tools = SchemaEngine().compile_schema(
        tree,
        api_tools=[_api_tool("https://x.test/a"), _api_tool("https://x.test/b")],
        goal="fill the form and go",
        include_control_primitives=True,
    )
    assert not _duplicates(tools), f"duplicate tool names emitted: {_duplicates(tools)}"


def test_duplicate_ax_labels_for_one_dom_input_compile_once():
    tree = {
        "role": "Root",
        "name": "",
        "children": [
            {
                "role": "textbox",
                "name": "2. Enter yearly household income as...",
                "dom_name": "income",
                "dom_id": "yearly-income",
                "dom_tag": "input",
                "children": [],
            },
            {
                "role": "textbox",
                "name": "Yearly income",
                "dom_name": "income",
                "dom_id": "yearly-income",
                "dom_tag": "input",
                "children": [],
            },
        ],
    }

    tools = SchemaEngine().compile_schema(tree, goal="enter yearly income 60000")
    controls = [
        tool
        for tool in tools
        if (tool.get("meta") or {}).get("action") == "type"
        and '[id="yearly-income"]' in str((tool.get("meta") or {}).get("selector"))
    ]

    assert len(controls) == 1
    assert controls[0]["meta"]["target_name"] == "Yearly income"


def test_react_style_dom_id_compiles_to_valid_exact_selector():
    """React may emit IDs containing colons, which are not valid unescaped
    ``#id`` selectors. H4 must preserve the exact DOM identity with an
    attribute selector so the generated tool remains executable."""
    tree = {
        "role": "Root",
        "name": "",
        "children": [
            {
                "role": "textbox",
                "name": "Enter your email",
                "dom_id": ":R9jadalan8:",
                "dom_tag": "input",
                "children": [],
            }
        ],
    }

    tools = SchemaEngine().compile_schema(tree, goal="enter an email address")
    email_tool = next(
        tool
        for tool in tools
        if (tool.get("meta") or {}).get("action") == "type"
    )

    assert email_tool["meta"]["selector"] == '[id=":R9jadalan8:"]'
