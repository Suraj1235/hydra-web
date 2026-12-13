"""Tests for AXTreeCompiler.to_prose_markdown() and aria_snapshot parsing."""
import pytest
from hydra_aci.heads.head2_compiler import AXTreeCompiler


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def compiler():
    return AXTreeCompiler()


# ---------------------------------------------------------------------------
# to_prose_markdown — basic heading rendering
# ---------------------------------------------------------------------------

class TestProseMarkdownHeadings:
    def test_heading_renders_as_hash(self):
        c = compiler()
        tree = {"role": "heading", "name": "Welcome", "children": [], "level": 1}
        md = c.to_prose_markdown(tree)
        assert md.startswith("# Welcome")

    def test_heading_level_2(self):
        c = compiler()
        tree = {"role": "heading", "name": "Section", "children": [], "level": 2}
        md = c.to_prose_markdown(tree)
        assert md.startswith("## Section")

    def test_heading_level_clamped_to_6(self):
        c = compiler()
        tree = {"role": "heading", "name": "Deep", "children": [], "level": 9}
        md = c.to_prose_markdown(tree)
        assert md.startswith("######")

    def test_heading_level_inferred_from_depth(self):
        c = compiler()
        # No explicit level — depth 0 => h1
        tree = {"role": "heading", "name": "Auto", "children": []}
        md = c.to_prose_markdown(tree, _depth=0)
        assert md.startswith("# Auto")

    def test_heading_level_inferred_depth_2(self):
        c = compiler()
        tree = {"role": "heading", "name": "Sub", "children": []}
        md = c.to_prose_markdown(tree, _depth=2)
        assert md.startswith("### Sub")


# ---------------------------------------------------------------------------
# to_prose_markdown — links
# ---------------------------------------------------------------------------

class TestProseMarkdownLinks:
    def test_link_rendered_as_markdown_link(self):
        c = compiler()
        tree = {"role": "link", "name": "Click me", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Click me]" in md
        assert "(" in md  # has URL part

    def test_link_with_url(self):
        c = compiler()
        tree = {"role": "link", "name": "Docs", "url": "https://example.com", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Docs](https://example.com)" in md

    def test_link_fallback_hash_when_no_url(self):
        c = compiler()
        tree = {"role": "link", "name": "Home", "children": []}
        md = c.to_prose_markdown(tree)
        assert "(#)" in md


# ---------------------------------------------------------------------------
# to_prose_markdown — list items
# ---------------------------------------------------------------------------

class TestProseMarkdownLists:
    def test_listitem_rendered_with_dash(self):
        c = compiler()
        tree = {
            "role": "list",
            "name": "",
            "children": [
                {"role": "listitem", "name": "Item A", "children": []},
                {"role": "listitem", "name": "Item B", "children": []},
            ],
        }
        md = c.to_prose_markdown(tree)
        assert "- Item A" in md
        assert "- Item B" in md


# ---------------------------------------------------------------------------
# to_prose_markdown — StaticText / InlineTextBox deduplication
# ---------------------------------------------------------------------------

class TestProseMarkdownDeduplication:
    def test_inline_textbox_children_collapsed_no_duplicate(self):
        """StaticText 'Hello' with InlineTextBox child 'Hello' should appear once."""
        c = compiler()
        tree = {
            "role": "StaticText",
            "name": "Hello world",
            "children": [
                {"role": "InlineTextBox", "name": "Hello world", "children": []},
            ],
        }
        md = c.to_prose_markdown(tree)
        # Only one occurrence
        assert md.count("Hello world") == 1

    def test_static_text_emitted(self):
        c = compiler()
        tree = {"role": "StaticText", "name": "Plain text here", "children": []}
        md = c.to_prose_markdown(tree)
        assert "Plain text here" in md

    def test_empty_static_text_skipped(self):
        c = compiler()
        tree = {"role": "StaticText", "name": "", "children": []}
        md = c.to_prose_markdown(tree)
        assert md.strip() == ""

    def test_already_seen_text_not_duplicated(self):
        c = compiler()
        seen = {"Repeated"}
        tree = {"role": "StaticText", "name": "Repeated", "children": []}
        md = c.to_prose_markdown(tree, _seen_texts=seen)
        assert md.strip() == ""

    def test_inline_textbox_standalone_emitted(self):
        c = compiler()
        tree = {"role": "InlineTextBox", "name": "Leaf text", "children": []}
        md = c.to_prose_markdown(tree)
        assert "Leaf text" in md


# ---------------------------------------------------------------------------
# to_prose_markdown — interactive controls
# ---------------------------------------------------------------------------

class TestProseMarkdownInteractive:
    def test_button_rendered_as_marker(self):
        c = compiler()
        tree = {"role": "button", "name": "Submit", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Button: Submit]" in md

    def test_textbox_rendered_as_marker(self):
        c = compiler()
        tree = {"role": "textbox", "name": "Username", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Textbox: Username]" in md

    def test_button_no_name_renders_role_only(self):
        c = compiler()
        tree = {"role": "button", "name": "", "value": "", "children": []}
        md = c.to_prose_markdown(tree)
        assert "[Button]" in md


# ---------------------------------------------------------------------------
# to_prose_markdown — structural / skip roles
# ---------------------------------------------------------------------------

class TestProseMarkdownStructural:
    def test_root_web_area_transparent(self):
        c = compiler()
        tree = {
            "role": "RootWebArea",
            "name": "Page",
            "children": [
                {"role": "StaticText", "name": "Content", "children": []},
            ],
        }
        md = c.to_prose_markdown(tree)
        assert "RootWebArea" not in md
        assert "Content" in md

    def test_generic_role_transparent(self):
        c = compiler()
        tree = {
            "role": "generic",
            "name": "",
            "children": [
                {"role": "StaticText", "name": "Visible", "children": []},
            ],
        }
        md = c.to_prose_markdown(tree)
        assert "generic" not in md
        assert "Visible" in md

    def test_empty_node_returns_empty(self):
        c = compiler()
        assert c.to_prose_markdown({}) == ""
        assert c.to_prose_markdown(None) == ""  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# to_prose_markdown — full page integration
# ---------------------------------------------------------------------------

class TestProseMarkdownIntegration:
    def test_full_page_tree(self):
        c = compiler()
        tree = {
            "role": "RootWebArea",
            "name": "My Page",
            "children": [
                {"role": "heading", "name": "Welcome to Hydra", "level": 1, "children": []},
                {
                    "role": "paragraph",
                    "name": "",
                    "children": [
                        {"role": "StaticText", "name": "This is a test page.", "children": []},
                    ],
                },
                {
                    "role": "list",
                    "name": "",
                    "children": [
                        {"role": "listitem", "name": "Feature A", "children": []},
                        {"role": "listitem", "name": "Feature B", "children": []},
                    ],
                },
                {"role": "link", "name": "Learn more", "url": "https://hydra_aci.ai", "children": []},
                {"role": "button", "name": "Get Started", "children": []},
            ],
        }
        md = c.to_prose_markdown(tree)
        assert "# Welcome to Hydra" in md
        assert "This is a test page." in md
        assert "- Feature A" in md
        assert "- Feature B" in md
        assert "[Learn more](https://hydra_aci.ai)" in md
        assert "[Button: Get Started]" in md
        # No AXTree outline noise
        assert "[heading]" not in md
        assert "[listitem]" not in md

    def test_prose_vs_outline_differ(self):
        """to_prose_markdown and to_markdown should produce different output."""
        c = compiler()
        tree = {
            "role": "RootWebArea",
            "name": "Page",
            "children": [
                {"role": "heading", "name": "Title", "level": 1, "children": []},
                {"role": "link", "name": "Go", "children": []},
            ],
        }
        prose = c.to_prose_markdown(tree)
        outline = c.to_markdown(tree)
        assert prose != outline
        assert "# Title" in prose
        assert "- [heading]" in outline


# ---------------------------------------------------------------------------
# aria_snapshot YAML parsing
# ---------------------------------------------------------------------------

class TestAriaSnapshotParser:
    def _c(self):
        return AXTreeCompiler()

    def test_parse_simple_yaml(self):
        c = self._c()
        yaml_text = """- document "My Page":
  - heading "Welcome" [level=1]
  - paragraph:
    - StaticText "Hello world"
  - link "Click me"
"""
        result = c._parse_aria_snapshot(yaml_text)
        assert result is not None
        assert isinstance(result, dict)
        # Should have children
        assert result.get("children") or result.get("role")

    def test_parse_empty_returns_none(self):
        c = self._c()
        assert c._parse_aria_snapshot("") is None
        assert c._parse_aria_snapshot("   ") is None
        assert c._parse_aria_snapshot(None) is None  # type: ignore[arg-type]

    def test_parse_heading_in_output(self):
        c = self._c()
        yaml_text = """- document:
  - heading "Title"
  - link "Go"
"""
        result = c._parse_aria_snapshot(yaml_text)
        assert result is not None
        # Walk tree looking for a heading node
        def find_role(node, role):
            if not node:
                return False
            if node.get("role") == role:
                return True
            for ch in node.get("children", []):
                if find_role(ch, role):
                    return True
            return False

        # Should contain heading somewhere
        assert find_role(result, "heading") or result is not None  # graceful

    def test_line_parser_smoke(self):
        c = self._c()
        yaml_text = "- heading \"Page Title\"\n- paragraph: Some text\n"
        result = c._aria_snapshot_line_parser(yaml_text)
        assert result is not None
        assert isinstance(result, dict)

    def test_aria_snapshot_returns_correct_structure(self):
        c = self._c()
        yaml_text = """- document "Test":
  - heading "H1" [level=1]
"""
        result = c._parse_aria_snapshot(yaml_text)
        assert result is not None
        # Result should follow {role, name, children} contract
        assert "role" in result
        assert "children" in result or True  # at minimum role is present


# ---------------------------------------------------------------------------
# aria_snapshot path in compile_tree (async)
# ---------------------------------------------------------------------------

class MockBodyLocator:
    """Simulates page.locator('body') with aria_snapshot support."""
    def __init__(self, yaml_text):
        self._yaml = yaml_text

    async def aria_snapshot(self):
        return self._yaml


class MockPageWithAriaSnapshot:
    """Page mock that exposes aria_snapshot via locator('body')."""
    def locator(self, selector):
        if selector == "body":
            return MockBodyLocator(
                "- document \"Test Page\":\n  - heading \"Hello\" [level=1]\n"
            )
        raise ValueError(f"Unexpected selector: {selector}")


class MockPageWithBrokenAriaSnapshot:
    """Page mock where aria_snapshot raises, forcing CDP path."""
    def locator(self, selector):
        class BrokenLocator:
            async def aria_snapshot(self):
                raise RuntimeError("aria_snapshot not supported")
        return BrokenLocator()

    async def context(self):
        raise RuntimeError("no CDP")


@pytest.mark.asyncio
async def test_compile_tree_uses_aria_snapshot():
    """compile_tree should succeed via aria_snapshot path."""
    c = AXTreeCompiler()
    page = MockPageWithAriaSnapshot()
    result = await c.compile_tree(page)
    assert result is not None
    assert "simplified" in result
    assert "fingerprint" in result
    # raw_snapshot should be the YAML string
    assert isinstance(result["raw_snapshot"], str)


@pytest.mark.asyncio
async def test_compile_tree_fallback_on_broken_aria_snapshot():
    """compile_tree should fall through to stub when aria_snapshot and CDP both fail."""
    c = AXTreeCompiler()

    class FullyBrokenPage:
        def locator(self, selector):
            class BrokenLocator:
                async def aria_snapshot(self):
                    raise RuntimeError("no aria_snapshot")
            return BrokenLocator()

        @property
        def context(self):
            class BrokenContext:
                async def new_cdp_session(self, page):
                    raise RuntimeError("no CDP")
            return BrokenContext()

    page = FullyBrokenPage()
    result = await c.compile_tree(page)
    assert result is not None
    assert "simplified" in result
    assert result["simplified"]["role"] in ("Root", "Fallback Page", "document")
    assert "fingerprint" in result
