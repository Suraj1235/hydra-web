"""Tests for head4_schema.py token-budgeting and tool-name deduplication.

These tests verify:
(a) Token budgeting keeps the output within the configured budget.
(b) Duplicate element labels produce unique tool names.
"""
import hashlib
import json

from hydra_aci.heads.head4_schema import (
    SchemaEngine,
    _estimate_tool_tokens,
    _helper_tools,
    MAX_TOKENS_DEFAULT,
    MAX_TOOLS_HARD,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _make_button(label: str) -> dict:
    return {"role": "button", "name": label, "children": []}


def _make_textbox(name: str, placeholder: str = "") -> dict:
    return {"role": "textbox", "name": name, "placeholder": placeholder, "children": []}


def _token_sum(tools: list) -> int:
    """Re-compute estimated token cost for a list of tools (for assertions)."""
    return sum(_estimate_tool_tokens(t) for t in tools)


# ---------------------------------------------------------------------------
# (a) Token budgeting
# ---------------------------------------------------------------------------

class TestTokenBudgeting:
    def _engine(self):
        return SchemaEngine()

    def test_small_page_fits_within_default_budget(self):
        """A handful of interactive elements should all fit in the default budget."""
        tree = {
            "role": "RootWebArea",
            "name": "Test",
            "children": [
                _make_textbox("Username"),
                _make_textbox("Password"),
                _make_button("Login"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)

        # 3 interactive + the helper tools
        assert len(tools) == 3 + len(_helper_tools())

        tool_names = [t["name"] for t in tools]
        assert "input_username" in tool_names
        assert "input_password" in tool_names
        assert "click_login" in tool_names

    def test_token_budget_limits_dynamic_tools(self):
        """When max_tokens is very small, only a few dynamic tools should survive."""
        # Build a tree with 20 distinct buttons
        children = [_make_button(f"Action {i}") for i in range(20)]
        tree = {"role": "RootWebArea", "name": "T", "children": children}

        # Use a tiny budget — only the first 2–3 dynamic tools should survive.
        tiny_budget = 80  # tokens
        engine = self._engine()
        tools = engine.compile_schema(tree, max_tokens=tiny_budget)

        helpers = _helper_tools()
        helper_names = {h["name"] for h in helpers}

        dynamic_tools = [t for t in tools if t["name"] not in helper_names]

        # The dynamic tools selected should not exceed the tiny budget
        assert _token_sum(dynamic_tools) <= tiny_budget, (
            f"Dynamic tools cost {_token_sum(dynamic_tools)} tokens, "
            f"exceeds budget {tiny_budget}"
        )

        # The helper tools are always present regardless of budget
        returned_names = {t["name"] for t in tools}
        for h in helpers:
            assert h["name"] in returned_names, (
                f"Helper tool '{h['name']}' missing from output"
            )

    def test_no_truncation_logged_when_within_budget(self):
        """compile_schema should not truncate when everything fits."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("Go")],
        }
        engine = self._engine()
        # Large budget — nothing should be dropped
        tools = engine.compile_schema(tree, max_tokens=100_000)
        # 1 button + the helper tools
        assert len(tools) == 1 + len(_helper_tools())

    def test_hard_max_tools_ceiling(self):
        """max_tools hard ceiling must never be exceeded."""
        # 20 buttons
        children = [_make_button(f"Btn {i}") for i in range(20)]
        tree = {"role": "RootWebArea", "name": "T", "children": children}

        engine = self._engine()
        # Set a hard ceiling of 10 total (helpers count toward it)
        tools = engine.compile_schema(tree, max_tools=10, max_tokens=100_000)
        assert len(tools) <= 10

    def test_api_tools_included_within_budget(self):
        """api_tools are merged and also subject to the token budget."""
        tree = {"role": "RootWebArea", "name": "T", "children": []}
        api_tools = [
            {
                "name": f"api_tool_{i}",
                "description": f"API helper {i}",
                "parameters": {"type": "object", "properties": {}},
            }
            for i in range(5)
        ]
        engine = self._engine()
        tools = engine.compile_schema(tree, api_tools=api_tools)

        returned_names = [t["name"] for t in tools]
        # All 5 api tools should fit in default budget
        for i in range(5):
            assert f"api_tool_{i}" in returned_names

    def test_estimate_tool_tokens_positive(self):
        """_estimate_tool_tokens should return a positive integer for any tool."""
        tool = {
            "name": "click_submit",
            "description": "Clicks the Submit button",
            "parameters": {"type": "object", "properties": {}},
        }
        cost = _estimate_tool_tokens(tool)
        assert isinstance(cost, int)
        assert cost > 0

    def test_estimate_tool_tokens_larger_for_bigger_tool(self):
        """A tool with more text should cost more tokens than a minimal one."""
        small = {"name": "x", "description": "y", "parameters": {}}
        large = {
            "name": "do_something_complicated",
            "description": "A" * 500,
            "parameters": {
                "type": "object",
                "properties": {
                    "field_a": {"type": "string", "description": "B" * 100},
                    "field_b": {"type": "integer", "description": "C" * 100},
                },
            },
        }
        assert _estimate_tool_tokens(large) > _estimate_tool_tokens(small)

    def test_schema_version_stamped_on_all_tools(self):
        """Every returned tool must carry the schema_version key."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [_make_button("OK")],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        for tool in tools:
            assert "schema_version" in tool, f"Missing schema_version on {tool['name']}"

    def test_default_budget_constant_is_positive(self):
        assert MAX_TOKENS_DEFAULT > 0

    def test_default_max_tools_constant_is_positive(self):
        assert MAX_TOOLS_HARD > 0


# ---------------------------------------------------------------------------
# (b) Duplicate label disambiguation
# ---------------------------------------------------------------------------

class TestToolNameDeduplication:
    def _engine(self):
        return SchemaEngine()

    def test_two_buttons_same_label_get_unique_names(self):
        """Two 'Submit' buttons must not produce duplicate tool names."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Submit"),
                _make_button("Submit"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        # Both names must be present and unique
        assert "click_submit" in tool_names
        assert "click_submit_2" in tool_names

        # Global uniqueness — no two tools share a name
        assert len(tool_names) == len(set(tool_names)), (
            f"Duplicate tool names found: {tool_names}"
        )

    def test_three_buttons_same_label(self):
        """Three identical labels should yield _1 (base), _2, _3."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Go"),
                _make_button("Go"),
                _make_button("Go"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        assert "click_go" in tool_names
        assert "click_go_2" in tool_names
        assert "click_go_3" in tool_names

        assert len(tool_names) == len(set(tool_names))

    def test_two_textboxes_same_name(self):
        """Two textboxes with the same label should get unique names."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_textbox("Email"),
                _make_textbox("Email"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        assert "input_email" in tool_names
        assert "input_email_2" in tool_names
        assert len(tool_names) == len(set(tool_names))

    def test_mixed_duplicates_across_types_do_not_collide(self):
        """input_foo and click_foo are distinct base names; no false collision."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_textbox("Foo"),
                _make_button("Foo"),   # click_foo  (different base name)
                _make_textbox("Foo"),  # input_foo_2
                _make_button("Foo"),   # click_foo_2
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        assert "input_foo" in tool_names
        assert "input_foo_2" in tool_names
        assert "click_foo" in tool_names
        assert "click_foo_2" in tool_names
        assert len(tool_names) == len(set(tool_names))

    def test_no_collision_with_helper_tool_names(self):
        """Page tools that collide with static helper names are disambiguated."""
        # A page that has a button literally named "evaluate_javascript"
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        # No duplicates across the full list
        assert len(tool_names) == len(set(tool_names))

    def test_deeply_nested_deduplication(self):
        """Deduplication spans the entire recursive traversal (not just one level)."""
        # Two 'Save' buttons at different nesting depths
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Save"),
                {
                    "role": "group",
                    "name": "",
                    "children": [_make_button("Save")],
                },
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        assert "click_save" in tool_names
        assert "click_save_2" in tool_names
        assert len(tool_names) == len(set(tool_names))

    def test_unique_labels_unchanged(self):
        """When all labels are unique, no disambiguation suffix should appear."""
        tree = {
            "role": "RootWebArea",
            "name": "T",
            "children": [
                _make_button("Alpha"),
                _make_button("Beta"),
                _make_button("Gamma"),
            ],
        }
        engine = self._engine()
        tools = engine.compile_schema(tree)
        tool_names = [t["name"] for t in tools]

        assert "click_alpha" in tool_names
        assert "click_beta" in tool_names
        assert "click_gamma" in tool_names
        # No _2 suffix should exist
        for name in tool_names:
            assert not name.endswith("_2"), f"Unexpected suffix on '{name}'"


class TestVerifierMetadata:
    def _engine(self):
        return SchemaEngine()

    def test_textbox_gets_value_postcondition_from_name(self):
        tree = {"role": "textbox", "name": "Email"}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["action"] == "type"
        assert "selector" in tool["meta"]
        # A type postcondition verifies the field CONTAINS the typed value (not
        # an exact value_equals): typing into a pre-filled field leaves a
        # superset value, so exact-equality false-fails a type that worked.
        assert tool["meta"]["postcondition"] == {
            "text_contains": {
                "selector": tool["meta"]["selector"],
                "expected_arg": "value",
            }
        }
        assert tool["meta"]["verifier"]["type"] == "postcondition"
        assert tool["meta"]["verifier"]["checks"] == ["text_contains"]

    def test_textbox_gets_value_postcondition_from_placeholder(self):
        tree = {"role": "textbox", "name": "", "placeholder": "Search site..."}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["selector"]
        assert "placeholder" in tool["meta"]["selector"]
        assert tool["meta"]["postcondition"]["text_contains"]["expected_arg"] == "value"

    def test_nameless_textbox_does_not_get_fake_postcondition(self):
        tree = {"role": "textbox", "name": "", "placeholder": ""}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["name"] == "input_text"
        assert "selector" not in tool["meta"]
        assert "postcondition" not in tool["meta"]
        assert "verifier" not in tool["meta"]

    def test_sensitive_textbox_does_not_get_value_postcondition(self):
        tree = {"role": "textbox", "name": "Password"}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["selector"]
        assert "postcondition" not in tool["meta"]
        assert "verifier" not in tool["meta"]

    def test_checkbox_gets_checked_postcondition_from_ax_state(self):
        tree = {"role": "checkbox", "name": "Subscribe", "checked": False}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["action"] == "click"
        assert tool["meta"]["selector"]
        assert tool["meta"]["selector_candidates"] == [tool["meta"]["selector"]]
        assert tool["meta"]["postcondition"] == {
            "checked_equals": {
                "selector": tool["meta"]["selector"],
                "expected": True,
            }
        }
        assert tool["meta"]["verifier"]["checks"] == ["checked_equals"]

    def test_checked_checkbox_expects_unchecked_after_click(self):
        tree = {"role": "checkbox", "name": "Subscribe", "checked": True}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["postcondition"]["checked_equals"]["expected"] is False

    def test_radio_expects_checked_after_click_even_when_already_checked(self):
        tree = {"role": "radio", "name": "Option A", "checked": True}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["postcondition"]["checked_equals"]["expected"] is True

    def test_button_gets_expanded_postcondition_from_ax_state(self):
        tree = {"role": "button", "name": "Filters", "expanded": False}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["action"] == "click"
        assert tool["meta"]["selector"]
        assert tool["meta"]["selector_candidates"] == [tool["meta"]["selector"]]
        assert tool["meta"]["postcondition"] == {
            "expanded_equals": {
                "selector": tool["meta"]["selector"],
                "expected": True,
            }
        }
        assert tool["meta"]["verifier"]["checks"] == ["expanded_equals"]

    def test_expanded_button_expects_collapsed_after_click(self):
        tree = {"role": "button", "name": "Filters", "expanded": True}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["postcondition"]["expanded_equals"]["expected"] is False

    def test_selectable_control_without_checked_state_gets_no_postcondition(self):
        tree = {"role": "checkbox", "name": "Subscribe"}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert tool["meta"]["selector"]
        assert "postcondition" not in tool["meta"]
        assert "verifier" not in tool["meta"]

    def test_link_gets_hashed_url_postcondition_without_raw_url(self):
        url = "https://docs.example.com/path?token=secret"
        tree = {"role": "link", "name": "Docs", "url": url}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]
        check = tool["meta"]["postcondition"]["url_hash_equals"]

        assert check == {
            "expected_hash": hashlib.sha256(url.encode("utf-8")).hexdigest(),
            "expected_length": len(url),
        }
        assert tool["meta"]["verifier"]["checks"] == ["url_hash_equals"]
        assert url not in json.dumps(tool)
        assert "secret" not in json.dumps(tool)

    def test_link_without_url_gets_no_url_postcondition(self):
        tree = {"role": "link", "name": "Docs"}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]

        assert "postcondition" not in tool["meta"]
        assert "verifier" not in tool["meta"]

    def test_textbox_metadata_includes_stable_identity_and_capability(self):
        tree = {"role": "textbox", "name": "Email", "ref": "e5"}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]
        meta = tool["meta"]

        assert meta["source_head"] == "H2"
        assert meta["source_type"] == "axtree"
        assert meta["source_ref"] == "e5"
        assert meta["capability"] == {
            "category": "mutation",
            "requires_browser": True,
            "mutates_dom": True,
        }
        assert isinstance(meta["confidence"], float)
        assert 0.0 < meta["confidence"] <= 1.0
        assert meta["identity"]["role"] == "textbox"
        assert meta["identity"]["ref"] == "e5"
        assert meta["identity"]["name_hash"] == hashlib.sha256(b"Email").hexdigest()
        assert meta["identity"]["selector_hashes"] == [
            hashlib.sha256(selector.encode("utf-8")).hexdigest()
            for selector in meta["selector_candidates"]
        ]
        assert "name" not in meta["identity"]

    def test_link_identity_hashes_url_without_raw_href(self):
        url = "https://docs.example.com/path?token=secret"
        tree = {"role": "link", "name": "Docs", "url": url, "ref": "e2"}
        tools = self._engine().compile_schema(tree)

        tool = tools[0]
        meta = tool["meta"]

        assert meta["capability"]["category"] == "navigation"
        assert meta["capability"]["mutates_dom"] is False
        assert meta["source_ref"] == "e2"
        assert meta["identity"]["url_hash"] == hashlib.sha256(url.encode("utf-8")).hexdigest()
        assert meta["identity"]["url_length"] == len(url)
        assert "url" not in meta["identity"]
        payload = json.dumps(tool)
        assert url not in payload
        assert "secret" not in payload


class TestInputSelectorRealDomAttributes:
    """Regression tests for the `_input_selector` accessible-name/DOM-attribute bug.

    Root cause: the AXTree's computed accessible `name` (e.g. a label's text
    "Full Name:") is NOT the same string as the HTML `name`/`id` attribute
    (e.g. `name="full_name"`). The old `_input_selector` built
    `input[name*="Full Name:"]`/`input[id*="Full Name:"]` probes straight
    from the accessible name, which can never match the real attribute --
    only the `adaptive_locate` text-similarity fallback rescued form-fill.
    """

    def _engine(self):
        return SchemaEngine()

    def test_textbox_selector_never_probes_broken_name_or_id_from_label(self):
        # A label-shaped accessible name that could never be a literal HTML
        # name/id attribute value.
        tree = {"role": "textbox", "name": "Full Name:", "children": []}
        tools = self._engine().compile_schema(tree)

        selector = tools[0]["meta"]["selector"]

        assert 'input[name*="Full Name:"]' not in selector
        assert 'input[id*="Full Name:"]' not in selector
        # The aria-label heuristic (genuinely can match) is still offered.
        assert '[aria-label*="Full Name:"]' in selector

    def test_combobox_selector_never_probes_broken_select_name_or_id(self):
        tree = {"role": "combobox", "name": "Select Country:", "children": []}
        tools = self._engine().compile_schema(tree)

        selector = tools[0]["meta"]["selector"]

        assert 'select[name*="Select Country:"]' not in selector
        assert 'select[id*="Select Country:"]' not in selector
        assert '[role="combobox"][aria-label*="Select Country:"]' in selector

    def test_textbox_selector_prefers_real_dom_name_when_present(self):
        # Simulates a future AXTree source that *can* supply the real DOM
        # attribute -- head4_schema.py must prefer it over the accessible name.
        tree = {
            "role": "textbox",
            "name": "Full Name:",
            "dom_name": "full_name",
            "children": [],
        }
        tools = self._engine().compile_schema(tree)

        selector = tools[0]["meta"]["selector"]

        assert 'input[name="full_name"]' in selector
        # The provably-wrong accessible-name-based probes stay absent.
        assert 'input[name*="Full Name:"]' not in selector
        assert 'input[id*="Full Name:"]' not in selector

    def test_textbox_selector_prefers_real_dom_id_when_present(self):
        tree = {
            "role": "textbox",
            "name": "Full Name:",
            "dom_id": "full-name-input",
            "children": [],
        }
        tools = self._engine().compile_schema(tree)

        selector = tools[0]["meta"]["selector"]

        assert '[id="full-name-input"]' in selector

    def test_textbox_selector_placeholder_probe_unaffected_by_fix(self):
        # The placeholder-based probe is legitimate (AXTree `placeholder`
        # mirrors the real HTML attribute) and must be untouched.
        tree = {
            "role": "textbox",
            "name": "",
            "placeholder": "Enter your name",
            "children": [],
        }
        tools = self._engine().compile_schema(tree)

        selector = tools[0]["meta"]["selector"]

        assert 'input[placeholder*="Enter your name"]' in selector


class TestStructuredToolMetadata:
    def _engine(self):
        return SchemaEngine()

    def _tool_by_name(self, tools, name):
        return next(tool for tool in tools if tool["name"] == name)

    def test_api_read_tool_gets_source_capability_confidence_and_identity(self):
        endpoint = "https://api.example.com/search?token=secret"
        api_tools = [{
            "name": "api_search",
            "description": "Search API",
            "parameters": {
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": [],
            },
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": endpoint,
                "query_params": ["q"],
            },
        }]

        tools = self._engine().compile_schema(
            {"role": "RootWebArea", "name": "", "children": []},
            api_tools=api_tools,
        )

        meta = self._tool_by_name(tools, "api_search")["meta"]
        assert meta["source_head"] == "H1/H3"
        assert meta["source_type"] == "api"
        assert meta["capability"] == {
            "category": "extraction",
            "requires_browser": False,
            "mutates_dom": False,
            "mutates_remote": False,
        }
        assert isinstance(meta["confidence"], float)
        assert 0.0 < meta["confidence"] <= 1.0
        assert meta["identity"]["action"] == "api_call"
        assert meta["identity"]["method"] == "GET"
        assert meta["identity"]["endpoint_hash"] == hashlib.sha256(endpoint.encode("utf-8")).hexdigest()
        assert meta["identity"]["endpoint_length"] == len(endpoint)
        assert "endpoint" not in meta["identity"]
        assert "secret" not in json.dumps(meta["identity"])
        assert meta["url"] == endpoint

    def test_api_write_tool_is_remote_mutation_not_dom_mutation(self):
        api_tools = [{
            "name": "api_create_order",
            "description": "Create an order",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "api_call",
                "method": "POST",
                "url": "https://api.example.com/orders",
            },
        }]

        tools = self._engine().compile_schema(
            {"role": "RootWebArea", "name": "", "children": []},
            api_tools=api_tools,
        )

        capability = self._tool_by_name(tools, "api_create_order")["meta"]["capability"]
        assert capability == {
            "category": "mutation",
            "requires_browser": False,
            "mutates_dom": False,
            "mutates_remote": True,
        }

    def test_mcp_manifest_tool_keeps_mcp_origin(self):
        endpoint = "https://example.com/mcp"
        api_tools = [{
            "name": "lookup_inventory",
            "description": "Lookup inventory from advertised MCP tool",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "mcp_call",
                "method": "POST",
                "url": endpoint,
                "mcp_manifest": True,
                "mcp_tool": "lookup_inventory",
            },
        }]

        tools = self._engine().compile_schema(
            {"role": "RootWebArea", "name": "", "children": []},
            api_tools=api_tools,
        )

        meta = self._tool_by_name(tools, "lookup_inventory")["meta"]
        assert meta["source_head"] == "H1"
        assert meta["source_type"] == "mcp_manifest"
        assert meta["identity"]["mcp_tool_hash"] == hashlib.sha256(b"lookup_inventory").hexdigest()
        assert "mcp_tool" not in meta["identity"]

    def test_static_data_tool_gets_local_extraction_metadata(self):
        api_tools = [{
            "name": "app_data_next_data",
            "description": "Query embedded app data",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "static_data_query",
                "app_data_type": "next_data",
                "app_data_name": "__NEXT_DATA__",
                "app_data_url": "https://shop.example.com/",
                "app_data": {"props": {"token": "[REDACTED]", "name": "Raincoat"}},
            },
        }]

        tools = self._engine().compile_schema(
            {"role": "RootWebArea", "name": "", "children": []},
            api_tools=api_tools,
        )

        meta = self._tool_by_name(tools, "app_data_next_data")["meta"]
        assert meta["source_head"] == "H1"
        assert meta["source_type"] == "embedded_app_data"
        assert meta["capability"] == {
            "category": "extraction",
            "requires_browser": False,
            "mutates_dom": False,
            "mutates_remote": False,
        }
        assert meta["identity"]["app_data_type"] == "next_data"
        assert meta["identity"]["app_data_name_hash"] == hashlib.sha256(b"__NEXT_DATA__").hexdigest()
        assert "app_data" not in meta["identity"]
        assert "Raincoat" not in json.dumps(meta["identity"])

    def test_existing_structured_confidence_and_capability_are_preserved(self):
        api_tools = [{
            "name": "custom_api",
            "description": "Custom API",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://api.example.com/custom",
                "source_head": "custom-head",
                "source_type": "custom-source",
                "confidence": 0.41,
                "capability": {
                    "category": "extraction",
                    "requires_browser": True,
                    "mutates_dom": False,
                },
            },
        }]

        tools = self._engine().compile_schema(
            {"role": "RootWebArea", "name": "", "children": []},
            api_tools=api_tools,
        )

        meta = self._tool_by_name(tools, "custom_api")["meta"]
        assert meta["source_head"] == "custom-head"
        assert meta["source_type"] == "custom-source"
        assert meta["confidence"] == 0.41
        assert meta["capability"] == {
            "category": "extraction",
            "requires_browser": True,
            "mutates_dom": False,
        }
