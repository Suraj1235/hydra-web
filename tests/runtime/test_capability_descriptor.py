from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from hydra_aci.capabilities import (
    AuthRequirement,
    AvailabilityState,
    CapabilitySource,
    Condition,
    CostEstimate,
    FreshnessPolicy,
    ProvenanceDescriptor,
    RedactionPolicy,
    TrustLevel,
    VerifierDescriptor,
    capability_id_for,
    normalize_origin,
    semantic_fingerprint,
)
from hydra_aci.runtime.bindings import BrowserBinding, binding_semantics
from hydra_aci.side_effects import SideEffect


def _descriptor_payload() -> dict[str, object]:
    operation = {
        "kind": "http",
        "method": "GET",
        "path": "/search",
        "parameter_locations": {"q": "query"},
    }
    input_schema = {
        "type": "object",
        "properties": {"q": {"type": "string"}},
        "required": ["q"],
    }
    verifier = VerifierDescriptor(type="json_schema", checks=("output",))
    fingerprint = semantic_fingerprint(
        origin="https://example.com",
        operation=operation,
        input_schema=input_schema,
        output_schema={"type": "object"},
        side_effect=SideEffect.READ_ONLY,
        verifier=verifier,
    )
    return {
        "schema_version": "1",
        "capability_id": capability_id_for(fingerprint),
        "semantic_fingerprint": fingerprint,
        "namespace": "example_com",
        "name": "example_com__search",
        "description": "Search the public catalog",
        "intent_tags": ("search", "catalog"),
        "input_schema": input_schema,
        "output_schema": {"type": "object"},
        "source": CapabilitySource.OPENAPI,
        "origin": "https://example.com",
        "auth_requirements": (AuthRequirement(kind="none"),),
        "side_effect": SideEffect.READ_ONLY,
        "trust": TrustLevel.VERIFIED,
        "confidence": 0.95,
        "freshness": FreshnessPolicy(max_age_seconds=300),
        "cost": CostEstimate(requests=1, bytes=4096, latency_ms=200),
        "runtime_constraints": (),
        "preconditions": (),
        "postconditions": (Condition(kind="output_schema"),),
        "verifier": verifier,
        "fallback_ids": (),
        "provenance": ProvenanceDescriptor(
            source_head="H1",
            discovered_via="openapi",
            artifact_fingerprint="sha256:" + "a" * 64,
        ),
        "redaction_policy": RedactionPolicy(),
        "availability": AvailabilityState.AVAILABLE,
    }


def test_descriptor_is_deeply_immutable_and_has_stable_json_round_trip() -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    descriptor = CapabilityDescriptor.model_validate(_descriptor_payload())

    with pytest.raises(TypeError):
        descriptor.input_schema["properties"]["q"]["type"] = "integer"
    with pytest.raises(TypeError):
        descriptor.input_schema._data["properties"] = {}
    with pytest.raises(TypeError):
        descriptor.input_schema._data = {}

    payload = descriptor.to_public_dict()
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    restored = CapabilityDescriptor.model_validate_json(encoded)
    assert restored == descriptor
    assert restored.to_public_dict() == payload


def test_descriptor_rejects_unknown_fields_invalid_schema_and_unbounded_payload() -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    unknown = _descriptor_payload()
    unknown["binding"] = {"url": "https://secret.example/path"}
    with pytest.raises(ValidationError):
        CapabilityDescriptor.model_validate(unknown)

    invalid_schema = _descriptor_payload()
    invalid_schema["input_schema"] = {"type": "not-a-json-schema-type"}
    with pytest.raises(ValidationError, match="JSON Schema"):
        CapabilityDescriptor.model_validate(invalid_schema)

    descriptor = CapabilityDescriptor.model_validate(_descriptor_payload())
    with pytest.raises(ValueError, match="size limit"):
        descriptor.to_public_dict(max_bytes=32)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda payload: payload.update(origin="https://example.com/path?token=short"),
        lambda payload: payload.update(description="HYDRA_CONTRACT_CANARY_SECRET"),
        lambda payload: payload["input_schema"]["properties"].update(
            password={"type": "string", "default": "short-secret"}
        ),
        lambda payload: payload.update(
            preconditions=(
                {"kind": "header", "parameters": {"authorization": "short"}},
            )
        ),
    ],
)
def test_descriptor_rejects_secret_bearing_public_content(mutation) -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    payload = _descriptor_payload()
    replacement = mutation(payload)
    if replacement is not None:
        payload["preconditions"] = replacement
    with pytest.raises(ValidationError):
        CapabilityDescriptor.model_validate(payload)


@pytest.mark.parametrize(
    "field_update",
    [
        {"intent_tags": ("search", "HYDRA_CONTRACT_CANARY_SECRET")},
        {"intent_tags": ("search", "HYDRA_CANARY_SECRET")},
        {"runtime_constraints": ("SHOULD_NOT_LEAK",)},
        {
            "provenance": {
                "source_head": "H1",
                "discovered_via": "openapi",
                "artifact_fingerprint": "SUPER_SECRET",
            }
        },
        {
            "input_schema": {
                "type": "object",
                "properties": {
                    "note": {
                        "type": "string",
                        "description": "HYDRA_CONTRACT_CANARY_SECRET",
                    }
                },
            }
        },
    ],
)
def test_descriptor_rejects_secret_canaries_in_every_public_region(
    field_update: dict[str, object],
) -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    payload = _descriptor_payload()
    payload.update(field_update)

    with pytest.raises(ValidationError, match="canary"):
        CapabilityDescriptor.model_validate(payload)


def test_descriptor_allows_structural_secret_schema_names_without_values() -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    payload = _descriptor_payload()
    payload["input_schema"] = {
        "type": "object",
        "properties": {
            "password": {"type": "string"},
            "access_token": {"type": "string", "writeOnly": True},
        },
        "required": ["password", "access_token"],
    }

    descriptor = CapabilityDescriptor.model_validate(payload)

    assert set(descriptor.input_schema["properties"]) == {"password", "access_token"}


def test_public_serialization_rejects_an_unsafely_copied_secret() -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    descriptor = CapabilityDescriptor.model_validate(_descriptor_payload())
    corrupted = descriptor.model_copy(
        update={"description": "HYDRA_CANARY_SECRET"}
    )

    with pytest.raises(ValueError, match="canary"):
        corrupted.to_public_dict()


def test_descriptor_rejects_sensitive_values_hidden_in_schema_defaults() -> None:
    from hydra_aci.capabilities import CapabilityDescriptor

    payload = _descriptor_payload()
    payload["input_schema"] = {
        "type": "object",
        "properties": {
            "credentials": {
                "type": "object",
                "default": {"api_key": "ordinary-looking-literal"},
            }
        },
    }

    with pytest.raises(ValidationError, match="secret-bearing"):
        CapabilityDescriptor.model_validate(payload)


def test_semantic_fingerprint_ignores_selector_names_and_default_ports() -> None:
    binding_a = BrowserBinding(
        action="click",
        semantic_target={"role": "button", "name": "Search"},
        selector="#transient-123",
    )
    binding_b = BrowserBinding(
        action="click",
        semantic_target={"name": "Search", "role": "button"},
        selector="div:nth-child(99)",
    )
    kwargs = {
        "input_schema": {"type": "object", "properties": {}},
        "output_schema": None,
        "side_effect": SideEffect.MUTATING,
        "verifier": VerifierDescriptor(type="dom", checks=("changed",)),
    }

    first = semantic_fingerprint(
        origin="https://EXAMPLE.com:443/",
        operation=binding_semantics(binding_a),
        **kwargs,
    )
    second = semantic_fingerprint(
        origin="https://example.com",
        operation=binding_semantics(binding_b),
        **kwargs,
    )

    assert normalize_origin("https://EXAMPLE.com:443/") == "https://example.com"
    assert first == second


def test_binding_semantics_distinguishes_identically_named_controls_by_context() -> None:
    """Two identically-named controls (a product grid's six 'Add to cart'
    buttons) with DISTINCT nearby-product context must NOT share binding
    semantics -- otherwise the registry dedups five of them away and the agent
    can only ever click one item. The stable ``target_context`` disambiguates
    them WITHOUT reintroducing brittle selector identity."""
    onesie = BrowserBinding(
        action="click",
        semantic_target={
            "role": "button", "target_name": "Add to cart",
            "target_context": "Sauce Labs Onesie",
        },
        selector='[id="add-to-cart-sauce-labs-onesie"]',
    )
    backpack = BrowserBinding(
        action="click",
        semantic_target={
            "role": "button", "target_name": "Add to cart",
            "target_context": "Sauce Labs Backpack",
        },
        selector='[id="add-to-cart-sauce-labs-backpack"]',
    )
    # Different product context -> different operation semantics (not duplicates).
    assert binding_semantics(onesie) != binding_semantics(backpack)
    # Same product context but different (brittle) selector -> still identical
    # semantics: the selector remains excluded.
    onesie_dup = BrowserBinding(
        action="click",
        semantic_target={
            "role": "button", "target_name": "Add to cart",
            "target_context": "Sauce Labs Onesie",
        },
        selector="div:nth-child(42)",
    )
    assert binding_semantics(onesie) == binding_semantics(onesie_dup)


def test_public_contract_validator_returns_only_the_strict_descriptor() -> None:
    from hydra_aci.capabilities import CapabilityDescriptor
    from hydra_aci.contracts import validate_public_capability_descriptor

    descriptor = CapabilityDescriptor.model_validate(_descriptor_payload())
    validated = validate_public_capability_descriptor(descriptor)

    assert validated == descriptor.to_public_dict()
    assert "binding" not in validated
