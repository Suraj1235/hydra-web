"""Task 7 Wave 0: ``normalize_output_schema`` converts H3's private response
type-sketches (``head3_sniffer._infer_schema_single``/``_wrap_optional``)
into valid JSON Schema (Draft 2020-12) usable as
``CapabilityDescriptor.output_schema``.
"""

from __future__ import annotations

from jsonschema import Draft202012Validator

from hydra_aci.capabilities import (
    CapabilityDescriptor,
    normalize_output_schema,
    thaw_json,
)
from hydra_aci.runtime.bindings import descriptor_for_binding, StaticBinding
from hydra_aci.capabilities import CapabilitySource, TrustLevel
from hydra_aci.side_effects import SideEffect


def test_none_and_empty_sketches_normalize_to_none() -> None:
    assert normalize_output_schema(None) is None
    assert normalize_output_schema({}) is None
    assert normalize_output_schema([]) is None


def test_scalar_type_tokens_map_to_json_schema_types() -> None:
    assert normalize_output_schema("str") == {"type": "string"}
    assert normalize_output_schema("int") == {"type": "integer"}
    assert normalize_output_schema("float") == {"type": "number"}
    assert normalize_output_schema("bool") == {"type": "boolean"}
    assert normalize_output_schema("NoneType") == {"type": "null"}


def test_optional_suffix_and_wrapper_are_both_recognized() -> None:
    sketch = {
        "id": "int",
        "name": "str?",
        "address": {"__optional": True, "__schema": {"city": "str", "zip": "str"}},
    }

    schema = normalize_output_schema(sketch)

    assert schema == {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "name": {"type": "string"},
            "address": {
                "type": "object",
                "properties": {"city": {"type": "string"}, "zip": {"type": "string"}},
                "required": ["city", "zip"],
            },
        },
        "required": ["id"],
    }


def test_nested_arrays_and_objects_round_trip() -> None:
    sketch = {
        "items": [{"sku": "str", "qty": "int?"}],
        "empty_list": [],
    }

    schema = normalize_output_schema(sketch)

    assert schema == {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"sku": {"type": "string"}, "qty": {"type": "integer"}},
                    "required": ["sku"],
                },
            },
            "empty_list": {"type": "array"},
        },
        "required": ["empty_list", "items"],
    }


def test_unrecognized_scalar_tokens_fall_back_to_unconstrained_schema() -> None:
    assert normalize_output_schema("any") == {}
    assert normalize_output_schema({"weird": "complex128"}) == {
        "type": "object",
        "properties": {"weird": {}},
        "required": ["weird"],
    }


def test_normalized_schema_is_valid_draft_2020_12() -> None:
    sketch = {
        "id": "int",
        "tags": [{"__optional": True, "__schema": "str"}],
        "meta": {"__optional": True, "__schema": {"created": "str", "count": "int?"}},
    }

    schema = normalize_output_schema(sketch)

    Draft202012Validator.check_schema(schema)


def test_normalized_schema_is_accepted_by_capability_descriptor_output_schema() -> None:
    sketch = {"total": "int", "label": "str?"}
    output_schema = normalize_output_schema(sketch)
    binding = StaticBinding(data={"total": 3}, source_fingerprint="sha256:" + "7" * 64)

    descriptor = descriptor_for_binding(
        binding,
        namespace="fixture",
        name="fixture__totals",
        description="Static totals",
        source=CapabilitySource.EMBEDDED_DATA,
        origin="https://example.com",
        side_effect=SideEffect.READ_ONLY,
        trust=TrustLevel.VERIFIED,
        confidence=0.9,
        output_schema=output_schema,
    )

    assert isinstance(descriptor, CapabilityDescriptor)
    # descriptor.output_schema round-trips through FrozenDict/tuple; thaw
    # before comparing against the plain dict/list shape normalize_output_schema
    # produced (nested tuples vs. lists otherwise compare unequal).
    assert thaw_json(descriptor.output_schema) == output_schema
