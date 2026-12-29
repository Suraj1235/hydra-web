"""The first Hydra's descriptors migrate to 3.0.0 and gain nothing (SCH-31, SCH-32)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from hydra_aci.core import schema as s
from hydra_aci.runtime.bindings import executable_from_legacy_tool

AT = datetime(2027, 1, 1, tzinfo=timezone.utc)


def _legacy(name: str, method: str = "GET", **meta: Any) -> dict[str, Any]:
    """A real record produced by the old code's own compiler."""

    tool = {"name": name, "description": f"{name} on the shop",
            "parameters": {"type": "object", "required": ["q"],
                           "properties": {"q": {"type": "string", "description": "words"}}},
            "meta": {"action": "api_call", "method": method, "url": f"https://api.shop.example/{name}", **meta}}
    return executable_from_legacy_tool(tool, namespace="shop", origin="https://shop.example").descriptor.to_public_dict()


def test_a_read_migrates_learned_unvalidated_and_says_what_is_missing() -> None:
    record = _legacy("list_orders")
    result = s.migrate_descriptor(record, at=AT)
    capability = result.capability
    assert capability.schema_version == "3.0.0" and capability.site == "shop.example"
    assert (capability.op_key.verb, capability.op_key.entity) == (s.OperationVerb.LIST, "Order")
    assert capability.name == "list_orders" and capability.side_effect is s.SideEffect.READ
    assert capability.trust is s.Trust.LEARNED
    assert capability.validation.state is s.DescriptorState.CANDIDATE
    assert not capability.may_use(s.Use.SERVE) and capability.binding is None
    assert {"binding", "steps", "postcondition"} <= set(result.missing)
    assert capability.provenance.migrated_from == record["capability_id"]
    detail = capability.provenance.history[0].detail
    assert detail["side_effect"] == "read_only" and detail["trust"] == record["trust"]  # nothing is lost
    assert s.migrate_descriptor(record, at=AT).capability == capability  # pure
    assert s.migrate(record, at=AT) == capability
    assert s.migrate(capability.to_dict()) == capability


def test_a_supplied_binding_is_kept_but_trust_never_rises() -> None:
    record = _legacy("search_products")
    binding = s.HttpBinding(method="GET", url="https://api.shop.example/search?q={q}")
    capability = s.migrate_descriptor(record, binding=binding).capability
    assert capability.binding == binding and capability.trust is s.Trust.LEARNED
    published = {**record, "source": "openapi", "trust": "discovered"}
    assert s.migrate_descriptor(published, binding=binding).capability.trust is s.Trust.PUBLISHED
    assert s.migrate_descriptor(published).capability.trust is s.Trust.LEARNED
    for old_trust in ("untrusted", "made-up"):
        got = s.migrate_descriptor({**published, "trust": old_trust}, binding=binding).capability
        assert got.trust is s.Trust.UNTRUSTED


@pytest.mark.parametrize("old,new,pause", [
    ("read_only", "read", None),
    ("mutating", "send", "send"),
    ("idempotent_write", "send", "send"),
    ("financial", "financial", "financial"),
    ("authentication", "identity", "identity"),
    ("destructive", "destructive", "destructive"),
    ("unknown", "destructive", "destructive"),
])
def test_side_effects_only_get_stricter(old: str, new: str, pause: str | None) -> None:
    """Unknown is never a read; every write that needs one gets its pause."""

    capability = s.migrate_descriptor({**_legacy("submit_order", "POST"), "side_effect": old}).capability
    assert capability.side_effect.value == new
    assert (capability.pause.kind.value if capability.pause else None) == pause
    assert capability.kind is (s.Kind.READ if new == "read" else s.Kind.ACT)


def test_records_that_hold_secrets_or_come_from_the_future_are_refused() -> None:
    record = _legacy("list_orders")
    leaked = {**record, "description": "use Bearer abcdefgh12345678abcdefgh"}
    with pytest.raises(s.MigrationError, match="secret"):
        s.migrate_descriptor(leaked)
    with pytest.raises(s.MigrationError, match="newer"):
        s.migrate({**record, "schema_version": "4.1.0"})
    with pytest.raises(s.MigrationError, match="no migration"):
        s.migrate({"ir_version": "1.0.0"})
    with pytest.raises(s.MigrationError, match="unknown source"):
        s.migrate_descriptor({**record, "source": "telepathy"})
    with pytest.raises(s.MigrationError, match="layout"):
        s.migrate_descriptor(record, binding=s.PageBinding(steps=(s.HumanStep(verb=s.Verb.READ),)))


def test_external_and_defs_references_in_old_schemas_are_handled() -> None:
    record = _legacy("get_pet")
    record["input_schema"] = {"type": "object", "$defs": {"id": {"type": "integer"}},
                              "properties": {"pet_id": {"$ref": "#/$defs/id"},
                                             "password": {"type": "string", "default": ""}}}
    capability = s.migrate_descriptor(record).capability
    params = {p.name: p for p in capability.params}
    assert dict(params["pet_id"].ty["$defs"]["id"]) == {"type": "integer"}
    assert params["password"].source_policy is s.SourcePolicy.PERSON_ASK
    assert (capability.op_key.verb, capability.op_key.entity) == (s.OperationVerb.GET, "Pet")


def test_a_record_that_cannot_be_built_is_a_migration_error_not_a_crash() -> None:
    record = _legacy("list_orders")
    record["input_schema"] = {"type": "object", "properties": {"a b": {}, "a_b": {}}}
    with pytest.raises(s.MigrationError, match="cannot be migrated"):
        s.migrate_descriptor(record)
