"""Regression tests for Head 2's icon-only clickable enrichment.

Models the LIVE C24 saucedemo checkout failure (confirmed root cause):

  saucedemo's cart icon is ``<a class="shopping_cart_link"
  data-test="shopping-cart-link">`` -- an icon-only link with NO accessible
  name (no text, no aria-label). head4's click branch skips nameless controls
  (``if name:``), so the compiled inventory catalog had click tools for the
  hamburger menu, every product, and the social links -- but NO cart/checkout
  navigation tool. The driving model, given no way to open the cart, clicked
  the hamburger menu instead and the checkout flow dead-ended.

  The fix mirrors the existing ``_enrich_dom_inputs`` / ``_enrich_contenteditable``
  pattern: a bounded, idempotent DOM pass (``_enrich_icon_clickables``) finds
  visible actionable ``a`` / ``button`` / ``[role=button]`` elements with NO
  accessible name but a meaningful machine token (priority: data-test >
  href basename > id > class-token), stamps a stable selector, and injects a
  synthetic link/button node with a derived name + ``selector_hint`` so head4
  emits a real click tool with an EXACT selector. Named links are untouched
  (they already compile), and derived names that duplicate an existing
  clickable's name are dropped.
"""

from __future__ import annotations

import pytest

from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.heads.head4_schema import SchemaEngine


class _IconClickablePage:
    """CDP-path page whose AX tree has one NAMED link ("Open Menu") and whose
    DOM (mocked ``evaluate``) exposes one icon-only cart link the AX snapshot
    surfaced only as a nameless node. Only the icon-clickables probe (uses the
    data-hydra-ic marker) returns rows."""

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            return {
                "nodes": [
                    {"nodeId": "1", "role": {"value": "RootWebArea"},
                     "name": {"value": "Swag Labs"}, "childIds": ["2"]},
                    {"nodeId": "2", "role": {"value": "button"},
                     "name": {"value": "Open Menu"}, "childIds": []},
                ]
            }
        return {}

    async def detach(self):
        pass

    async def evaluate(self, js, *args, **kwargs):
        if "data-hydra-ic" in js:
            return [
                {"selector": '[data-hydra-ic="0"]',
                 "name": "shopping cart link", "role": "link"},
            ]
        return []


@pytest.mark.asyncio
async def test_icon_only_clickable_becomes_click_tool():
    """An icon-only <a href> with a data-test token but no accessible name must
    become a click tool with an EXACT stamped selector; the named button is
    unchanged (compiled exactly once, via the normal path)."""
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_IconClickablePage())

    simplified = result["simplified"]
    synthetic = [
        c for c in simplified.get("children", [])
        if isinstance(c, dict) and c.get("selector_hint")
        and c.get("role") in ("link", "button")
    ]
    assert len(synthetic) == 1
    assert synthetic[0]["name"] == "shopping cart link"
    assert synthetic[0]["selector_hint"] == '[data-hydra-ic="0"]'

    tools = SchemaEngine().compile_schema(simplified)
    click_tools = [t for t in tools if (t.get("meta") or {}).get("action") == "click"]
    targets = {(t["meta"].get("target_name") or "") for t in click_tools}
    assert "shopping cart link" in targets
    assert "Open Menu" in targets

    cart = next(t for t in click_tools
                if t["meta"].get("target_name") == "shopping cart link")
    # The stamped selector is threaded through EXACTLY (no fuzzy name probes)
    # and flagged exact so the executor resolves it via wait_for_selector.
    assert cart["meta"]["selector"] == '[data-hydra-ic="0"]'
    assert cart["meta"].get("selector_is_exact") is True

    # The named button compiled exactly once -- not doubled by the enrichment.
    assert len([t for t in click_tools
                if t["meta"].get("target_name") == "Open Menu"]) == 1


class _IconClickableDupePage(_IconClickablePage):
    """AX tree ALREADY exposes a link named "shopping cart link"; the probe's
    identically-derived name must be dropped (dedup against named clickables)."""

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            return {
                "nodes": [
                    {"nodeId": "1", "role": {"value": "RootWebArea"},
                     "name": {"value": "Swag Labs"}, "childIds": ["2"]},
                    {"nodeId": "2", "role": {"value": "link"},
                     "name": {"value": "Shopping Cart Link"}, "childIds": []},
                ]
            }
        return {}


@pytest.mark.asyncio
async def test_icon_clickable_dedups_against_named_clickables():
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_IconClickableDupePage())

    simplified = result["simplified"]
    link_names = [
        (c.get("name") or "").lower()
        for c in simplified.get("children", [])
        if isinstance(c, dict) and c.get("role") in ("link", "button")
    ]
    assert link_names.count("shopping cart link") == 1


@pytest.mark.asyncio
async def test_executor_click_resolves_exact_synthetic_selector():
    """The executor must resolve a selector_is_exact click via
    wait_for_selector(selector) -- NOT via text=<derived name> (the icon has no
    text, so a text locator can never match)."""
    from hydra_aci.action_executor import ActionExecutor

    resolved = {}

    class _Element:
        pass

    element = _Element()

    class _Page:
        async def wait_for_selector(self, selector, timeout=None):
            resolved["selector"] = selector
            return element

        async def evaluate(self, *a, **k):
            return True

    clicked = {}

    class _Camouflage:
        async def human_move_and_click(self, page, target_name="", role="",
                                       element=None, fallback_selector=""):
            clicked["element"] = element
            clicked["fallback_selector"] = fallback_selector

    class _Sdk:
        config = None

    executor = ActionExecutor(_Sdk())
    meta = {
        "role": "link",
        "target_name": "shopping cart link",
        "action": "click",
        "selector": '[data-hydra-ic="0"]',
        "selector_is_exact": True,
        "_camouflage": _Camouflage(),
    }
    result = await executor._click(_Page(), meta)

    assert result["success"] is True
    assert resolved["selector"] == '[data-hydra-ic="0"]'
    assert clicked["element"] is element


# --- Real-browser JS derivation test (skips when Chromium is unavailable) ----

@pytest.mark.asyncio
async def test_real_chromium_derives_cart_tool_from_icon_link():
    """The in-page JS itself, against real saucedemo-shaped markup: the
    icon-only cart link (numeric badge only -- NOT a meaningful name) is
    surfaced with a data-test-derived name and a resolvable stamped selector;
    the named About link is NOT surfaced twice."""
    playwright_api = pytest.importorskip("playwright.async_api")
    try:
        playwright = await playwright_api.async_playwright().start()
        browser = await playwright.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - optional browser binary
        pytest.skip(f"Playwright Chromium is not provisioned: {exc}")

    try:
        context = await browser.new_context()
        page = await context.new_page()
        await page.set_content(
            """
            <div style="padding:20px">
              <a class="shopping_cart_link"
                 data-test="shopping-cart-link"
                 style="display:inline-block;width:40px;height:40px">
                <span class="shopping_cart_badge">1</span>
              </a>
              <a id="decorative-anchor"
                 style="display:inline-block;width:40px;height:40px">
                <span>1</span>
              </a>
              <a href="about.html" style="display:inline-block;padding:8px">About</a>
              <button id="react-burger-menu-btn" style="width:60px;height:30px">Open Menu</button>
            </div>
            """
        )

        compiler = AXTreeCompiler()
        result = await compiler.compile_tree(page)
        tools = SchemaEngine().compile_schema(result["simplified"])
        click_tools = [t for t in tools
                       if (t.get("meta") or {}).get("action") == "click"]
        targets = {(t["meta"].get("target_name") or "") for t in click_tools}

        cart = [t for t in click_tools
                if "shopping" in (t["meta"].get("target_name") or "").lower()
                and "cart" in (t["meta"].get("target_name") or "").lower()]
        assert cart, f"no cart click tool derived; click targets={sorted(targets)}"
        selector = cart[0]["meta"].get("selector") or ""
        assert selector
        # The stamped selector resolves to the real <a> element.
        matches = await page.evaluate(
            "(sel) => {const el = document.querySelector(sel);"
            " return el ? el.getAttribute('data-test') : null;}",
            selector,
        )
        assert matches == "shopping-cart-link"

        # Named links/buttons are NOT re-surfaced by the enrichment: exactly
        # one About tool and one Open Menu tool.
        assert len([t for t in click_tools
                    if (t["meta"].get("target_name") or "") == "About"]) == 1
        assert len([t for t in click_tools
                    if (t["meta"].get("target_name") or "") == "Open Menu"]) == 1
        assert not any(
            "decorative" in (t["meta"].get("target_name") or "").lower()
            for t in click_tools
        )
    finally:
        await browser.close()
        await playwright.stop()
