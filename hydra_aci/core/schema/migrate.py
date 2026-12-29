"""Migration from the first Hydra's ``CapabilityDescriptor`` (schema "1") to 3.0.0.

Why (§11.9): a migration is a pure function, nothing it produces is more
trusted than what it started from, and a record missing information the new
version needs is kept but marked Learned with its validation cleared. The old
descriptor never held its binding, so a caller that has one may pass it in.
Old verifiers are not carried: they certified wrong results.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .base import SCHEMA_VERSION, jsonable, thaw_json
from .bindings import Binding, ComponentBinding, PageBinding
from .capability import (Capability, ChangeEntry, CostEstimate, OutputSchema, Param, PausePoint, Provenance,
                         RedactionRules)
from .enums import (AuthRequirement, Availability, IdentityMode, Kind, OperationVerb, PauseKind, Rung, SideEffect,
                    Source, SourcePolicy, Trust)
from .identity import site_key
from .json_schema import UnsafeSchema, check_json_schema
from .keys import OperationKey, command_name
from .lifecycle import DescriptorState, ValidationRecord
from .secrets import find_secrets, is_credential_name, redact
from .vocabulary import canonical_name, entity_name, normalize_label

LEGACY_SCHEMA_VERSION = "1"

# Old seven classes -> new. A write of unknown reversibility is SEND (pauses);
# unknown is never a read and gets the strictest class.
_EFFECTS = {
    "read_only": SideEffect.READ,
    "idempotent_write": SideEffect.SEND,
    "mutating": SideEffect.SEND,
    "destructive": SideEffect.DESTRUCTIVE,
    "financial": SideEffect.FINANCIAL,
    "authentication": SideEffect.IDENTITY,
    "unknown": SideEffect.DESTRUCTIVE,
}
_SOURCES = {
    "openapi": Source.OPENAPI, "graphql": Source.GRAPHQL, "mcp": Source.MCP,
    "embedded_data": Source.EMBEDDED_DATA, "static": Source.EMBEDDED_DATA,
    "api": Source.OBSERVED_REQUEST, "observed_xhr": Source.OBSERVED_REQUEST,
    "sitemap": Source.SITEMAP, "dom": Source.DOM, "form": Source.FORM, "file": Source.FILE,
    "workflow": Source.WORKFLOW, "replay": Source.REPLAY,
}
_VERBS = {
    "get": OperationVerb.GET, "fetch": OperationVerb.GET, "read": OperationVerb.GET, "show": OperationVerb.GET,
    "view": OperationVerb.GET, "list": OperationVerb.LIST, "search": OperationVerb.SEARCH,
    "find": OperationVerb.SEARCH, "query": OperationVerb.SEARCH, "lookup": OperationVerb.SEARCH,
    "create": OperationVerb.CREATE, "add": OperationVerb.CREATE, "new": OperationVerb.CREATE,
    "update": OperationVerb.UPDATE, "edit": OperationVerb.UPDATE, "set": OperationVerb.UPDATE,
    "put": OperationVerb.UPDATE, "patch": OperationVerb.UPDATE, "delete": OperationVerb.DELETE,
    "remove": OperationVerb.DELETE, "destroy": OperationVerb.DELETE, "submit": OperationVerb.SUBMIT,
    "send": OperationVerb.SUBMIT, "post": OperationVerb.SUBMIT, "hold": OperationVerb.HOLD,
    "reserve": OperationVerb.HOLD, "cancel": OperationVerb.CANCEL,
}


class MigrationError(ValueError):
    """A record that cannot become a 3.0.0 capability (corrupt, secret-bearing, newer)."""


@dataclass(frozen=True)
class MigrationResult:
    capability: Capability
    missing: tuple[str, ...]  # information the old record never held


def _when(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    return None


def _derive_operation(name: str, effect: SideEffect) -> tuple[OperationVerb, str, str | None]:
    tokens = [t for t in normalize_label(name).split("_") if t]
    if tokens and tokens[0] in _VERBS:
        verb, rest = _VERBS[tokens[0]], tokens[1:]
    else:
        verb, rest = (OperationVerb.SUBMIT if effect.is_write else OperationVerb.GET), tokens
    by = None
    if "by" in rest[1:]:
        index = rest.index("by", 1)
        tail = "_".join(rest[index + 1:])
        rest, by = rest[:index], (canonical_name(tail) or tail or None)
    label = "_".join(rest) or "item"
    if verb is OperationVerb.GET and rest and rest[-1].endswith("s") and not rest[-1].endswith(("ss", "us")):
        verb = OperationVerb.LIST
    return verb, entity_name(label)[:80], by


def _param_schema(name: str, schema: Any, root: Mapping[str, Any]) -> tuple[Any, bool]:
    prop = dict(schema) if isinstance(schema, Mapping) else {}
    for key in ("$defs", "definitions"):
        if key in root and "$ref" in str(prop):
            prop.setdefault(key, root[key])
    if is_credential_name(name):
        for key in ("default", "examples", "example", "const", "enum"):
            prop.pop(key, None)
    try:
        return check_json_schema(prop), True
    except (UnsafeSchema, ValueError):
        return {}, False


def _auth(requirements: Any) -> AuthRequirement:
    kinds = " ".join(str(r.get("kind", "")) for r in requirements or () if isinstance(r, Mapping)).lower()
    if not requirements:
        return AuthRequirement.NONE
    if "oauth" in kinds:
        return AuthRequirement.OAUTH
    if re.search(r"api[_-]?key", kinds):
        return AuthRequirement.API_KEY
    return AuthRequirement.SESSION


def _trust(old: str, source: Source, has_binding: bool) -> Trust:
    """Never more than before: published sources keep published only with a binding."""

    if old == "untrusted" or old not in ("discovered", "observed", "trusted", "verified"):
        return Trust.UNTRUSTED
    if source.is_published:
        return Trust.PUBLISHED if has_binding else Trust.LEARNED
    return Trust.UNTRUSTED if old == "discovered" else Trust.LEARNED


def migrate_descriptor(record: Mapping[str, Any] | Any, *, binding: Binding | None = None,
                       at: datetime | None = None) -> MigrationResult:
    """Turn one schema-"1" descriptor (dict or object with ``to_public_dict``) into 3.0.0.

    Deterministic: the same record, binding and ``at`` give the same result.
    Records that map to the same operation key must be merged or told apart by
    the store. Raises :class:`MigrationError` for anything that cannot be kept.
    """

    try:
        return _migrate_descriptor(record, binding=binding, at=at)
    except MigrationError:
        raise
    except (ValueError, TypeError, AttributeError) as error:
        raise MigrationError(f"record cannot be migrated: {str(error)[:300]}") from error


def _migrate_descriptor(record: Mapping[str, Any] | Any, *, binding: Binding | None = None,
                       at: datetime | None = None) -> MigrationResult:
    if hasattr(record, "to_public_dict"):
        record = record.to_public_dict()
    if not isinstance(record, Mapping) or str(record.get("schema_version")) != LEGACY_SCHEMA_VERSION:
        raise MigrationError("not a schema-1 capability descriptor")
    record = thaw_json(record)
    findings = find_secrets(record)
    if findings:
        raise MigrationError(f"record holds a secret at {findings[0].path}; it is not kept")

    raw_effect = str(record.get("side_effect", "unknown"))
    effect = _EFFECTS.get(raw_effect, SideEffect.DESTRUCTIVE)
    raw_source = str(record.get("source", ""))
    source = _SOURCES.get(raw_source)
    if source is None:
        raise MigrationError(f"unknown source {raw_source!r}")
    origin = str(record.get("origin", ""))
    name = str(record.get("name", "")).strip()
    if not name or not origin:
        raise MigrationError("record has no name or origin")

    missing: list[str] = []
    notes: list[str] = []
    root = record.get("input_schema") or {}
    required = set(root.get("required") or ())
    sensitive = set((record.get("redaction_policy") or {}).get("sensitive_input_fields") or ())
    params = []
    for prop, schema in sorted((root.get("properties") or {}).items()):
        param_name = re.sub(r"\s+", "_", str(prop))[:64] or "value"
        ty, ok = _param_schema(param_name, schema, root)
        if not ok:
            notes.append(f"unsafe schema for input {param_name}")
        description = str(schema.get("description", ""))[:2000] if isinstance(schema, Mapping) else ""
        policy = SourcePolicy.PERSON_ASK if prop in sensitive or is_credential_name(prop) else SourcePolicy.GOAL
        params.append(Param(name=param_name, ty=ty, description=description, required=prop in required,
                            source_policy=policy))
    if params:
        missing.append("maps_to")
    output_raw = record.get("output_schema") or {}
    try:
        output = OutputSchema(schema_=check_json_schema(output_raw))
    except (UnsafeSchema, ValueError):
        output = OutputSchema()
        notes.append("unsafe output schema")

    if isinstance(binding, (ComponentBinding, PageBinding)):
        raise MigrationError("page and component bindings need a layout the old record never held")
    if binding is None:
        missing.append("binding")
    missing += ["steps", "postcondition"]

    verb, entity, by = _derive_operation(name, effect)
    key = OperationKey(site=site_key(origin), side_effect=effect, verb=verb, entity=entity, distinguishing_input=by)
    requirements = record.get("auth_requirements") or ()
    if source.is_published:
        rung = Rung.L4
    elif source in (Source.DOM, Source.FORM):
        rung = Rung.L1
    else:
        rung = Rung.L3
    kind = Kind.WORKFLOW if source is Source.WORKFLOW else (Kind.ACT if effect.is_write else Kind.READ)
    old_provenance = record.get("provenance") or {}
    detail = {k: record.get(k) for k in (
        "side_effect", "trust", "confidence", "verifier", "preconditions", "postconditions",
        "freshness", "runtime_constraints", "fallback_ids", "semantic_fingerprint", "provenance")}
    detail["notes"] = notes
    history = ChangeEntry(kind="migration", reason="migrated from descriptor schema 1", at=at,
                          detail=redact(jsonable(detail)))
    cost = record.get("cost") or {}
    requests = cost.get("requests")
    pause_kind = PauseKind.for_side_effect(effect)
    old_trust = str(record.get("trust", "untrusted"))
    redaction = record.get("redaction_policy") or {}
    default_keys = RedactionRules().redact_result_keys
    capability = Capability.build(
        op_key=key,
        namespace=str(record.get("namespace", ""))[:256],
        name=name[:128] or command_name(key),
        description=str(record.get("description", ""))[:2000],
        intent_tags=tuple(str(t)[:2000] for t in record.get("intent_tags") or ()),
        kind=kind,
        rung=rung,
        source=source,
        params=tuple(params),
        output=output,
        binding=binding,
        pause=PausePoint(kind=pause_kind) if pause_kind else None,
        auth=_auth(requirements),
        identity=IdentityMode.PERSON_SESSION if requirements else IdentityMode.AGENT,
        trust=_trust(old_trust, source, binding is not None),
        validation=ValidationRecord(state=DescriptorState.CANDIDATE, unvalidated_since=at),
        cost=CostEstimate(latency_ms=int(cost.get("latency_ms") or 0), bytes=int(cost.get("bytes") or 0),
                          requests=1 if requests is None else int(requests)),
        provenance=Provenance(discovered_by=source, discovered_at=_when(old_provenance.get("timestamp")),
                              interface=str(old_provenance.get("discovered_via") or "")[:2000] or None,
                              migrated_from=str(record.get("capability_id") or "") or None, history=(history,)),
        redaction=RedactionRules(
            sensitive_params=tuple(sorted(sensitive)),
            redact_result_keys=tuple(dict.fromkeys((*default_keys, *(redaction.get("redact_result_keys") or ()))))),
        availability=Availability(str(record.get("availability") or "available")),
    )
    return MigrationResult(capability=capability, missing=tuple(missing))


def migrate(record: Mapping[str, Any], *, at: datetime | None = None) -> Capability:
    """Read any stored record version: 3.0.0 as is, "1" migrated, newer majors refused."""

    version = str(record.get("schema_version", ""))
    if version == SCHEMA_VERSION:
        return Capability.model_validate(thaw_json(record))
    if version == LEGACY_SCHEMA_VERSION:
        return migrate_descriptor(record, at=at).capability
    major = version.split(".")[0]
    if major.isdigit() and int(major) > int(SCHEMA_VERSION.split(".")[0]):
        raise MigrationError(f"schema {version} is newer than {SCHEMA_VERSION}; refusing to guess")
    raise MigrationError(f"no migration from schema version {version!r}")
