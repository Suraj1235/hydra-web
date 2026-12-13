"""Proves the "one canonical IR across all adapters/surfaces" claim at the
byte level for the framework adapters, and strengthens the T10
``adapter_parity`` benchmark task so it genuinely fans a REAL compiled
capability out across >=3 framework adapters instead of only ever driving
the Hydra SDK's own execute()/scrape() paths.

Every framework adapter's ``from_capabilities()`` ultimately routes through
:meth:`~hydra_aci.adapters.base.BaseAdapter.capabilities_to_tool_descriptors`
(``hydra_aci/adapters/base.py:127``), which projects a single
:class:`~hydra_aci.capabilities.CapabilityDescriptor` into an
adapter-neutral shape (``hydra_aci/adapters/base.py:205``). This module takes
ONE such descriptor -- built the same way
``tests/runtime/test_capability_descriptor.py`` builds one, i.e. a real,
schema-validated ``CapabilityDescriptor``, never a hand-typed literal that
merely mimics one -- and formats it through the Anthropic, OpenAI, CrewAI,
and LangChain adapters. It asserts the SHARED canonical core
(``name`` / ``description`` / ``input_schema``) is byte-identical
(``json.dumps(sort_keys=True)`` equality) across all four, and that the
``hydra`` metadata block is byte-identical wherever an adapter's native
envelope carries it (CrewAI, LangChain). OpenAI's and Anthropic's native
tool-calling envelopes legitimately omit that metadata block entirely --
that is an honest, documented framework-envelope difference, not a
canonical-core divergence, and is asserted explicitly rather than papered
over.
"""

from __future__ import annotations

import json
from typing import Any, Dict
from unittest.mock import MagicMock

import pytest

from hydra_aci.adapters.anthropic import AnthropicAdapter
from hydra_aci.adapters.base import BaseAdapter
from hydra_aci.adapters.crewai import CrewAIToolAdapter
from hydra_aci.adapters.openai import OpenAIAdapter
from hydra_aci.adapters.langchain_tools import from_capabilities as langchain_from_capabilities
from hydra_aci.capabilities import (
    AuthRequirement,
    AvailabilityState,
    CapabilityDescriptor,
    CapabilitySource,
    Condition,
    CostEstimate,
    FreshnessPolicy,
    ProvenanceDescriptor,
    RedactionPolicy,
    TrustLevel,
    VerifierDescriptor,
    capability_id_for,
    semantic_fingerprint,
)
from hydra_aci.side_effects import SideEffect


# ===========================================================================
# One canonical, schema-validated CapabilityDescriptor -- built the exact way
# tests/runtime/test_capability_descriptor.py builds one. This is a REAL
# capability going through pydantic validation (capability_id/fingerprint
# cross-check, JSON-Schema validation, secret-redaction check), not a
# hardcoded dict that merely looks like one.
# ===========================================================================


def _canonical_descriptor() -> CapabilityDescriptor:
    operation = {
        "kind": "http",
        "method": "GET",
        "path": "/api/products",
        "parameter_locations": {"category": "query"},
    }
    input_schema = {
        "type": "object",
        "properties": {"category": {"type": "string", "description": "Product category filter"}},
        "required": [],
    }
    output_schema = {"type": "array", "items": {"type": "object"}}
    verifier = VerifierDescriptor(type="json_schema", checks=("output",))
    fingerprint = semantic_fingerprint(
        origin="https://shop.example",
        operation=operation,
        input_schema=input_schema,
        output_schema=output_schema,
        side_effect=SideEffect.READ_ONLY,
        verifier=verifier,
    )
    payload: Dict[str, Any] = {
        "schema_version": "1",
        "capability_id": capability_id_for(fingerprint),
        "semantic_fingerprint": fingerprint,
        "namespace": "shop_example",
        "name": "shop_example__list_products",
        "description": "List all products in the catalog",
        "intent_tags": ("catalog", "products"),
        "input_schema": input_schema,
        "output_schema": output_schema,
        "source": CapabilitySource.OPENAPI,
        "origin": "https://shop.example",
        "auth_requirements": (AuthRequirement(kind="none"),),
        "side_effect": SideEffect.READ_ONLY,
        "trust": TrustLevel.VERIFIED,
        "confidence": 0.92,
        "freshness": FreshnessPolicy(max_age_seconds=300),
        "cost": CostEstimate(requests=1, bytes=2048, latency_ms=120),
        "runtime_constraints": (),
        "preconditions": (),
        "postconditions": (Condition(kind="output_schema"),),
        "verifier": verifier,
        "fallback_ids": (),
        "provenance": ProvenanceDescriptor(
            source_head="H1",
            discovered_via="openapi",
            artifact_fingerprint="sha256:" + "b" * 64,
        ),
        "redaction_policy": RedactionPolicy(),
        "availability": AvailabilityState.AVAILABLE,
    }
    return CapabilityDescriptor.model_validate(payload)


def _fake_sdk() -> MagicMock:
    """A minimal stand-in sdk -- adapters only need ``.sdk`` to exist for
    __init__; from_capabilities() never touches it."""
    return MagicMock(name="FakeSDK")


def _canonical_core_from(tool_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Extract the shared canonical core from any adapter's native tool
    dict, regardless of envelope shape (OpenAI wraps in
    {"type": "function", "function": {...}}; Anthropic/CrewAI/LangChain are
    flat)."""
    fn = tool_dict.get("function")
    if isinstance(fn, dict):
        return {
            "name": fn.get("name"),
            "description": fn.get("description"),
            "input_schema": fn.get("parameters"),
        }
    return {
        "name": tool_dict.get("name"),
        "description": tool_dict.get("description"),
        "input_schema": tool_dict.get("input_schema")
        if "input_schema" in tool_dict
        else tool_dict.get("parameters"),
    }


def _core_json(tool_dict: Dict[str, Any]) -> str:
    return json.dumps(_canonical_core_from(tool_dict), sort_keys=True)


# ===========================================================================
# 1. Byte-identical canonical core across >=3 real framework adapters
# ===========================================================================


class TestCanonicalCoreIsByteIdenticalAcrossFrameworkAdapters:
    def test_anthropic_openai_crewai_share_byte_identical_canonical_core(self):
        descriptor = _canonical_descriptor()
        sdk = _fake_sdk()

        anthropic_tool = AnthropicAdapter(sdk).from_capabilities([descriptor])[0]
        openai_tool = OpenAIAdapter(sdk).from_capabilities([descriptor])[0]
        crewai_tool = CrewAIToolAdapter(sdk).from_capabilities([descriptor])[0]

        anthropic_core = _core_json(anthropic_tool)
        openai_core = _core_json(openai_tool)
        crewai_core = _core_json(crewai_tool)

        assert anthropic_core == openai_core == crewai_core

        # Sanity: the core actually carries the descriptor's real content,
        # not empty/placeholder values.
        decoded = json.loads(anthropic_core)
        assert decoded["name"] == descriptor.name
        assert decoded["description"] == descriptor.description
        assert decoded["input_schema"]["properties"]["category"]["type"] == "string"

    def test_langchain_dependency_light_helper_matches_the_same_canonical_core(self):
        """langchain_tools.from_capabilities() is a dependency-light module
        function (no langchain-core import required) that delegates straight
        to BaseAdapter.capabilities_to_tool_descriptors -- confirm it lands
        on the exact same canonical core as the class-based adapters."""
        descriptor = _canonical_descriptor()
        sdk = _fake_sdk()

        anthropic_core = _core_json(AnthropicAdapter(sdk).from_capabilities([descriptor])[0])
        langchain_tool = langchain_from_capabilities([descriptor])[0]
        langchain_core = _core_json(langchain_tool)

        assert langchain_core == anthropic_core

    def test_all_four_adapters_agree_with_the_base_projection(self):
        """BaseAdapter.capabilities_to_tool_descriptors is the ground-truth
        projection every adapter is a thin translator over
        (hydra_aci/adapters/base.py:127). Every framework adapter's core
        must match it byte-for-byte."""
        descriptor = _canonical_descriptor()
        sdk = _fake_sdk()

        baseline = BaseAdapter.capabilities_to_tool_descriptors([descriptor])[0]
        baseline_core = json.dumps(
            {
                "name": baseline["name"],
                "description": baseline["description"],
                "input_schema": baseline["parameters"],
            },
            sort_keys=True,
        )

        for adapter_cls in (AnthropicAdapter, OpenAIAdapter, CrewAIToolAdapter):
            tool = adapter_cls(sdk).from_capabilities([descriptor])[0]
            assert _core_json(tool) == baseline_core, adapter_cls.__name__

        assert _core_json(langchain_from_capabilities([descriptor])[0]) == baseline_core


# ===========================================================================
# 2. hydra-meta block: byte-identical where the adapter's envelope carries
#    it at all; honestly documented as absent where it legitimately isn't.
# ===========================================================================


class TestHydraMetaBlockParity:
    def test_crewai_and_langchain_carry_byte_identical_hydra_meta(self):
        descriptor = _canonical_descriptor()
        sdk = _fake_sdk()

        canonical_meta = BaseAdapter._capability_hydra_meta(descriptor)
        canonical_meta_json = json.dumps(canonical_meta, sort_keys=True)

        crewai_tool = CrewAIToolAdapter(sdk).from_capabilities([descriptor])[0]
        langchain_tool = langchain_from_capabilities([descriptor])[0]

        assert json.dumps(crewai_tool["meta"]["hydra"], sort_keys=True) == canonical_meta_json
        assert json.dumps(langchain_tool["meta"]["hydra"], sort_keys=True) == canonical_meta_json

        # And the two adapters' meta blocks are byte-identical to each other.
        assert json.dumps(crewai_tool["meta"], sort_keys=True) == json.dumps(
            langchain_tool["meta"], sort_keys=True
        )

    def test_anthropic_and_openai_envelopes_honestly_omit_hydra_meta(self):
        """Anthropic's tool_use schema ({"name","description","input_schema"})
        and OpenAI's function-calling schema have no slot for Hydra's
        redaction-safe metadata block -- this is a legitimate, native
        framework-envelope limitation. We assert it explicitly rather than
        silently dropping the comparison, so the difference is documented
        instead of hidden."""
        descriptor = _canonical_descriptor()
        sdk = _fake_sdk()

        anthropic_tool = AnthropicAdapter(sdk).from_capabilities([descriptor])[0]
        openai_tool = OpenAIAdapter(sdk).from_capabilities([descriptor])[0]

        assert "meta" not in anthropic_tool
        assert "meta" not in openai_tool["function"]
        assert "meta" not in openai_tool

        # But their canonical core is still identical to the adapters that
        # DO carry the meta block.
        crewai_core = _core_json(CrewAIToolAdapter(sdk).from_capabilities([descriptor])[0])
        assert _core_json(anthropic_tool) == crewai_core
        assert _core_json(openai_tool) == crewai_core


# ===========================================================================
# 3. Honest envelope differences: documented, not asserted away.
# ===========================================================================


class TestFrameworkEnvelopeDifferencesAreHonestlyDocumented:
    def test_openai_wraps_type_function_anthropic_and_crewai_are_flat(self):
        descriptor = _canonical_descriptor()
        sdk = _fake_sdk()

        openai_tool = OpenAIAdapter(sdk).from_capabilities([descriptor])[0]
        anthropic_tool = AnthropicAdapter(sdk).from_capabilities([descriptor])[0]
        crewai_tool = CrewAIToolAdapter(sdk).from_capabilities([descriptor])[0]

        assert openai_tool["type"] == "function"
        assert set(openai_tool.keys()) == {"type", "function"}
        assert "type" not in anthropic_tool
        assert "type" not in crewai_tool

        # The raw top-level dicts are NOT equal (different envelopes) --
        # only the canonical core is.
        assert openai_tool != anthropic_tool
        assert _core_json(openai_tool) == _core_json(anthropic_tool)


# ===========================================================================
# 4. T10 harness: real compiled-capability fan-out, not just SDK execute+scrape
# ===========================================================================


def _compiled_products_tool() -> Dict[str, Any]:
    """A realistic legacy jit_tool, shaped exactly like the ones
    HydraSDK._try_api_first compiles: has a real action/method/url in
    ``meta`` and a real JSON-Schema ``parameters`` block, so
    executable_from_legacy_tool() compiles it into a genuine
    CapabilityDescriptor (not a degenerate/empty one)."""
    return {
        "name": "shop_example__list_products",
        "description": "List all products in the catalog",
        "parameters": {
            "type": "object",
            "properties": {"category": {"type": "string", "description": "Category filter"}},
            "required": [],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "http://127.0.0.1:9999/api/products",
            "source_type": "openapi",
            "confidence": 0.9,
        },
    }


class _FakeSDKWithCompiledTool:
    """Mocks only the HydraSDK network boundary (execute/scrape/stop) --
    exactly the convention already used by
    test_hydra_adapter_parity_task_backfills_cached_api_tool_payload in
    tests/test_benchmark_runner_truthfulness.py. Everything downstream
    (executable_from_legacy_tool, CapabilityRegistry.build,
    capabilities_to_tool_descriptors, and each real framework adapter's
    from_capabilities()) is genuine production code -- nothing about the
    parity proof itself is mocked."""

    async def execute(self, target, goal):
        return {
            "status": "completed (api-first)",
            "browser_launched": False,
            "trace": [{"action": "api_call"}],
            "tools": [_compiled_products_tool()],
            "products": "Widget A Gadget B Doohickey C Thingamajig D Whatchamacallit E",
        }

    async def scrape(self, target, formats):
        return {
            "markdown": (
                "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                "Thingamajig D $49.95 Whatchamacallit E $14.00"
            ),
        }

    async def stop(self):
        return None


class TestT10AdapterParityHarness:
    @pytest.mark.asyncio
    async def test_t10_fans_real_compiled_capability_across_three_adapters_and_matches(
        self, monkeypatch
    ):
        from benchmarks.harness.adapters import HydraAdapter
        from benchmarks.harness.tasks import T10

        adapter = HydraAdapter()

        async def fake_get_no_replay_sdk():
            return _FakeSDKWithCompiledTool()

        monkeypatch.setattr(adapter, "_get_no_replay_sdk", fake_get_no_replay_sdk)

        metrics = await adapter.run_task(T10, "http://127.0.0.1:9999")

        assert metrics.success is True
        assert "byte-identical canonical cores" in metrics.notes

        cores = metrics._raw["adapter_parity_cores"]
        assert set(cores.keys()) == {"anthropic", "openai", "crewai"}
        assert len(set(cores.values())) == 1
        assert all(cores.values())

        decoded = json.loads(cores["anthropic"])
        assert decoded["name"] == "shop_example__list_products"
        assert decoded["input_schema"]["properties"]["category"]["type"] == "string"

    @pytest.mark.asyncio
    async def test_t10_degrades_honestly_when_no_compiled_tool_is_available(self, monkeypatch):
        """When execute() legitimately returns no jit_tools (e.g. a bare
        cache-hit fixture), T10 must not fabricate a parity pass -- it
        should say plainly that parity was not checked, while still scoring
        the execute+scrape payload correctness it CAN verify."""
        from benchmarks.harness.adapters import HydraAdapter
        from benchmarks.harness.tasks import T10

        class FakeSDKNoTools:
            async def execute(self, target, goal):
                return {
                    "status": "completed (api-first)",
                    "browser_launched": False,
                    "trace": [{"action": "api_call"}],
                    "products": "Widget A Gadget B Doohickey C Thingamajig D Whatchamacallit E",
                }

            async def scrape(self, target, formats):
                return {
                    "markdown": (
                        "Widget A $9.99 Gadget B $24.99 Doohickey C $4.49 "
                        "Thingamajig D $49.95 Whatchamacallit E $14.00"
                    ),
                }

            async def stop(self):
                return None

        adapter = HydraAdapter()

        async def fake_get_no_replay_sdk():
            return FakeSDKNoTools()

        monkeypatch.setattr(adapter, "_get_no_replay_sdk", fake_get_no_replay_sdk)

        metrics = await adapter.run_task(T10, "http://127.0.0.1:9999")

        assert metrics.success is True
        assert "no compiled capability available" in metrics.notes
        assert metrics._raw["adapter_parity_cores"] == {}

    @pytest.mark.asyncio
    async def test_t10_fails_when_a_framework_adapter_genuinely_diverges(self, monkeypatch):
        """Non-gameable check: if one framework adapter's projection of the
        canonical core ever diverges from the others, T10 must fail rather
        than silently pass. Simulates a real regression by monkeypatching
        CrewAIToolAdapter.from_capabilities to mutate the description."""
        import hydra_aci.adapters.crewai as crewai_module
        from benchmarks.harness.adapters import HydraAdapter
        from benchmarks.harness.tasks import T10

        original_from_capabilities = crewai_module.CrewAIToolAdapter.from_capabilities

        def tampered_from_capabilities(self, capabilities):
            tools = original_from_capabilities(self, capabilities)
            for tool in tools:
                tool["description"] = tool["description"] + " (DIVERGED)"
            return tools

        monkeypatch.setattr(
            crewai_module.CrewAIToolAdapter, "from_capabilities", tampered_from_capabilities
        )

        adapter = HydraAdapter()

        async def fake_get_no_replay_sdk():
            return _FakeSDKWithCompiledTool()

        monkeypatch.setattr(adapter, "_get_no_replay_sdk", fake_get_no_replay_sdk)

        metrics = await adapter.run_task(T10, "http://127.0.0.1:9999")

        assert metrics.success is False
        assert "FAILED" in metrics.notes
        cores = metrics._raw["adapter_parity_cores"]
        assert len(set(cores.values())) > 1
