from __future__ import annotations

import json

import pytest
from hypothesis import given, settings, strategies as st

from hydra_aci.capabilities import CapabilitySource, TrustLevel, VerifierDescriptor
from hydra_aci.runtime.bindings import (
    BrowserBinding,
    ExecutableCapability,
    HttpBinding,
    McpBinding,
    StaticBinding,
    WorkflowBinding,
    WorkflowStep,
    binding_execution_metadata,
    binding_semantics,
    descriptor_for_binding,
    executable_from_legacy_tool,
)
from hydra_aci.runtime.registry import (
    CapabilityRegistry,
    RegistryConflict,
    RegistryValidationError,
    to_jit_tools,
)
from hydra_aci.side_effects import SideEffect


def _static_entry(name: str, *, fingerprint: str | None = None) -> ExecutableCapability:
    binding = StaticBinding(
        data={"name": name},
        source_fingerprint=fingerprint or ("sha256:" + name.encode().hex().ljust(64, "0")[:64]),
    )
    descriptor = descriptor_for_binding(
        binding,
        namespace="fixture",
        name=f"fixture__{name}",
        description=f"Read {name}",
        source=CapabilitySource.EMBEDDED_DATA,
        origin="https://example.com",
        side_effect=SideEffect.READ_ONLY,
        trust=TrustLevel.VERIFIED,
        confidence=0.9,
    )
    return ExecutableCapability(descriptor=descriptor, binding=binding)


def test_registry_listing_and_resolution_are_bijective() -> None:
    entries = (_static_entry("alpha"), _static_entry("beta"))
    registry = CapabilityRegistry.build(entries)

    listed = registry.list_descriptors()
    assert len(listed) == len(entries)
    assert {item.capability_id for item in listed} == {
        entry.descriptor.capability_id for entry in entries
    }
    for descriptor in listed:
        by_id = registry.resolve_id(descriptor.capability_id)
        by_name = registry.resolve_name(descriptor.name)
        assert by_id is by_name
        assert by_id.descriptor is descriptor
        assert registry.descriptor_for_binding(by_id.binding) is descriptor

    public = registry.public_payload()
    encoded = json.dumps(public, sort_keys=True)
    assert "binding" not in encoded
    assert "selector" not in encoded
    assert '"data":' not in encoded


def test_registry_distinguishes_nested_browser_binding_values() -> None:
    entries = []
    for name in ("Search", "Buy"):
        binding = BrowserBinding(
            action="click",
            semantic_target={"role": "button", "name": name},
        )
        descriptor = descriptor_for_binding(
            binding,
            namespace="fixture",
            name=f"fixture__{name.lower()}",
            description=f"Click {name}",
            source=CapabilitySource.DOM,
            origin="https://example.com",
            side_effect=SideEffect.MUTATING,
            trust=TrustLevel.OBSERVED,
            confidence=0.8,
            verifier=VerifierDescriptor(type="postcondition", checks=("changed",)),
        )
        entries.append(ExecutableCapability(descriptor=descriptor, binding=binding))

    registry = CapabilityRegistry.build(entries)

    assert len(registry) == 2


@given(st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12), min_size=1, max_size=25, unique=True))
@settings(deadline=None)
def test_registry_property_every_listing_has_exactly_one_binding(names: list[str]) -> None:
    registry = CapabilityRegistry.build(_static_entry(name) for name in names)

    descriptors = registry.list_descriptors()
    resolved = [registry.resolve_id(item.capability_id) for item in descriptors]
    assert len(descriptors) == len(resolved) == len(names)
    assert len({id(entry.binding) for entry in resolved}) == len(names)
    assert all(
        registry.descriptor_for_binding(entry.binding) is entry.descriptor
        for entry in resolved
    )


def test_registry_rejects_duplicate_names_ids_and_bindings_atomically() -> None:
    first = _static_entry("alpha")
    second = _static_entry("beta")
    duplicate_name = ExecutableCapability(
        descriptor=second.descriptor.model_copy(update={"name": first.descriptor.name}),
        binding=second.binding,
    )
    duplicate_id = ExecutableCapability(
        descriptor=second.descriptor.model_copy(
            update={"capability_id": first.descriptor.capability_id}
        ),
        binding=second.binding,
    )
    duplicate_binding = ExecutableCapability(
        descriptor=second.descriptor,
        binding=first.binding,
    )

    with pytest.raises(RegistryConflict, match="name"):
        CapabilityRegistry.build((first, duplicate_name))
    with pytest.raises(RegistryConflict, match="capability_id"):
        CapabilityRegistry.build((first, duplicate_id))
    with pytest.raises(RegistryConflict, match="binding"):
        CapabilityRegistry.build((first, duplicate_binding))


def test_registry_generation_cannot_be_reassigned_after_build() -> None:
    registry = CapabilityRegistry.build((_static_entry("alpha"),))

    with pytest.raises(TypeError, match="immutable"):
        registry._by_id = {}  # type: ignore[attr-defined]


@pytest.mark.parametrize("canonical_attribute", ["capability_id", "name"])
@pytest.mark.parametrize("alias_first", [True, False])
def test_registry_rejects_alias_collisions_with_canonical_identifiers_in_any_order(
    canonical_attribute: str,
    alias_first: bool,
) -> None:
    aliased = _static_entry("alpha")
    canonical = _static_entry("beta")
    collision = str(getattr(canonical.descriptor, canonical_attribute))
    aliased = ExecutableCapability(
        descriptor=aliased.descriptor,
        binding=aliased.binding,
        aliases=(collision,),
    )
    entries = (aliased, canonical) if alias_first else (canonical, aliased)

    with pytest.raises(RegistryConflict, match="alias"):
        CapabilityRegistry.build(entries)


def test_registry_rejects_fingerprint_mismatch_and_unverified_mutation() -> None:
    entry = _static_entry("alpha")
    mismatched = ExecutableCapability(
        descriptor=entry.descriptor.model_copy(
            update={"semantic_fingerprint": "sha256:" + "0" * 64}
        ),
        binding=entry.binding,
    )
    with pytest.raises(RegistryValidationError, match="fingerprint"):
        CapabilityRegistry.build((mismatched,))

    browser = BrowserBinding(
        action="click",
        semantic_target={"role": "button", "name": "Buy"},
        selector="#buy",
    )
    descriptor = descriptor_for_binding(
        browser,
        namespace="shop",
        name="shop__buy",
        description="Buy an item",
        source=CapabilitySource.DOM,
        origin="https://shop.example",
        side_effect=SideEffect.MUTATING,
        trust=TrustLevel.OBSERVED,
        confidence=0.8,
        verifier=None,
    )
    with pytest.raises(RegistryValidationError, match="verifier"):
        CapabilityRegistry.build((ExecutableCapability(descriptor, browser),))


def test_registry_validates_fallbacks_workflow_references_and_cycles() -> None:
    first = _static_entry("alpha")
    missing_fallback = ExecutableCapability(
        descriptor=first.descriptor.model_copy(update={"fallback_ids": ("cap_missing",)}),
        binding=first.binding,
    )
    with pytest.raises(RegistryValidationError, match="fallback"):
        CapabilityRegistry.build((missing_fallback,))

    workflow = WorkflowBinding(
        steps=(WorkflowStep(capability_id=first.descriptor.capability_id),),
        step_fingerprints=(first.descriptor.semantic_fingerprint,),
    )
    workflow_descriptor = descriptor_for_binding(
        workflow,
        namespace="fixture",
        name="fixture__workflow",
        description="Replay a verified workflow",
        source=CapabilitySource.WORKFLOW,
        origin="https://example.com",
        side_effect=SideEffect.READ_ONLY,
        trust=TrustLevel.VERIFIED,
        confidence=1.0,
        verifier=VerifierDescriptor(type="workflow", checks=("steps",)),
    )
    registry = CapabilityRegistry.build(
        (first, ExecutableCapability(workflow_descriptor, workflow))
    )
    assert registry.resolve_name("fixture__workflow").binding == workflow


def test_registry_rejects_workflow_step_fingerprint_disagreement() -> None:
    dependency = _static_entry("alpha")
    workflow = WorkflowBinding(
        steps=(WorkflowStep(capability_id=dependency.descriptor.capability_id),),
        step_fingerprints=("sha256:" + "0" * 64,),
    )
    workflow_descriptor = descriptor_for_binding(
        workflow,
        namespace="fixture",
        name="fixture__stale_workflow",
        description="Replay a stale workflow",
        source=CapabilitySource.WORKFLOW,
        origin="https://example.com",
        side_effect=SideEffect.READ_ONLY,
        trust=TrustLevel.VERIFIED,
        confidence=1.0,
        verifier=VerifierDescriptor(type="workflow", checks=("steps",)),
    )

    with pytest.raises(RegistryValidationError, match="step fingerprint"):
        CapabilityRegistry.build(
            (dependency, ExecutableCapability(workflow_descriptor, workflow))
        )


def test_registry_accepts_workflow_alias_reference_with_exact_fingerprint() -> None:
    dependency = _static_entry("alpha")
    dependency = ExecutableCapability(
        descriptor=dependency.descriptor,
        binding=dependency.binding,
        aliases=("legacy_alpha",),
    )
    workflow = WorkflowBinding(
        steps=(WorkflowStep(capability_id="legacy_alpha"),),
        step_fingerprints=(dependency.descriptor.semantic_fingerprint,),
    )
    workflow_descriptor = descriptor_for_binding(
        workflow,
        namespace="fixture",
        name="fixture__aliased_workflow",
        description="Replay an aliased workflow",
        source=CapabilitySource.WORKFLOW,
        origin="https://example.com",
        side_effect=SideEffect.READ_ONLY,
        trust=TrustLevel.VERIFIED,
        confidence=1.0,
        verifier=VerifierDescriptor(type="workflow", checks=("steps",)),
    )

    registry = CapabilityRegistry.build(
        (dependency, ExecutableCapability(workflow_descriptor, workflow))
    )

    assert registry.resolve("legacy_alpha") is dependency


def test_workflow_execution_metadata_preserves_step_fingerprint_agreement() -> None:
    dependency = _static_entry("alpha")
    workflow = WorkflowBinding(
        steps=(
            WorkflowStep(
                capability_id=dependency.descriptor.capability_id,
                argument_map={"query": "input.query"},
            ),
        ),
        step_fingerprints=(dependency.descriptor.semantic_fingerprint,),
    )

    metadata = binding_execution_metadata(workflow)

    assert metadata["action"] == "verified_workflow"
    assert metadata["steps"] == [
        {
            "capability_id": dependency.descriptor.capability_id,
            "semantic_fingerprint": dependency.descriptor.semantic_fingerprint,
            "argument_map": {"query": "input.query"},
        }
    ]


@pytest.mark.parametrize(
    ("binding", "expected_action"),
    [
        (
            HttpBinding(method="GET", url_template="https://api.example.com/items"),
            "api_call",
        ),
        (
            McpBinding(
                endpoint="https://mcp.example.com/catalog",
                tool_name="search",
                transport="streamable-http",
            ),
            "mcp_call",
        ),
        (
            StaticBinding(data={"items": [1]}, source_fingerprint="sha256:" + "1" * 64),
            "static_data_query",
        ),
        (
            BrowserBinding(
                action="click",
                semantic_target={"role": "button", "name": "Submit"},
            ),
            "click",
        ),
        (
            WorkflowBinding(
                steps=(WorkflowStep(capability_id="cap_dependency"),),
                step_fingerprints=("sha256:" + "2" * 64,),
            ),
            "verified_workflow",
        ),
    ],
)
def test_every_binding_variant_materializes_driver_metadata(
    binding: object,
    expected_action: str,
) -> None:
    metadata = binding_execution_metadata(binding)  # type: ignore[arg-type]

    assert metadata["action"] == expected_action
    assert "SUPER_SECRET" not in repr(binding)
    assert "SUPER_SECRET" not in json.dumps(metadata, sort_keys=True)


def test_registry_enforces_catalog_limits_without_partial_publication() -> None:
    with pytest.raises(RegistryValidationError, match="entry limit"):
        CapabilityRegistry.build((_static_entry("alpha"),), max_entries=0)
    with pytest.raises(RegistryValidationError, match="size limit"):
        CapabilityRegistry.build((_static_entry("alpha"),), max_public_bytes=32)


@pytest.mark.parametrize(
    ("tool", "binding_type", "expected_action"),
    [
        (
            {
                "name": "list_items",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://api.example.com/items",
                },
            },
            HttpBinding,
            "api_call",
        ),
        (
            {
                "name": "upstream_search",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "mcp_call",
                    "url": "https://mcp.example.com/mcp",
                    "mcp_tool": "search",
                    "mcp_transport": "streamable-http",
                },
            },
            McpBinding,
            "mcp_call",
        ),
        (
            {
                "name": "embedded_state",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "static_data_query",
                    "data": {"items": [1, 2]},
                },
            },
            StaticBinding,
            "static_data_query",
        ),
        (
            {
                "name": "submit",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "click",
                    "role": "button",
                    "target_name": "Submit",
                    "selector": "#volatile-id",
                    "postcondition": {"type": "url_changed"},
                },
            },
            BrowserBinding,
            "click",
        ),
    ],
)
def test_legacy_tools_compile_to_one_private_binding(
    tool: dict[str, object],
    binding_type: type,
    expected_action: str,
) -> None:
    entry = executable_from_legacy_tool(
        tool,
        namespace="fixture",
        origin="https://example.com",
    )

    assert isinstance(entry.binding, binding_type)
    assert entry.descriptor.name == tool["name"]
    assert binding_execution_metadata(entry.binding)["action"] == expected_action
    registry = CapabilityRegistry.build((entry,))
    assert registry.resolve_name(str(tool["name"])) is entry


def test_legacy_tool_conversion_rejects_unknown_or_incomplete_actions() -> None:
    with pytest.raises(ValueError, match="unsupported legacy action"):
        executable_from_legacy_tool(
            {"name": "mystery", "meta": {"action": "teleport"}},
            namespace="fixture",
            origin="https://example.com",
        )
    with pytest.raises(ValueError, match="absolute URL"):
        executable_from_legacy_tool(
            {"name": "broken", "meta": {"action": "api_call"}},
            namespace="fixture",
            origin="https://example.com",
        )


def test_legacy_http_binding_preserves_explicit_non_graphql_method() -> None:
    entry = executable_from_legacy_tool(
        {
            "name": "replace_item",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "api_call",
                "method": "PUT",
                "url": "https://api.example.com/items/42",
            },
        },
        namespace="fixture",
        origin="https://example.com",
    )

    assert isinstance(entry.binding, HttpBinding)
    assert entry.binding.method == "PUT"
    assert binding_execution_metadata(entry.binding)["method"] == "PUT"


@pytest.mark.parametrize(
    "secret_metadata",
    [
        {"headers": {"Authorization": "Bearer SUPER_SECRET"}},
        {"cookies": {"session": "SHOULD_NOT_LEAK"}},
        {"token": "SUPER_SECRET"},
        {"password": "SHOULD_NOT_LEAK"},
        {"query_defaults": {"api_key": "HYDRA_CONTRACT_CANARY_SECRET"}},
        {"post_data": {"username": "alice", "password": "SUPER_SECRET"}},
    ],
)
def test_legacy_tool_conversion_fails_closed_on_literal_credentials(
    secret_metadata: dict[str, object],
) -> None:
    meta: dict[str, object] = {
        "action": "api_call",
        "method": "POST",
        "url": "https://api.example.com/items",
    }
    meta.update(secret_metadata)

    with pytest.raises(ValueError, match="secret"):
        executable_from_legacy_tool(
            {
                "name": "create_item",
                "parameters": {"type": "object", "properties": {}},
                "meta": meta,
            },
            namespace="fixture",
            origin="https://example.com",
        )


def test_legacy_tool_extracts_only_opaque_auth_handles() -> None:
    entry = executable_from_legacy_tool(
        {
            "name": "create_item",
            "parameters": {
                "type": "object",
                "properties": {
                    "password": {"type": "string"},
                },
            },
            "meta": {
                "action": "api_call",
                "method": "POST",
                "url": "https://api.example.com/items",
                "header_params": ["authorization"],
                "sensitive_params": ["password"],
                "auth_handles": ["vault:login"],
            },
        },
        namespace="fixture",
        origin="https://example.com",
    )

    metadata = binding_execution_metadata(entry.binding)
    assert entry.auth_handles == ("vault:login",)
    assert "auth_handles" not in metadata

    with pytest.raises(ValueError, match="opaque H6"):
        ExecutableCapability(
            descriptor=entry.descriptor,
            binding=entry.binding,
            auth_handles=("Bearer literal-secret",),
        )
    assert "vault:login" not in repr(entry.binding)
    assert "vault:login" not in json.dumps(metadata, sort_keys=True)


def test_direct_private_bindings_reject_literal_secrets() -> None:
    with pytest.raises(ValueError, match="secret-bearing"):
        HttpBinding(
            method="GET",
            url_template="https://api.example.com/items",
            execution_metadata={
                "headers": {"Authorization": "Bearer literal-secret"}
            },
        )

    with pytest.raises(ValueError, match="secret-bearing"):
        StaticBinding(
            data={"access_token": "literal-secret"},
            source_fingerprint="sha256:" + "1" * 64,
        )


def test_browser_fingerprint_ignores_transient_identity_fields() -> None:
    first = BrowserBinding(
        action="click",
        semantic_target={
            "role": "button",
            "name": "Search",
            "ax_ref": "node-17",
            "selector_hash": "sha256:old",
            "identity": {"ax_ref": "node-17", "selector_hash": "sha256:old"},
        },
        selector="#old-id",
    )
    second = BrowserBinding(
        action="click",
        semantic_target={
            "role": "button",
            "name": "Search",
            "ax_ref": "node-991",
            "selector_hash": "sha256:new",
            "identity": {"ax_ref": "node-991", "selector_hash": "sha256:new"},
        },
        selector="div:nth-child(40)",
    )

    assert binding_semantics(first) == binding_semantics(second)
    assert dict(binding_semantics(first))["semantic_target"] == {
        "role": "button",
        "name": "Search",
    }


def test_mcp_fingerprint_uses_endpoint_path_but_not_query_values() -> None:
    first = McpBinding(
        endpoint="https://mcp.example.com/apps/catalog?cursor=one",
        tool_name="search",
        transport="streamable-http",
    )
    same_server = McpBinding(
        endpoint="https://mcp.example.com/apps/catalog?cursor=two",
        tool_name="search",
        transport="streamable-http",
    )
    different_server = McpBinding(
        endpoint="https://mcp.example.com/apps/orders?cursor=one",
        tool_name="search",
        transport="streamable-http",
    )

    assert binding_semantics(first) == binding_semantics(same_server)
    assert binding_semantics(first) != binding_semantics(different_server)
    encoded = json.dumps(dict(binding_semantics(first)), sort_keys=True)
    assert "cursor" not in encoded
    assert "one" not in encoded


def test_to_jit_tools_reproduces_legacy_shape_and_round_trips() -> None:
    legacy_tools = [
        {
            "name": "list_items",
            "description": "List items from API",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://api.example.com/items",
            },
        },
        {
            "name": "upstream_search",
            "description": "Search via MCP",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "mcp_call",
                "url": "https://mcp.example.com/mcp",
                "mcp_tool": "search",
                "mcp_transport": "streamable-http",
            },
        },
        {
            "name": "submit",
            "description": "Click submit",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "click",
                "role": "button",
                "target_name": "Submit",
                "postcondition": {"type": "url_changed"},
            },
        },
    ]
    entries = [
        executable_from_legacy_tool(tool, namespace="fixture", origin="https://example.com")
        for tool in legacy_tools
    ]
    registry = CapabilityRegistry.build(entries)

    projected = to_jit_tools(registry)
    assert len(projected) == len(entries)

    projected_by_name = {tool["name"]: tool for tool in projected}
    for original, entry in zip(legacy_tools, entries):
        # 1. Reproduces the exact legacy tool-dict shape asserted elsewhere
        #    (tests/test_heads.py: profile["jit_tools"][0]["name"], etc.).
        tool = projected_by_name[original["name"]]
        assert set(tool) == {
            "name",
            "description",
            "parameters",
            "output_schema",
            "confidence",
            "meta",
        }
        assert tool["name"] == entry.descriptor.name
        assert tool["description"] == entry.descriptor.description
        assert tool["parameters"] == dict(entry.descriptor.input_schema)
        assert tool["output_schema"] == entry.descriptor.output_schema
        assert tool["confidence"] == entry.descriptor.confidence
        assert tool["meta"]["action"] == original["meta"]["action"]

        # 2. Round trip: feeding the projected dict back through the legacy
        #    compiler resolves to the same canonical registry entry.
        round_tripped = executable_from_legacy_tool(
            tool, namespace="fixture", origin="https://example.com"
        )
        assert round_tripped.descriptor.capability_id == entry.descriptor.capability_id
        assert (
            round_tripped.descriptor.semantic_fingerprint
            == entry.descriptor.semantic_fingerprint
        )
        assert round_tripped.descriptor.side_effect == entry.descriptor.side_effect
        assert round_tripped.descriptor.verifier == entry.descriptor.verifier

        rebuilt_registry = CapabilityRegistry.build((round_tripped,))
        assert rebuilt_registry.resolve_name(original["name"]) is round_tripped
        assert rebuilt_registry.resolve_id(entry.descriptor.capability_id) is round_tripped


def test_sdk_sync_atomically_replaces_the_executable_registry(monkeypatch) -> None:
    from unittest.mock import MagicMock

    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    session_id = "registry-sync"
    runtime = MagicMock()
    session = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "list products",
        "runtime": runtime,
        "head_capabilities": [],
        # The registry is seeded from this private staging field (the raw
        # candidates H1-H4 most recently compiled) -- never from
        # session["jit_tools"], which sync only ever WRITES as a projection.
        "_registry_seed_tools": [
            {
                "name": "list_products",
                "description": "List products",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://shop.example/api/products",
                },
            }
        ],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)

    sdk._sync_session_capabilities(session_id)
    first = session["capability_registry"]
    assert first.resolve_name("list_products")
    runtime.replace_registry.assert_called_once_with(first.public_payload())

    # jit_tools is a regenerated mirror of the registry -- it was never set
    # directly, yet it reflects exactly what the registry installed.
    assert session["jit_tools"] == to_jit_tools(first)
    assert [tool["name"] for tool in session["jit_tools"]] == ["list_products"]

    # Mutating session["jit_tools"] directly must have NO effect on the next
    # sync: it is not read as a seed, only overwritten as a projection.
    session["jit_tools"] = [{"name": "injected_via_jit_tools_should_be_ignored"}]

    session["_registry_seed_tools"] = [
        {
            "name": "search_products",
            "description": "Search products",
            "parameters": {"type": "object", "properties": {}},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://shop.example/api/search",
            },
        }
    ]
    sdk._sync_session_capabilities(session_id)
    second = session["capability_registry"]

    assert second is not first
    assert second.resolve_name("search_products")
    with pytest.raises(KeyError):
        second.resolve_name("list_products")
    with pytest.raises(KeyError):
        second.resolve_name("injected_via_jit_tools_should_be_ignored")
    assert runtime.replace_registry.call_count == 2

    # jit_tools was regenerated from the new registry generation, wholesale.
    assert session["jit_tools"] == to_jit_tools(second)
    assert [tool["name"] for tool in session["jit_tools"]] == ["search_products"]


def test_sdk_sync_collapses_duplicate_capability_names_instead_of_aborting(monkeypatch) -> None:
    """GL-2 (live RegistryConflict on the Wikipedia mount): two seed tools with
    the SAME name but different endpoints (hence different fingerprint/binding)
    must NOT abort the whole registry build with 'duplicate capability name'.
    _dedupe_registry_entries collapses the same-name collision to the first
    occurrence -- exactly as it already does for a duplicate capability_id /
    binding -- so the mount registers instead of erroring out. This also makes
    recompile_page (which rebuilds the registry) safe on such a page."""
    from unittest.mock import MagicMock

    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    session_id = "dup-name"
    runtime = MagicMock()
    session = {
        "session_id": session_id,
        "target": "https://en.wikipedia.org/wiki/Python_(programming_language)",
        "goal": "what year did python first appear",
        "runtime": runtime,
        "head_capabilities": [],
        "_registry_seed_tools": [
            {
                "name": "direct_fetch_data",
                "description": "read surface A",
                "parameters": {"type": "object", "properties": {}},
                "meta": {"action": "api_call", "method": "GET",
                         "url": "https://en.wikipedia.org/api/rest_v1/page/a"},
            },
            {
                "name": "direct_fetch_data",
                "description": "read surface B",
                "parameters": {"type": "object", "properties": {}},
                "meta": {"action": "api_call", "method": "GET",
                         "url": "https://en.wikipedia.org/api/rest_v1/page/b"},
            },
        ],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)

    # Must NOT raise RegistryConflict("duplicate capability name: direct_fetch_data").
    sdk._sync_session_capabilities(session_id)
    registry = session["capability_registry"]
    assert registry.resolve_name("direct_fetch_data")
    # Registered exactly once -- the duplicate name was collapsed, not doubled.
    assert [t["name"] for t in session["jit_tools"]].count("direct_fetch_data") == 1


@pytest.mark.asyncio
async def test_sdk_call_tool_resolves_only_the_installed_registry(monkeypatch) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()
    session_id = "registry-call"
    registered_tool = {
        "name": "registered",
        "description": "Read registered data",
        "parameters": {"type": "object", "properties": {}},
        "meta": {"action": "extract_content"},
    }
    entry = executable_from_legacy_tool(
        registered_tool,
        namespace="fixture",
        origin="https://example.com",
    )
    page = MagicMock()
    session = {
        "session_id": session_id,
        "target": "https://example.com",
        "goal": "read",
        "enclave": MagicMock(page=page),
        "jit_tools": [
            {
                "name": "jit_only",
                "meta": {"action": "evaluate_js"},
            }
        ],
        "capability_registry": CapabilityRegistry.build((entry,)),
        "capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_sync_session_capabilities", lambda *_: [])
    sdk.executor.execute = AsyncMock(
        return_value={"success": True, "details": "registry executed"}
    )

    result = await sdk.call_tool(
        session_id,
        entry.descriptor.capability_id,
        {},
    )

    assert result["tool_name"] == "registered"
    sdk.executor.execute.assert_awaited_once()
    called_page, called_meta, _, called_session = sdk.executor.execute.await_args.args
    assert called_page is page
    assert called_meta["capability_id"] == entry.descriptor.capability_id
    assert called_session == session_id
    with pytest.raises(KeyError, match="jit_only"):
        await sdk.call_tool(session_id, "jit_only", {})
