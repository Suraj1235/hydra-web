"""R0 (FLIP_PLAN heavy-SPA precondition): Head 2's empty-stub fallback must
recover the page's NAMED clickables (buttons/links/[role=button]/submit inputs
with visible text) via direct DOM, not just inputs.

When the AXTree read fails -- a non-Chromium stealth engine where CDP
Accessibility.getFullAXTree is unavailable (camoufox/Firefox), or a heavy SPA
that times out the read -- the tree is an empty stub, so the page's primary
nav/action controls ("Search for flights", "Concerts", "Sign in") never became
click tools and the agent had only recovered inputs to work with (the live
C10/C11 "0 useful steps" degradation). _enrich_named_clickables recovers them
AXTree-independently. It is called ONLY on the stub path, so a healthy CDP/aria
tree is untouched (zero regression risk); and it is deduped against clickables
already named in the tree, so it is a no-op where the tree already has them.
"""
from __future__ import annotations

import pytest

from hydra_aci.heads.head2_compiler import AXTreeCompiler


class _NamedPage:
    def __init__(self, items):
        self._items = items

    async def evaluate(self, js, *args, **kwargs):
        return self._items


@pytest.mark.asyncio
async def test_named_clickables_recovered_on_empty_stub():
    compiler = AXTreeCompiler()
    stub = {"role": "RootWebArea", "name": "", "value": "", "children": []}
    page = _NamedPage([
        {"selector": "#search", "name": "Search for flights", "role": "button"},
        {"selector": '[data-hydra-nc="0"]', "name": "Concerts", "role": "link"},
    ])
    await compiler._enrich_named_clickables(page, stub)
    by_name = {c["name"]: c for c in stub["children"]}
    assert "Search for flights" in by_name and "Concerts" in by_name
    # exact selector carried for head4 to emit a precise click tool
    assert by_name["Search for flights"]["selector_hint"] == "#search"
    assert by_name["Search for flights"]["role"] == "button"
    assert by_name["Concerts"]["role"] == "link"


@pytest.mark.asyncio
async def test_named_clickables_dedup_against_existing_tree_node():
    compiler = AXTreeCompiler()
    tree = {
        "role": "RootWebArea", "name": "", "value": "",
        "children": [
            {"role": "button", "name": "Search for flights", "value": "", "children": []},
        ],
    }
    page = _NamedPage([{"selector": "#s", "name": "Search for flights", "role": "button"}])
    await compiler._enrich_named_clickables(page, tree)
    assert sum(1 for c in tree["children"] if c.get("name") == "Search for flights") == 1


@pytest.mark.asyncio
async def test_named_clickables_noop_without_evaluate():
    compiler = AXTreeCompiler()
    stub = {"role": "RootWebArea", "name": "", "value": "", "children": []}

    class _NoEval:
        pass

    await compiler._enrich_named_clickables(_NoEval(), stub)  # must not raise
    assert stub["children"] == []


@pytest.mark.asyncio
async def test_named_clickables_noop_when_evaluate_raises():
    compiler = AXTreeCompiler()
    stub = {"role": "RootWebArea", "name": "", "value": "", "children": []}

    class _Boom:
        async def evaluate(self, js, *a, **k):
            raise RuntimeError("JS failure / engine mismatch")

    await compiler._enrich_named_clickables(_Boom(), stub)  # degrades, no regression
    assert stub["children"] == []
