"""Size limits, secret refusal and safe JSON Schema (SCH-05, SCH-08, LRN-92, SAF-101)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from hydra_aci.core import schema as s
from hydra_aci.core.testing import make_capability, make_evidence, make_param

LIMIT = s.constants


def _deep(levels: int) -> Any:
    value: Any = 1
    for _ in range(levels):
        value = [value]
    return value


def test_json_deeper_than_32_or_over_20000_nodes_is_refused() -> None:
    """SCH-08 limits at the boundary."""

    s.freeze_json(_deep(32))
    with pytest.raises(ValueError, match="deeper"):
        s.freeze_json(_deep(33))
    s.freeze_json([0] * (LIMIT.JSON_MAX_NODES - 1))
    with pytest.raises(ValueError, match="nodes"):
        s.freeze_json([0] * LIMIT.JSON_MAX_NODES)


def test_a_descriptor_over_256_kib_is_refused() -> None:
    """SCH-08: 256 KiB."""

    make_capability(description="d" * 2000)
    steps = tuple(s.GuidedStep(say="x" * 2000, observe=True) for _ in range(140))
    with pytest.raises(ValidationError, match="256 KiB"):
        make_capability(steps=steps)


@pytest.mark.parametrize("fields", [
    {"description": "call with Authorization: Bearer abc123def456ghi789"},
    {"binding": s.HttpBinding(method="GET", url="https://flights.example/a", headers={"x-api-key": "k9"})},
    {"binding": s.HttpBinding(method="GET", url="https://flights.example/a?access_token=abc123")},
    {"binding": s.StaticBinding(value={"private_key": "abc"})},
    {"binding": s.StaticBinding(value={"note": "card 4111 1111 1111 1111"})},
    {"description": "-----BEGIN RSA PRIVATE " + "KEY-----"},  # split: the publish scan reads this file
    {"description": "HYDRA_CANARY_SECRET"},
    {"params": (make_param("password", default="hunter2"),)},
])
def test_descriptors_refuse_secret_looking_values(fields: dict[str, Any]) -> None:
    """SCH-05: nothing in a descriptor is a credential."""

    with pytest.raises(ValidationError, match="secret-looking"):
        make_capability(**fields)


@pytest.mark.parametrize("fields", [
    {"params": (make_param("max_tokens", "integer", default=100), make_param("next_page_token"),
                make_param("password"))},
    {"params": (make_param("page_token", required=False),),
     "binding": s.HttpBinding(method="GET", url="https://flights.example/a?page_token={page_token}",
                              headers={"Authorization": "Bearer {secret:flights_key}", "cookie": "[REDACTED]"})},
    {"description": "Requires Bearer authentication-based access and a basic understanding."},
    {"binding": s.StaticBinding(value={"ean": "4006381333931", "order": "1234567890123456"})},
])
def test_names_and_placeholders_are_not_secrets(fields: dict[str, Any]) -> None:
    """The first IR refused max_tokens and page tokens; declaring a field is fine."""

    make_capability(**fields)


def test_evidence_is_redacted_when_created_not_refused() -> None:
    """SAF-101: a secret-bearing record is redacted at creation."""

    evidence = make_evidence(url="https://user:pw1234@shop.example/x?api_key=abcd",
                             value={"cookie": "sid=1", "note": "Bearer abcdefghijklmnop1234"})
    text = evidence.to_json().decode()
    for leaked in ("pw1234", "abcd\"", "sid=1", "abcdefghijklmnop1234"):
        assert leaked not in text
    assert evidence.redacted and s.find_secrets(evidence.to_dict()) == ()


@pytest.mark.parametrize("schema", [
    {"$ref": "https://evil.example/schema.json"},
    {"$dynamicRef": "https://evil.example/meta#x"},
    {"properties": {"a": {"$ref": "other.json#/x"}}},
    {"$ref": "#"},  # loops without consuming the value
    {"$defs": {"a": {"allOf": [{"$ref": "#/$defs/b"}]}, "b": {"$ref": "#/$defs/a"}}, "$ref": "#/$defs/a"},
    {"$ref": "#/$defs/missing"},
    {"type": "string", "pattern": "^(a+)+$"},
    {"type": "nonsense"},
    "not-an-object",
])
def test_unsafe_or_invalid_schemas_are_refused(schema: Any) -> None:
    """No network $ref, no runaway resolution, no catastrophic regex."""

    with pytest.raises(s.UnsafeSchema):
        s.check_json_schema(schema)


def test_recursive_schemas_that_consume_the_value_are_allowed_and_checked() -> None:
    tree = {"$defs": {"node": {"type": "object", "properties": {"next": {"$ref": "#/$defs/node"}}}},
            "$ref": "#/$defs/node"}
    s.check_json_schema(tree)
    assert s.schema_errors(tree, {"next": {"next": {}}}) == []
    assert s.schema_errors(tree, {"next": 3})
    with pytest.raises(ValueError, match="deeper"):
        s.schema_errors(tree, _deep(40))


def test_int64_bounds_beyond_the_safe_range_are_dropped_not_fatal() -> None:
    """OpenAPI int64 bounds must not make a published command unreadable."""

    checked = s.check_json_schema({"type": "integer", "format": "int64", "maximum": 9223372036854775807})
    assert dict(checked) == {"type": "integer", "format": "int64"}


def test_bundles_refuse_personal_values() -> None:
    """SCH-05: no personal values in shared bundles."""

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    command = make_capability(description="Mail jane.doe@example.org the receipt")
    with pytest.raises(ValidationError, match="e-mail"):
        s.Bundle.sign("flights.example", (command,), Ed25519PrivateKey.generate())


def test_repeated_groups_ending_in_a_separator_are_allowed() -> None:
    """The regex bound must not refuse ordinary domain and phone patterns."""

    for pattern in (r"([a-z]+\.)+[a-z]{2,}", r"^(\d{3}-){2}\d{4}$", r"(\+\d+)?"):
        s.check_json_schema({"type": "string", "pattern": pattern})
    for pattern in (r"(a*)*", r"(\w+\s?)*x", r"(?:\s*\w+)*"):
        with pytest.raises(s.UnsafeSchema):
            s.check_json_schema({"type": "string", "pattern": pattern})


def test_the_in_memory_store_refuses_secrets_like_the_real_one_must() -> None:
    """SAF-31: redaction covers named fields; the store checks the whole record."""

    import asyncio

    from hydra_aci.core.testing import MemoryStore

    leaky = make_evidence(observed=s.Observation(element=s.ElementDescriptor(
        role="textbox", attrs={"name": "session_id", "value": "abc123"})))
    with pytest.raises(s.SecretValueError):
        asyncio.run(MemoryStore().append_evidence("t", leaky))
