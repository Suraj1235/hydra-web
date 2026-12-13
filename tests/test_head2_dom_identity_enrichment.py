"""Regression tests for Head 2's DOM-identity enrichment of the CDP AXTree read.

Models the LIVE S3 form-fill failure (see the fix root-cause):

  A real DOM form exposes an ``<input name="full_name" id="full-name-input">``
  whose visible ``<label for="full-name-input">Full Name:</label>`` becomes the
  AXTree's *computed accessible name* ("Full Name:") -- NOT the literal HTML
  ``name``/``id`` attribute. Before this fix, ``head2_compiler`` dropped the
  real attributes entirely: CDP's ``Accessibility.getFullAXTree`` only carries
  ARIA/accessibility properties, so H4's exact-match selector branch
  (``input[name="full_name"]`` / ``#id``) could never fire and every form-fill
  was rescued downstream by H5's fuzzy ``adaptive_locate`` text-similarity
  heuristic -- an M1 "wrong path" divergence from the structured-before-fuzzy
  spine even when the answer was right.

  The fix issues ONE best-effort ``DOM.getDocument`` read over the SAME cdp
  session and threads the real ``name``/``id`` in as ``dom_name``/``dom_id``,
  so the deterministic exact-match selector fires. These tests lock that in and
  verify honest degradation (a failing/absent ``DOM.getDocument`` leaves
  ``dom_*`` absent, exactly as before).
"""

import pytest

from hydra_aci.heads.head2_compiler import AXTreeCompiler
from hydra_aci.heads.head4_schema import SchemaEngine


# --- CDP fixtures -----------------------------------------------------------

# One RootWebArea + one textbox whose backendDOMNodeId (42) matches the real
# <input> in the DOM document below. The AX ``name`` is the label text only.
_AX_TREE = {
    "nodes": [
        {
            "nodeId": "1",
            "role": {"value": "RootWebArea"},
            "name": {"value": "Signup"},
            "childIds": ["2"],
        },
        {
            "nodeId": "2",
            "role": {"value": "textbox"},
            "name": {"value": "Full Name:"},
            "backendDOMNodeId": 42,
            "childIds": [],
        },
    ]
}

# DOM document whose <input backendNodeId=42> carries the real name/id.
_DOM_DOC = {
    "root": {
        "nodeName": "#document",
        "backendNodeId": 1,
        "children": [
            {
                "nodeName": "HTML",
                "backendNodeId": 2,
                "children": [
                    {
                        "nodeName": "BODY",
                        "backendNodeId": 3,
                        "children": [
                            {
                                "nodeName": "INPUT",
                                "backendNodeId": 42,
                                "attributes": [
                                    "name", "full_name",
                                    "id", "full-name-input",
                                    "type", "text",
                                ],
                                "children": [],
                            }
                        ],
                    }
                ],
            }
        ],
    }
}


class _EnrichedCdpPage:
    """A page with no ``accessibility``/``locator`` attrs (so compile_tree goes
    straight to CDP). The fake cdp answers both ``Accessibility.getFullAXTree``
    and ``DOM.getDocument``. ``dom_ok=False`` makes ``DOM.getDocument`` raise,
    modelling honest degradation to the pre-fix behaviour."""

    def __init__(self, dom_ok: bool = True):
        self._dom_ok = dom_ok

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            return _AX_TREE
        if command == "DOM.getDocument":
            if not self._dom_ok:
                raise RuntimeError("DOM.getDocument unsupported")
            return _DOM_DOC
        return {}

    async def detach(self):
        pass


@pytest.mark.asyncio
async def test_cdp_read_enriches_textbox_with_real_dom_name_and_id():
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_EnrichedCdpPage(dom_ok=True))

    simplified = result["simplified"]
    textbox = simplified["children"][0]

    assert textbox["role"] == "textbox"
    # The computed accessible name (label text) is still present...
    assert textbox["name"] == "Full Name:"
    # ...but the REAL DOM attributes are now attached from the enrichment.
    assert textbox["dom_name"] == "full_name"
    assert textbox["dom_id"] == "full-name-input"
    assert textbox["dom_tag"] == "input"


@pytest.mark.asyncio
async def test_cdp_read_degrades_to_dom_absent_when_dom_getdocument_fails():
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_EnrichedCdpPage(dom_ok=False))

    textbox = result["simplified"]["children"][0]

    # Honest degradation: no enrichment, exactly the pre-fix behaviour.
    assert "dom_name" not in textbox
    assert "dom_id" not in textbox
    # The AXTree read itself still succeeds (never failed by enrichment).
    assert textbox["role"] == "textbox"
    assert textbox["name"] == "Full Name:"


@pytest.mark.asyncio
async def test_enrichment_flows_end_to_end_into_h4_exact_match_selector():
    """The whole point: with enrichment, H4 emits a precise exact-match
    selector so the deterministic path -- not the fuzzy fallback -- fills the
    form (the M1 intended-pathway requirement for S3)."""
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_EnrichedCdpPage(dom_ok=True))

    tools = SchemaEngine().compile_schema(result["simplified"])
    input_tools = [t for t in tools if t["meta"].get("action") == "type"]
    assert input_tools, "expected an input_* tool for the textbox"

    selector = input_tools[0]["meta"]["selector"]
    assert 'input[name="full_name"]' in selector
    assert '[id="full-name-input"]' in selector
    # The provably-wrong accessible-name probes must stay absent.
    assert 'input[name*="Full Name:"]' not in selector


def test_simplify_cdp_nodes_backward_compatible_without_map():
    """Called with no dom_attr_map (legacy callers / older paths) it must
    behave exactly as before -- dom_* absent."""
    compiler = AXTreeCompiler()
    simplified = compiler._simplify_cdp_nodes(_AX_TREE["nodes"])

    textbox = simplified["children"][0]
    assert textbox["role"] == "textbox"
    assert "dom_name" not in textbox
    assert "dom_id" not in textbox


@pytest.mark.asyncio
async def test_read_dom_identity_map_honors_bounded_cap():
    """The enrichment walk stops at MAX_DOM_ENRICH so a pathological DOM cannot
    blow the compile budget with an unbounded map."""

    # Build a flat BODY with far more than the cap of form controls.
    many_inputs = [
        {
            "nodeName": "INPUT",
            "backendNodeId": 1000 + i,
            "attributes": ["name", f"f{i}", "id", f"i{i}"],
            "children": [],
        }
        for i in range(500)
    ]
    big_doc = {
        "root": {
            "nodeName": "#document",
            "backendNodeId": 1,
            "children": [
                {"nodeName": "BODY", "backendNodeId": 2, "children": many_inputs}
            ],
        }
    }

    class _Cdp:
        async def send(self, command, params=None):
            if command == "DOM.getDocument":
                return big_doc
            return {}

    compiler = AXTreeCompiler()
    dom_map = await compiler._read_dom_identity_map(_Cdp(), timeout=5.0)

    assert len(dom_map) <= 200
    assert len(dom_map) == 200
    assert dom_map[1000]["tag"] == "input"


class _LabelIdentityPage:
    """Legacy/ARIA snapshots expose label text but not a backend DOM id.

    KFF's state control is the concrete live example: the AX node is named
    ``1. Select a State`` while the DOM identity is ``select#state-dd`` with
    ``name=state``.  A name/placeholder-only CDP map cannot join those shapes.
    """

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "DOM.getDocument":
            return {
                "root": {
                    "nodeName": "#document",
                    "backendNodeId": 1,
                    "children": [
                        {
                            "nodeName": "SELECT",
                            "backendNodeId": 42,
                            "attributes": ["name", "state", "id", "state-dd"],
                            "children": [],
                        }
                    ],
                }
            }
        return {}

    async def detach(self):
        pass

    async def evaluate(self, script, *args, **kwargs):
        if "labels" in script and "dom_tag" not in script:
            return [
                {
                    "name": "state",
                    "id": "state-dd",
                    "placeholder": "",
                    "label": "1. Select a State",
                    "tag": "select",
                }
            ]
        return []


@pytest.mark.asyncio
async def test_legacy_ax_label_joins_to_native_select_dom_identity():
    """Associated label text must recover the precise native-select tool."""
    compiler = AXTreeCompiler()
    simplified = {
        "role": "document",
        "name": "KFF calculator",
        "children": [{"role": "combobox", "name": "1. Select a State"}],
    }

    await compiler._enrich_input_dom_identity(_LabelIdentityPage(), simplified)

    state = simplified["children"][0]
    assert state["dom_name"] == "state"
    assert state["dom_id"] == "state-dd"
    assert state["dom_tag"] == "select"

    tools = SchemaEngine().compile_schema(simplified)
    state_tool = next(
        tool
        for tool in tools
        if tool.get("meta", {}).get("target_name") == "1. Select a State"
    )
    assert state_tool["meta"]["action"] == "select_option"
    assert '[id="state-dd"]' in state_tool["meta"]["selector"]


class _RepeatedLabelIdentityPage:
    """KFF-style ordered controls with repeated labels and an unnamed age select."""

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        raise RuntimeError("legacy snapshot path has no backend ids")

    async def evaluate(self, script, *args, **kwargs):
        if "labels" not in script:
            return []
        return [
            {"name": "state", "id": "state-dd", "label": "State", "tag": "select", "type": "select-one"},
            {"name": "employer-coverage", "id": "employer-yes", "label": "Yes", "tag": "input", "type": "radio"},
            {"name": "employer-coverage", "id": "employer-no", "label": "No", "tag": "input", "type": "radio"},
            {"name": "adult-count", "id": "number-adults", "label": "Adults", "tag": "select", "type": "select-one"},
            {"name": "adults[0][age]", "id": "", "label": "", "tag": "select", "type": "select-one"},
            {"name": "adults[0][tobacco]", "id": "tobacco-yes", "label": "Yes", "tag": "input", "type": "radio"},
            {"name": "adults[0][tobacco]", "id": "tobacco-no", "label": "No", "tag": "input", "type": "radio"},
        ]


@pytest.mark.asyncio
async def test_ordered_census_disambiguates_repeated_labels_and_names_unlabelled_select():
    compiler = AXTreeCompiler()
    simplified = {
        "role": "document",
        "children": [
            {"role": "combobox", "name": "State"},
            {"role": "radio", "name": "Yes"},
            {"role": "radio", "name": "No"},
            {"role": "combobox", "name": "Adults"},
            {"role": "combobox", "name": ""},
            {"role": "radio", "name": "Yes"},
            {"role": "radio", "name": "No"},
        ],
    }

    await compiler._enrich_input_dom_identity(_RepeatedLabelIdentityPage(), simplified)

    controls = simplified["children"]
    assert controls[2]["dom_id"] == "employer-no"
    assert controls[4]["dom_name"] == "adults[0][age]"
    assert controls[4]["dom_tag"] == "select"
    assert controls[4]["name"] == "adults[0][age]"
    assert controls[6]["dom_id"] == "tobacco-no"

    tools = SchemaEngine().compile_schema(simplified)
    age = next(
        tool
        for tool in tools
        if tool.get("meta", {}).get("target_name") == "adults[0][age]"
    )
    assert age["meta"]["action"] == "select_option"
    assert 'select[name="adults[0][age]"]' in age["meta"]["selector"]


# --- DOM-input fallback (kayak-style search widgets the AX snapshot misses) ---

class _DomInputPage:
    """CDP-path page whose AX tree has NO input controls, but whose DOM exposes
    two visible search inputs (kayak's Origin/Destination flight fields) that the
    accessibility snapshot never surfaces. ``evaluate`` answers the H2
    dom-inputs probe with those inputs (and nothing for the other DOM probes)."""

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            return {
                "nodes": [
                    {
                        "nodeId": "1",
                        "role": {"value": "RootWebArea"},
                        "name": {"value": "Kayak Flights"},
                        "childIds": [],
                    }
                ]
            }
        return {}

    async def detach(self):
        pass

    async def evaluate(self, js, *args, **kwargs):
        # Only the dom-inputs probe (uses the data-hydra-in marker) returns rows;
        # the clickable/contenteditable probes get nothing.
        if "data-hydra-in" in js:
            return [
                {"selector": '[data-hydra-in="0"]', "name": "Origin location"},
                {"selector": '[data-hydra-in="1"]', "name": "Destination location"},
            ]
        return []


@pytest.mark.asyncio
async def test_dom_input_fallback_surfaces_snapshot_missed_search_inputs():
    """A search widget whose ``<input aria-label=...>`` controls never appear in
    the AX/aria snapshot (kayak From/To) must still become typeable ``input_*``
    tools via the DOM-input fallback, so the agent can fill the form instead of
    clicking promo links."""
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_DomInputPage())

    simplified = result["simplified"]
    textbox_names = [
        c.get("name")
        for c in simplified.get("children", [])
        if isinstance(c, dict) and c.get("role") == "textbox"
    ]
    assert "Origin location" in textbox_names
    assert "Destination location" in textbox_names

    tools = SchemaEngine().compile_schema(simplified)
    input_tools = [t for t in tools if (t.get("meta") or {}).get("action") == "type"]
    targets = {(t["meta"].get("target_name") or "") for t in input_tools}
    assert "Origin location" in targets
    assert "Destination location" in targets
    # The synthetic stable selector is threaded through to the tool.
    origin = next(t for t in input_tools if t["meta"].get("target_name") == "Origin location")
    assert '[data-hydra-in="0"]' in (origin["meta"].get("selector") or "")


class _DomInputDupePage(_DomInputPage):
    """AX tree ALREADY exposes an 'Origin location' textbox; the DOM fallback
    must not double-add it (dedup by accessible name)."""

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            return {
                "nodes": [
                    {"nodeId": "1", "role": {"value": "RootWebArea"},
                     "name": {"value": "Kayak"}, "childIds": ["2"]},
                    {"nodeId": "2", "role": {"value": "textbox"},
                     "name": {"value": "Origin location"}, "childIds": []},
                ]
            }
        return {}


@pytest.mark.asyncio
async def test_dom_input_fallback_dedups_against_snapshot_inputs():
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_DomInputDupePage())
    names = [
        c.get("name")
        for c in result["simplified"].get("children", [])
        if isinstance(c, dict) and c.get("role") == "textbox"
    ]
    # 'Origin location' present exactly once (snapshot's, not doubled); the new
    # 'Destination location' still added.
    assert names.count("Origin location") == 1
    assert "Destination location" in names


class _HeavyStubInputsPage:
    """A heavy JS page whose CDP AXTree read ALWAYS times out (both primary and
    retry) -> compile_tree falls to the empty stub. But the DOM has real search
    inputs; the stub-path direct-DOM fallback must still surface them as
    typeable ``input_*`` tools (kayak/ticketmaster 'heavy-page' recovery)."""

    @property
    def context(self):
        return self

    async def new_cdp_session(self, page):
        return self

    async def send(self, command, params=None):
        if command == "Accessibility.getFullAXTree":
            raise RuntimeError("AXTree read timed out (heavy page)")
        return {}

    async def detach(self):
        pass

    async def wait_for_load_state(self, *args, **kwargs):
        return None

    async def evaluate(self, js, *args, **kwargs):
        if "data-hydra-in" in js:
            return [
                {"selector": '[data-hydra-in="0"]', "name": "Origin location"},
                {"selector": '[data-hydra-in="1"]', "name": "Destination location"},
            ]
        return []


@pytest.mark.asyncio
async def test_heavy_page_axtree_failure_still_recovers_dom_inputs():
    """When the AXTree read fails on a heavy page, the mount used to be zero-tool.
    The stub-path DOM fallback must recover the visible search inputs so the
    agent can still drive the form."""
    compiler = AXTreeCompiler()
    result = await compiler.compile_tree(_HeavyStubInputsPage())

    simplified = result["simplified"]
    names = [
        c.get("name")
        for c in simplified.get("children", [])
        if isinstance(c, dict) and c.get("role") == "textbox"
    ]
    assert "Origin location" in names
    assert "Destination location" in names

    tools = SchemaEngine().compile_schema(simplified)
    targets = {(t["meta"].get("target_name") or "")
               for t in tools if (t.get("meta") or {}).get("action") == "type"}
    assert "Origin location" in targets
    assert "Destination location" in targets
