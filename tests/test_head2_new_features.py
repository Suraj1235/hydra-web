"""Tests for C-F2 (prose link hrefs) and C-P1 (ref-tagged aria snapshot)."""
from hydra_aci.heads.head2_compiler import AXTreeCompiler


def _c():
    return AXTreeCompiler()


# ---------------------------------------------------------------------------
# C-F2: Prose link hrefs
# ---------------------------------------------------------------------------

class TestProseMarkdownLinksMap:
    def test_links_map_provides_href_when_node_has_none(self):
        """links_map fallback: node has no url but map supplies one."""
        c = _c()
        tree = {"role": "link", "name": "Home", "children": []}
        md = c.to_prose_markdown(tree, links_map={"Home": "https://example.com/"})
        assert "[Home](https://example.com/)" in md

    def test_node_url_takes_precedence_over_links_map(self):
        """url on node beats links_map."""
        c = _c()
        tree = {"role": "link", "name": "Docs", "url": "https://node-url.com", "children": []}
        md = c.to_prose_markdown(
            tree, links_map={"Docs": "https://map-url.com"}
        )
        assert "[Docs](https://node-url.com)" in md
        assert "map-url.com" not in md

    def test_href_attribute_on_node_used(self):
        """href attribute on node is used when url is absent."""
        c = _c()
        tree = {"role": "link", "name": "Go", "href": "https://href-url.com", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Go](https://href-url.com)" in md

    def test_fallback_hash_when_no_url_no_map(self):
        """Fallback to (#) when neither node url nor links_map entry exists."""
        c = _c()
        tree = {"role": "link", "name": "Nowhere", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Nowhere](#)" in md

    def test_links_map_none_keeps_hash_fallback(self):
        """links_map=None (default) keeps existing (#) fallback behavior."""
        c = _c()
        tree = {"role": "link", "name": "Test", "children": []}
        md = c.to_prose_markdown(tree, links_map=None)
        assert "[Test](#)" in md

    def test_links_map_propagates_to_nested_links(self):
        """links_map is threaded through recursive calls."""
        c = _c()
        tree = {
            "role": "RootWebArea",
            "name": "Page",
            "children": [
                {"role": "link", "name": "About", "children": []},
                {"role": "link", "name": "Contact", "children": []},
            ],
        }
        lm = {"About": "/about", "Contact": "/contact"}
        md = c.to_prose_markdown(tree, links_map=lm)
        assert "[About](/about)" in md
        assert "[Contact](/contact)" in md

    def test_links_map_propagates_through_list_items(self):
        """links_map threads through list item rendering."""
        c = _c()
        tree = {
            "role": "list",
            "name": "",
            "children": [
                {
                    "role": "listitem",
                    "name": "",
                    "children": [
                        {"role": "link", "name": "Item link", "children": []}
                    ],
                }
            ],
        }
        md = c.to_prose_markdown(tree, links_map={"Item link": "https://item.url"})
        assert "[Item link](https://item.url)" in md


# ---------------------------------------------------------------------------
# Native H2 capability IR emission
# ---------------------------------------------------------------------------

class TestAXTreeCompilerCapabilityIR:
    def test_h2_emits_canonical_ir_from_forms(self):
        c = _c()
        compiled_page = {
            "simplified": {
                "role": "RootWebArea",
                "children": [
                    {"role": "textbox", "name": "Email"},
                    {"role": "textbox", "name": "Message"},
                    {"role": "button", "name": "Submit"},
                ],
            }
        }

        capabilities = c.compile_capabilities(compiled_page, namespace="example.com")

        form = next(cap for cap in capabilities if cap["source_type"] == "html_form")
        assert form["tool_name"] == "submit_form_submit"
        assert form["meta"]["source_head"] == "H2"
        assert form["side_effect"] == "browser_mutation"
        assert form["input_schema"]["required"] == ["email", "message"]
        assert set(form["input_schema"]["properties"]) == {"email", "message"}

    def test_h2_emits_canonical_ir_from_links(self):
        c = _c()
        compiled_page = {
            "simplified": {
                "role": "RootWebArea",
                "children": [
                    {
                        "role": "link",
                        "name": "Pricing",
                        "url": "https://example.com/pricing?token=secret-canary",
                    }
                ],
            }
        }

        capabilities = c.compile_capabilities(compiled_page, namespace="example.com")

        link = next(cap for cap in capabilities if cap["source_type"] == "html_link")
        assert link["tool_name"] == "navigate_pricing"
        assert link["meta"]["source_head"] == "H2"
        assert link["side_effect"] == "read"
        assert "secret-canary" not in str(link)
        assert "pricing?token" not in str(link)

    def test_h2_emits_canonical_ir_from_downloads(self):
        c = _c()
        compiled_page = {
            "simplified": {
                "role": "RootWebArea",
                "children": [
                    {
                        "role": "link",
                        "name": "Download report",
                        "url": "https://example.com/report.pdf",
                    }
                ],
            }
        }

        capabilities = c.compile_capabilities(compiled_page, namespace="example.com")

        download = next(cap for cap in capabilities if cap["source_type"] == "download")
        assert download["tool_name"] == "download_report"
        assert download["meta"]["source_head"] == "H2"

    def test_h2_emits_canonical_ir_from_route_transitions(self):
        c = _c()
        compiled_page = {
            "simplified": {
                "role": "RootWebArea",
                "children": [
                    {
                        "role": "tab",
                        "name": "Settings",
                        "url": "https://app.example/settings?token=secret-canary",
                    }
                ],
            }
        }

        capabilities = c.compile_capabilities(compiled_page, namespace="app.example")

        route = next(cap for cap in capabilities if cap["source_type"] == "route_transition")
        assert route["tool_name"] == "route_settings"
        assert route["meta"]["source_head"] == "H2"
        assert route["side_effect"] == "read"
        assert "secret-canary" not in str(route)
        assert "settings?token" not in str(route)

    def test_h2_capability_identity_is_deterministic(self):
        c = _c()
        compiled_page = {
            "simplified": {
                "role": "RootWebArea",
                "children": [
                    {"role": "link", "name": "Docs", "url": "https://example.com/docs"}
                ],
            }
        }

        first = c.compile_capabilities(compiled_page, namespace="example.com")
        second = c.compile_capabilities(compiled_page, namespace="example.com")

        assert [cap["id"] for cap in first] == [cap["id"] for cap in second]


# ---------------------------------------------------------------------------
# C-F2: aria_snapshot parser captures url= attributes
# ---------------------------------------------------------------------------

class TestAriaSnapshotUrlCapture:
    def test_split_aria_key_captures_url(self):
        c = _c()
        role, name, extras = c._split_aria_key('link "Go" [url=https://example.com]')
        assert role == "link"
        assert name == "Go"
        assert extras.get("url") == "https://example.com"

    def test_split_aria_key_no_url(self):
        c = _c()
        role, name, extras = c._split_aria_key('button "Send"')
        assert role == "button"
        assert name == "Send"
        assert "url" not in extras

    def test_aria_leaf_from_string_captures_url(self):
        c = _c()
        node = c._aria_leaf_from_string('link "Docs" [url=https://docs.example.com]')
        assert node["role"] == "link"
        assert node["name"] == "Docs"
        assert node.get("url") == "https://docs.example.com"

    def test_aria_leaf_from_string_no_url(self):
        c = _c()
        node = c._aria_leaf_from_string('link "Home"')
        assert node["role"] == "link"
        assert "url" not in node

    def test_line_parser_captures_url_attribute(self):
        c = _c()
        yaml_text = '- link "Go" [url=https://go.example.com]\n'
        result = c._aria_snapshot_line_parser(yaml_text)
        assert result is not None
        # Find the link node
        def find_node(node, role):
            if node.get("role") == role:
                return node
            for ch in node.get("children", []):
                found = find_node(ch, role)
                if found:
                    return found
            return None
        link_node = find_node(result, "link")
        assert link_node is not None
        assert link_node.get("url") == "https://go.example.com"

    def test_aria_yaml_to_tree_captures_url_via_split_key(self):
        """PyYAML path: url in bracket attrs is captured on the node."""
        c = _c()
        # Simulate what PyYAML would parse: a dict key with brackets
        data = [{'link "Visit" [url=https://visit.example.com]': None}]
        node = c._aria_yaml_to_tree(data)
        def find_node(n, role):
            if n.get("role") == role:
                return n
            for ch in n.get("children", []):
                found = find_node(ch, role)
                if found:
                    return found
            return None
        link_node = find_node(node, "link")
        assert link_node is not None
        assert link_node.get("url") == "https://visit.example.com"


# ---------------------------------------------------------------------------
# aria_snapshot parser captures checked state
# ---------------------------------------------------------------------------

class TestAriaSnapshotCheckedState:
    def test_split_aria_key_captures_checked_boolean(self):
        c = _c()
        role, name, extras = c._split_aria_key('checkbox "Subscribe" [checked=false]')
        assert role == "checkbox"
        assert name == "Subscribe"
        assert extras.get("checked") is False

    def test_aria_leaf_from_string_captures_checked_flag(self):
        c = _c()
        node = c._aria_leaf_from_string('checkbox "Subscribe" [checked] [ref=e8]')
        assert node["role"] == "checkbox"
        assert node["name"] == "Subscribe"
        assert node.get("checked") is True
        assert node.get("ref") == "e8"

    def test_line_parser_captures_checked_attribute(self):
        c = _c()
        yaml_text = '- checkbox "Subscribe" [checked=true]\n'
        result = c._aria_snapshot_line_parser(yaml_text)
        assert result is not None

        def find_node(node, role):
            if node.get("role") == role:
                return node
            for ch in node.get("children", []):
                found = find_node(ch, role)
                if found:
                    return found
            return None

        checkbox_node = find_node(result, "checkbox")
        assert checkbox_node is not None
        assert checkbox_node.get("checked") is True


# ---------------------------------------------------------------------------
# aria_snapshot parser captures expanded state
# ---------------------------------------------------------------------------

class TestAriaSnapshotExpandedState:
    def test_split_aria_key_captures_expanded_boolean(self):
        c = _c()
        role, name, extras = c._split_aria_key('button "Filters" [expanded=false]')
        assert role == "button"
        assert name == "Filters"
        assert extras.get("expanded") is False

    def test_aria_leaf_from_string_captures_expanded_flag(self):
        c = _c()
        node = c._aria_leaf_from_string('button "Filters" [expanded=true] [ref=e9]')
        assert node["role"] == "button"
        assert node["name"] == "Filters"
        assert node.get("expanded") is True
        assert node.get("ref") == "e9"

    def test_line_parser_captures_expanded_attribute(self):
        c = _c()
        yaml_text = '- button "Filters" [expanded=false]\n'
        result = c._aria_snapshot_line_parser(yaml_text)
        assert result is not None

        def find_node(node, role):
            if node.get("role") == role:
                return node
            for ch in node.get("children", []):
                found = find_node(ch, role)
                if found:
                    return found
            return None

        button_node = find_node(result, "button")
        assert button_node is not None
        assert button_node.get("expanded") is False


# ---------------------------------------------------------------------------
# C-P1: Ref-tagged aria snapshot
# ---------------------------------------------------------------------------

class TestAriaSnapshotRefTagging:
    def test_aria_leaf_captures_ref(self):
        c = _c()
        node = c._aria_leaf_from_string('textbox "Name:" [ref=e5]')
        assert node["role"] == "textbox"
        assert node["name"] == "Name:"
        assert node.get("ref") == "e5"

    def test_aria_leaf_captures_ref_and_url_together(self):
        c = _c()
        node = c._aria_leaf_from_string('link "Go" [ref=e2] [url=https://go.com]')
        assert node["role"] == "link"
        assert node.get("ref") == "e2"
        assert node.get("url") == "https://go.com"

    def test_aria_leaf_no_ref_not_present(self):
        c = _c()
        node = c._aria_leaf_from_string('button "Send"')
        assert "ref" not in node

    def test_split_aria_key_captures_ref(self):
        c = _c()
        role, name, extras = c._split_aria_key('textbox "Search" [ref=e10]')
        assert role == "textbox"
        assert name == "Search"
        assert extras.get("ref") == "e10"

    def test_split_aria_key_ref_and_url(self):
        c = _c()
        role, name, extras = c._split_aria_key('link "Page" [ref=e1] [url=https://page.com]')
        assert extras.get("ref") == "e1"
        assert extras.get("url") == "https://page.com"

    def test_line_parser_captures_ref(self):
        c = _c()
        yaml_text = '- textbox "Email" [ref=e3]\n'
        result = c._aria_snapshot_line_parser(yaml_text)
        assert result is not None
        def find_role(node, role):
            if node.get("role") == role:
                return node
            for ch in node.get("children", []):
                found = find_role(ch, role)
                if found:
                    return found
            return None
        tb_node = find_role(result, "textbox")
        assert tb_node is not None
        assert tb_node.get("ref") == "e3"

    def test_line_parser_ref_removed_from_name(self):
        """The [ref=...] token must not leak into role/name/value fields."""
        c = _c()
        yaml_text = '- button "Submit" [ref=e7]\n'
        result = c._aria_snapshot_line_parser(yaml_text)

        def find_role(node, role):
            if node.get("role") == role:
                return node
            for ch in node.get("children", []):
                found = find_role(ch, role)
                if found:
                    return found
            return None

        btn = find_role(result, "button")
        assert btn is not None
        assert btn["name"] == "Submit"
        assert "ref=e7" not in btn["name"]
        assert btn.get("ref") == "e7"

    def test_ref_excluded_from_fingerprint(self):
        """Adding ref to a node must not change the structural fingerprint."""
        c = _c()
        tree_without_ref = {
            "role": "RootWebArea",
            "name": "Page",
            "children": [
                {"role": "button", "name": "Submit", "value": "", "children": []},
            ],
        }
        tree_with_ref = {
            "role": "RootWebArea",
            "name": "Page",
            "children": [
                {"role": "button", "name": "Submit", "value": "", "ref": "e7", "children": []},
            ],
        }
        fp1 = c._generate_fingerprint(tree_without_ref)
        fp2 = c._generate_fingerprint(tree_with_ref)
        assert fp1 == fp2, "ref key must not affect structural fingerprint"

    def test_ref_key_not_in_to_markdown_output(self):
        """to_markdown should not include ref= tokens in its output."""
        c = _c()
        tree = {"role": "button", "name": "Go", "ref": "e1", "value": "", "children": []}
        md = c.to_markdown(tree)
        assert "ref=" not in md

    def test_ref_key_not_in_to_prose_markdown_output(self):
        """to_prose_markdown should not include ref= tokens in its output."""
        c = _c()
        tree = {"role": "button", "name": "Go", "ref": "e1", "value": "", "children": []}
        md = c.to_prose_markdown(tree)
        assert "ref=" not in md

    def test_aria_yaml_to_tree_captures_ref(self):
        """PyYAML path: [ref=eN] captured on node via _split_aria_key extras."""
        c = _c()
        data = [{'button "Click" [ref=e9]': None}]
        node = c._aria_yaml_to_tree(data)
        def find_role(n, role):
            if n.get("role") == role:
                return n
            for ch in n.get("children", []):
                found = find_role(ch, role)
                if found:
                    return found
            return None
        btn = find_role(node, "button")
        assert btn is not None
        assert btn.get("ref") == "e9"
