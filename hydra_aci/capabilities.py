"""Canonical web capability IR for Hydra.

This module is intentionally dependency-light.  It provides the stable internal
shape that SDK, MCP, and harness adapters can consume while Heads 1-8 continue
to evolve their native discovery formats.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional
from urllib.parse import urlparse

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .side_effects import SideEffect


IR_VERSION = "1.0.0"

DESCRIPTOR_SCHEMA_VERSION = "1"
DEFAULT_DESCRIPTOR_MAX_BYTES = 256 * 1024
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 20_000


class FrozenDict(Mapping[str, Any]):
    """Small immutable mapping used by public capability contracts."""

    __slots__ = ("_data", "_hash")
    _data: Mapping[str, Any]
    _hash: int

    def __init__(self, values: Mapping[str, Any]):
        data = MappingProxyType(dict(values))
        object.__setattr__(self, "_data", data)
        object.__setattr__(
            self,
            "_hash",
            hash(tuple(sorted((key, _hashable_json(value)) for key, value in data.items()))),
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise TypeError("FrozenDict is immutable")

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __hash__(self) -> int:
        return self._hash


def _hashable_json(value: Any) -> Any:
    if isinstance(value, FrozenDict):
        return tuple(sorted((key, _hashable_json(item)) for key, item in value.items()))
    if isinstance(value, tuple):
        return tuple(_hashable_json(item) for item in value)
    return value


def freeze_json(value: Any, *, max_depth: int = MAX_JSON_DEPTH) -> Any:
    """Validate and recursively freeze one strict JSON value."""

    nodes = 0

    def freeze(item: Any, depth: int) -> Any:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_JSON_NODES:
            raise ValueError("JSON value exceeds node limit")
        if depth > max_depth:
            raise ValueError("JSON value exceeds depth limit")
        if item is None or isinstance(item, (str, bool, int)):
            return item
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("JSON numbers must be finite")
            return item
        if isinstance(item, Mapping):
            frozen: Dict[str, Any] = {}
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError("JSON object keys must be strings")
                frozen[key] = freeze(child, depth + 1)
            return FrozenDict(frozen)
        if isinstance(item, (list, tuple)):
            return tuple(freeze(child, depth + 1) for child in item)
        raise ValueError(f"value of type {type(item).__name__} is not JSON serializable")

    return freeze(value, 0)


def thaw_json(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return {
            name: thaw_json(getattr(value, name))
            for name in value.__class__.model_fields
        }
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(key): thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(item) for item in value]
    return value


def _json_size(value: Any) -> int:
    return len(
        json.dumps(
            thaw_json(value),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    )


class CapabilitySource(str, Enum):
    OPENAPI = "openapi"
    API = "api"
    GRAPHQL = "graphql"
    MCP = "mcp"
    EMBEDDED_DATA = "embedded_data"
    OBSERVED_XHR = "observed_xhr"
    STATIC = "static"
    SITEMAP = "sitemap"
    DOM = "dom"
    FORM = "form"
    FILE = "file"
    WORKFLOW = "workflow"
    REPLAY = "replay"


class TrustLevel(str, Enum):
    UNTRUSTED = "untrusted"
    DISCOVERED = "discovered"
    OBSERVED = "observed"
    TRUSTED = "trusted"
    VERIFIED = "verified"


class AvailabilityState(str, Enum):
    AVAILABLE = "available"
    AUTH_REQUIRED = "auth_required"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class _FrozenContract(BaseModel):
    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_default=True,
        arbitrary_types_allowed=True,
    )


class AuthRequirement(_FrozenContract):
    kind: str
    scopes: tuple[str, ...] = ()
    slot: Optional[str] = None


class FreshnessPolicy(_FrozenContract):
    observed_at: Optional[float] = None
    max_age_seconds: int = Field(default=300, ge=0)
    revalidate: bool = True


class CostEstimate(_FrozenContract):
    requests: int = Field(default=1, ge=0)
    bytes: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)


class Condition(_FrozenContract):
    kind: str
    parameters: FrozenDict = Field(default_factory=lambda: FrozenDict({}))

    @field_validator("parameters", mode="before")
    @classmethod
    def _freeze_parameters(cls, value: Any) -> FrozenDict:
        frozen = freeze_json(value or {})
        if not isinstance(frozen, FrozenDict):
            raise ValueError("condition parameters must be a JSON object")
        _reject_sensitive_values(frozen, path="condition.parameters")
        return frozen


class VerifierDescriptor(_FrozenContract):
    type: str
    checks: tuple[str, ...] = ()


class ProvenanceDescriptor(_FrozenContract):
    source_head: str
    discovered_via: str
    artifact_fingerprint: str
    timestamp: Optional[float] = None


class RedactionPolicy(_FrozenContract):
    sensitive_input_fields: tuple[str, ...] = ()
    redact_result_keys: tuple[str, ...] = (
        "authorization",
        "cookie",
        "token",
        "secret",
        "password",
        "api_key",
        "x-api-key",
    )


def _validate_json_schema(value: Any, *, field_name: str) -> FrozenDict:
    frozen = freeze_json(value)
    if not isinstance(frozen, FrozenDict):
        raise ValueError(f"{field_name} must be a JSON object")
    raw = thaw_json(frozen)
    _reject_external_refs(raw)
    try:
        Draft202012Validator.check_schema(raw)
    except SchemaError as exc:
        raise ValueError(f"{field_name} is not a valid JSON Schema: {exc.message}") from exc
    _reject_schema_secret_defaults(raw)
    return frozen


def _reject_external_refs(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str) and not item.startswith("#"):
                raise ValueError("external JSON Schema references are not allowed")
            _reject_external_refs(item)
    elif isinstance(value, list):
        for item in value:
            _reject_external_refs(item)


_SECRET_NAME_PARTS = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "vault_key",
)
_SECRET_CANARIES = (
    "HYDRA_CONTRACT_CANARY_SECRET",
    "HYDRA_CANARY_SECRET",
    "SHOULD_NOT_LEAK",
    "SUPER_SECRET",
)


def _is_sensitive_name(value: str) -> bool:
    lowered = value.lower()
    return any(part in lowered for part in _SECRET_NAME_PARTS)


def _reject_schema_secret_defaults(schema: Any, *, property_name: str = "") -> None:
    if isinstance(schema, Mapping):
        for key, value in schema.items():
            next_property = property_name
            if key == "properties" and isinstance(value, Mapping):
                for child_name, child_schema in value.items():
                    _reject_schema_secret_defaults(child_schema, property_name=str(child_name))
                continue
            if key in {"default", "const", "examples", "example"}:
                _reject_secret_canaries(value, path=f"schema.{key}")
                if _is_sensitive_name(property_name) and value not in (
                    None,
                    "",
                    "[REDACTED]",
                ):
                    raise ValueError("secret-bearing schema defaults are not allowed")
                _reject_sensitive_values(value, path=f"schema.{key}")
                continue
            _reject_schema_secret_defaults(value, property_name=next_property)
    elif isinstance(schema, list):
        for item in schema:
            _reject_schema_secret_defaults(item, property_name=property_name)


def _reject_sensitive_values(value: Any, *, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            child_path = f"{path}.{key}"
            if _is_sensitive_name(str(key)) and item not in (None, "", "[REDACTED]"):
                raise ValueError(f"secret-bearing value is not allowed at {child_path}")
            _reject_sensitive_values(item, path=child_path)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_sensitive_values(item, path=f"{path}[{index}]")
    elif isinstance(value, str) and any(marker in value for marker in _SECRET_CANARIES):
        raise ValueError(f"secret canary is not allowed at {path}")


def _reject_secret_canaries(value: Any, *, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_secret_canaries(str(key), path=f"{path}.<key>")
            _reject_secret_canaries(item, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_secret_canaries(item, path=f"{path}[{index}]")
    elif isinstance(value, str):
        upper = value.upper()
        if any(marker.upper() in upper for marker in _SECRET_CANARIES):
            raise ValueError(f"secret canary is not allowed at {path}")


def _reject_descriptor_secrets(payload: Mapping[str, Any]) -> None:
    _reject_secret_canaries(payload)
    payload_without_schemas = dict(payload)
    payload_without_schemas.pop("input_schema", None)
    payload_without_schemas.pop("output_schema", None)
    _reject_sensitive_values(payload_without_schemas)


class CapabilityDescriptor(_FrozenContract):
    """Versioned public, redaction-safe description of one web capability."""

    schema_version: str = DESCRIPTOR_SCHEMA_VERSION
    capability_id: str
    semantic_fingerprint: str
    namespace: str
    name: str
    description: str
    intent_tags: tuple[str, ...] = ()
    input_schema: FrozenDict
    output_schema: Optional[FrozenDict] = None
    source: CapabilitySource
    origin: str
    auth_requirements: tuple[AuthRequirement, ...] = ()
    side_effect: SideEffect
    trust: TrustLevel
    confidence: float = Field(ge=0.0, le=1.0)
    freshness: FreshnessPolicy = Field(default_factory=FreshnessPolicy)
    cost: CostEstimate = Field(default_factory=CostEstimate)
    runtime_constraints: tuple[str, ...] = ()
    preconditions: tuple[Condition, ...] = ()
    postconditions: tuple[Condition, ...] = ()
    verifier: Optional[VerifierDescriptor] = None
    fallback_ids: tuple[str, ...] = ()
    provenance: ProvenanceDescriptor
    redaction_policy: RedactionPolicy = Field(default_factory=RedactionPolicy)
    availability: AvailabilityState = AvailabilityState.AVAILABLE

    @field_validator("schema_version")
    @classmethod
    def _schema_version_is_supported(cls, value: str) -> str:
        if value != DESCRIPTOR_SCHEMA_VERSION:
            raise ValueError("unsupported capability schema_version")
        return value

    @field_validator("input_schema", mode="before")
    @classmethod
    def _input_is_schema(cls, value: Any) -> FrozenDict:
        return _validate_json_schema(value, field_name="input_schema")

    @field_validator("output_schema", mode="before")
    @classmethod
    def _output_is_schema(cls, value: Any) -> Optional[FrozenDict]:
        if value is None:
            return None
        return _validate_json_schema(value, field_name="output_schema")

    @field_validator("origin")
    @classmethod
    def _origin_is_normalized(cls, value: str) -> str:
        return normalize_origin(value)

    @model_validator(mode="after")
    def _public_content_is_safe(self) -> "CapabilityDescriptor":
        payload = thaw_json(self)
        _reject_descriptor_secrets(payload)
        if self.capability_id != capability_id_for(self.semantic_fingerprint):
            raise ValueError("capability_id does not match semantic_fingerprint")
        return self

    def to_public_dict(
        self,
        *,
        max_bytes: int = DEFAULT_DESCRIPTOR_MAX_BYTES,
    ) -> Dict[str, Any]:
        payload = thaw_json(self)
        _reject_descriptor_secrets(payload)
        size = _json_size(payload)
        if size > max_bytes:
            raise ValueError(
                f"capability descriptor exceeds size limit ({size} > {max_bytes})"
            )
        return payload


def normalize_origin(origin: str) -> str:
    raw = str(origin or "").strip()
    parsed = urlparse(raw)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError("origin must include a scheme and hostname")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("origin must not contain credentials, query, or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError("origin must not contain a path")
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    port = parsed.port
    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        port = None
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    return f"{scheme}://{authority}"


def semantic_fingerprint(
    *,
    origin: str,
    operation: Mapping[str, Any],
    input_schema: Mapping[str, Any],
    output_schema: Optional[Mapping[str, Any]],
    side_effect: SideEffect,
    verifier: Optional[VerifierDescriptor],
) -> str:
    payload = {
        "origin": normalize_origin(origin),
        "operation": thaw_json(freeze_json(operation)),
        "input_schema": thaw_json(_validate_json_schema(input_schema, field_name="input_schema")),
        "output_schema": (
            thaw_json(_validate_json_schema(output_schema, field_name="output_schema"))
            if output_schema is not None
            else None
        ),
        "side_effect": SideEffect(side_effect).value,
        "verifier": thaw_json(verifier) if verifier is not None else None,
    }
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def capability_id_for(fingerprint: str) -> str:
    value = str(fingerprint or "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise ValueError("semantic fingerprint must be a complete SHA-256 digest")
    return "cap_" + value.removeprefix("sha256:")[:24]


STRUCTURED_ACTIONS = {
    "api_call",
    "mcp_call",
    "graphql_call",
    "static_data_query",
    "extract_content",
    "semantic_extract",
}
MUTATING_ACTIONS = {
    "click",
    "type",
    "id_click",
    "select",
    "select_option",
    "set_input_files",
    "submit_form",
    "press_key",
    "pdf",
    "screenshot",
}
AUTH_META_KEYS = {
    "auth_required",
    "requires_auth",
    "authorization",
    "auth_scheme",
    "security",
    "api_key",
    "cookie_params",
    "header_params",
}


@dataclass
class CapabilityVerifier:
    """Redaction-safe verifier summary attached to a capability."""

    type: str = "none"
    checks: List[str] = field(default_factory=list)

    @classmethod
    def from_meta(cls, meta: Dict[str, Any]) -> "CapabilityVerifier":
        verifier = meta.get("verifier") or meta.get("postcondition")
        if isinstance(verifier, dict):
            checks = verifier.get("checks")
            if not isinstance(checks, list):
                checks = sorted(str(key) for key in verifier.keys())
            return cls(type=str(verifier.get("type") or "postcondition"), checks=[str(c) for c in checks])
        if verifier:
            return cls(type=str(verifier), checks=[])
        return cls()


@dataclass
class WebCapability:
    """Canonical capability descriptor used across SDK/MCP/harness surfaces."""

    id: str
    name: str
    namespace: str
    description: str
    input_schema: Dict[str, Any]
    output_schema: Optional[Dict[str, Any]]
    source_type: str
    auth_required: bool
    side_effect: str
    confidence: float
    verifier: CapabilityVerifier
    fallback_chain: List[str]
    redaction_policy: Dict[str, Any]
    tool_name: str
    meta: Dict[str, Any] = field(default_factory=dict)
    ir_version: str = IR_VERSION

    def to_dict(self) -> Dict[str, Any]:
        payload = asdict(self)
        payload["verifier"] = asdict(self.verifier)
        return payload


@dataclass
class RoutePlan:
    """Deterministic route-planner decision over a capability catalog."""

    route: Optional[WebCapability]
    ordered_capabilities: List[WebCapability]
    fallback_reasons: List[Dict[str, Any]]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "route": self.route.to_dict() if self.route else None,
            "ordered_capabilities": [cap.to_dict() for cap in self.ordered_capabilities],
            "fallback_reasons": list(self.fallback_reasons),
        }


def tools_to_capabilities(
    tools: Iterable[Dict[str, Any]],
    *,
    namespace: str,
    fallback_chain: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Convert existing Hydra tool descriptors into canonical IR dicts."""

    capabilities: List[Dict[str, Any]] = []
    for index, tool in enumerate(tools or []):
        if not isinstance(tool, dict):
            continue
        cap = tool_to_capability(
            tool,
            namespace=namespace,
            ordinal=index,
            fallback_chain=fallback_chain,
        )
        capabilities.append(cap.to_dict())
    return capabilities


def tool_to_capability(
    tool: Dict[str, Any],
    *,
    namespace: str,
    ordinal: int = 0,
    fallback_chain: Optional[List[str]] = None,
) -> WebCapability:
    meta = dict(tool.get("meta") or {})
    action = str(meta.get("action") or "").strip() or "unknown"
    source_type = _source_type(meta, action)
    side_effect = _side_effect(meta, action)
    name = str(tool.get("name") or f"capability_{ordinal}")
    description = str(tool.get("description") or name)
    input_schema = _input_schema(tool)
    output_schema = tool.get("output_schema") if isinstance(tool.get("output_schema"), dict) else None
    redaction_policy = _redaction_policy(input_schema, meta)
    cap_id = _stable_capability_id(namespace, name, source_type, meta)
    return WebCapability(
        id=cap_id,
        name=_namespace_tool_name(namespace, name),
        namespace=namespace,
        description=description,
        input_schema=input_schema,
        output_schema=output_schema,
        source_type=source_type,
        auth_required=_auth_required(meta),
        side_effect=side_effect,
        confidence=_confidence(tool, meta),
        verifier=CapabilityVerifier.from_meta(meta),
        fallback_chain=list(fallback_chain or _default_fallback_chain(source_type)),
        redaction_policy=redaction_policy,
        tool_name=name,
        meta=_redaction_safe_meta(meta),
    )


def plan_route(
    capabilities: Iterable[Dict[str, Any]],
    *,
    goal: Optional[str] = None,
) -> Dict[str, Any]:
    """Rank capabilities using Hydra's structured-first route policy."""

    caps = [_capability_from_dict(cap) for cap in capabilities or [] if isinstance(cap, dict)]
    tokens = _tokens(goal or "")
    scored = [(cap, _goal_score(cap, tokens)) for cap in caps]
    structured_match = bool(tokens) and any(
        score >= 0.2 and not _is_browser_route(cap)
        for cap, score in scored
    )
    scored.sort(
        key=lambda item: (
            int(structured_match and _is_browser_route(item[0])),
            -item[1] if tokens else 0.0,
            _route_priority(item[0]),
            -item[0].confidence,
            item[0].name,
        )
    )
    ranked = [cap for cap, _score in scored]
    relevance = {cap.id: score for cap, score in scored}
    fallback_reasons: List[Dict[str, Any]] = []
    route = None
    for cap in ranked:
        reason = (
            "low_relevance"
            if tokens and relevance.get(cap.id, 0.0) < 0.2
            else _capability_blocker(cap)
        )
        if reason is None and route is None:
            route = cap
        elif reason is not None:
            fallback_reasons.append({"capability_id": cap.id, "reason": reason})
    return RoutePlan(route=route, ordered_capabilities=ranked, fallback_reasons=fallback_reasons).to_dict()


def namespace_from_target(target: str) -> str:
    raw = str(target or "").strip().lower()
    parsed = urlparse(raw)
    if parsed.scheme and parsed.netloc:
        raw = f"{parsed.netloc}{parsed.path}"
    else:
        raw = raw.split("?", 1)[0]
    cleaned = re.sub(r"^https?://", "", raw)
    cleaned = re.sub(r"[^a-z0-9_.-]+", "_", cleaned).strip("_")
    return cleaned or "hydra"


def _capability_from_dict(payload: Dict[str, Any]) -> WebCapability:
    verifier = payload.get("verifier") or {}
    if isinstance(verifier, CapabilityVerifier):
        verifier_obj = verifier
    elif isinstance(verifier, dict):
        verifier_obj = CapabilityVerifier(
            type=str(verifier.get("type") or "none"),
            checks=[str(check) for check in verifier.get("checks", []) if check is not None],
        )
    else:
        verifier_obj = CapabilityVerifier()
    return WebCapability(
        id=str(payload.get("id") or ""),
        name=str(payload.get("name") or payload.get("tool_name") or ""),
        namespace=str(payload.get("namespace") or "hydra"),
        description=str(payload.get("description") or ""),
        input_schema=dict(payload.get("input_schema") or {}),
        output_schema=payload.get("output_schema") if isinstance(payload.get("output_schema"), dict) else None,
        source_type=str(payload.get("source_type") or "unknown"),
        auth_required=bool(payload.get("auth_required")),
        side_effect=str(payload.get("side_effect") or "unknown"),
        confidence=float(payload.get("confidence") or 0.0),
        verifier=verifier_obj,
        fallback_chain=[str(item) for item in payload.get("fallback_chain", [])],
        redaction_policy=dict(payload.get("redaction_policy") or {}),
        tool_name=str(payload.get("tool_name") or payload.get("name") or ""),
        meta=dict(payload.get("meta") or {}),
        ir_version=str(payload.get("ir_version") or IR_VERSION),
    )


def _source_type(meta: Dict[str, Any], action: str) -> str:
    explicit = meta.get("source_type") or meta.get("source_head") or meta.get("mcp_transport")
    if explicit:
        return str(explicit)
    if action == "api_call":
        return "api"
    if action == "mcp_call":
        return "mcp"
    if action == "graphql_call":
        return "graphql"
    if action == "static_data_query":
        return "embedded_app_data"
    if action in {"extract_content", "semantic_extract"}:
        return "static_extract"
    if action in MUTATING_ACTIONS:
        return "browser_dom"
    return "unknown"


def _side_effect(meta: Dict[str, Any], action: str) -> str:
    explicit = meta.get("side_effect") or meta.get("side_effect_class")
    if explicit:
        return str(explicit)
    method = str(meta.get("method") or "").upper()
    if action in {"extract_content", "semantic_extract", "static_data_query"}:
        return "read"
    if action in {"api_call", "mcp_call", "graphql_call"}:
        return "read" if method in {"", "GET", "HEAD", "OPTIONS"} else "remote_mutation"
    if action in {"screenshot", "pdf"}:
        return "capture"
    if action in MUTATING_ACTIONS:
        return "browser_mutation"
    return "unknown"


def _input_schema(tool: Dict[str, Any]) -> Dict[str, Any]:
    schema = dict(tool.get("parameters") or tool.get("inputSchema") or {})
    schema.setdefault("type", "object")
    schema.setdefault("properties", {})
    schema.setdefault("required", [])
    return schema


def _auth_required(meta: Dict[str, Any]) -> bool:
    for key in AUTH_META_KEYS:
        value = meta.get(key)
        if value:
            return True
    return False


def _confidence(tool: Dict[str, Any], meta: Dict[str, Any]) -> float:
    for key in ("confidence", "score"):
        value = meta.get(key, tool.get(key))
        try:
            if value is not None:
                return max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            pass
    source_type = _source_type(meta, str(meta.get("action") or ""))
    if source_type in {
        "api",
        "mcp",
        "openapi",
        "graphql",
        "ai_plugin_manifest",
        "llms_txt",
        "llms_full_txt",
        "embedded_app_data",
        "embedded_next",
        "embedded_nuxt",
        "embedded_remix",
        "embedded_svelte",
        "embedded_apollo",
        "embedded_relay",
        "json_ld",
    }:
        return 0.92
    if source_type in {"sitemap", "static_extract", "html_link", "download", "route_transition"}:
        return 0.76
    if source_type in {"html_form", "browser_dom"}:
        return 0.62
    return 0.5


def _redaction_policy(input_schema: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
    properties = input_schema.get("properties") if isinstance(input_schema, dict) else {}
    sensitive = set()
    if isinstance(properties, dict):
        for name in properties:
            lowered = str(name).lower()
            if any(marker in lowered for marker in ("password", "token", "secret", "api_key", "apikey", "authorization", "cookie")):
                sensitive.add(str(name))
    for key in ("sensitive_args", "sensitive_params"):
        values = meta.get(key)
        if isinstance(values, list):
            sensitive.update(str(value) for value in values if value is not None)
    return {
        "sensitive_input_fields": sorted(sensitive),
        "redact_result_keys": [
            "authorization",
            "cookie",
            "token",
            "secret",
            "password",
            "api_key",
            "apikey",
            "x-api-key",
            "vault_key",
        ],
    }


def _redaction_safe_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    safe: Dict[str, Any] = {}
    for key in (
        "action",
        "method",
        "role",
        # The SEMANTIC TARGET of a browser action: which control on the page it
        # acts on. bindings.py's _legacy_binding reads exactly these two keys
        # into BrowserBinding.semantic_target, so dropping them here handed the
        # executor a browser capability with nothing to resolve -- an H2
        # download/link capability arrived target-less and failed at execution
        # time, the SW-DATA41 defect one seam further on. They are an
        # accessible name and its nearby label: page-visible text, already
        # public in the capability's own tool_name, so nothing new is exposed.
        "target_name",
        "target_context",
        # THE SAME DEFECT AS THE TWO KEYS ABOVE, ONE CAPABILITY KIND LATER.
        # `head2_compiler` attaches `form_fields` (each field's param, visible
        # target label, placeholder and role) and `submit_button`, and
        # `_submit_form` builds its param->target map from them. Dropping them
        # here handed the executor a FORM capability with no fields to resolve,
        # so every argument fell back to the raw snake_case parameter name --
        # `text_input`, `customer_name` -- which no page displays. MEASURED live
        # on selenium.dev's web-form: the registry resolved `submit_form_submit`
        # with `form_fields: 0` while the compiler had built it with the labels.
        # Same standard as `target_name`: these are the form's own VISIBLE
        # labels, already public in the capability's tool_name and input schema,
        # never a value anyone typed. A test pins that shape.
        "form_fields",
        "submit_button",
        "capability",
        "source_head",
        "source_type",
        "source_ref",
        "identity",
        "verifier",
        "postcondition",
        "mcp_transport",
        "auth_hint",
        "drifted",
    ):
        if key in meta:
            safe[key] = meta[key]
    if "url" in meta:
        raw = str(meta.get("url") or "")
        safe["url_hash"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        safe["url_length"] = len(raw)
    return safe


def _stable_capability_id(namespace: str, name: str, source_type: str, meta: Dict[str, Any]) -> str:
    identity = meta.get("identity")
    if isinstance(identity, dict):
        identity_seed = identity
    else:
        identity_seed = {
            "name": name,
            "source_type": source_type,
            "action": meta.get("action"),
            "method": meta.get("method"),
            "url": meta.get("url"),
            "mcp_tool": meta.get("mcp_tool"),
            "selector": meta.get("selector"),
            "target_name": meta.get("target_name"),
        }
    raw = repr(sorted(identity_seed.items()))
    digest = hashlib.sha256(f"{namespace}|{raw}".encode("utf-8")).hexdigest()[:16]
    return f"cap_{digest}"


def _namespace_tool_name(namespace: str, name: str) -> str:
    ns = re.sub(r"[^A-Za-z0-9_]+", "_", namespace).strip("_") or "hydra"
    tool = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "tool"
    return f"{ns}__{tool}"


def _default_fallback_chain(source_type: str) -> List[str]:
    if source_type in {"api", "mcp", "openapi", "graphql", "ai_plugin_manifest", "llms_txt", "llms_full_txt"}:
        return ["embedded_app_data", "observed_xhr", "static_extract", "browser_probe", "browser_action"]
    if source_type in {
        "embedded_app_data",
        "embedded_next",
        "embedded_nuxt",
        "embedded_remix",
        "embedded_svelte",
        "embedded_apollo",
        "embedded_relay",
        "json_ld",
    }:
        return ["observed_xhr", "static_extract", "browser_probe", "browser_action"]
    if source_type in {"sitemap", "static_extract", "html_link", "download", "route_transition"}:
        return ["browser_probe", "browser_action"]
    if source_type == "browser_dom":
        return ["browser_action"]
    return ["browser_probe", "browser_action"]


def _route_priority(cap: WebCapability) -> int:
    source_order = {
        "verified_workflow": -1,
        "mcp": 0,
        "openapi": 1,
        "api": 1,
        "graphql": 2,
        "ai_plugin_manifest": 3,
        "llms_txt": 4,
        "llms_full_txt": 4,
        "embedded_app_data": 5,
        "embedded_next": 5,
        "embedded_nuxt": 5,
        "embedded_remix": 5,
        "embedded_svelte": 5,
        "embedded_apollo": 5,
        "embedded_relay": 5,
        "json_ld": 6,
        "sitemap": 7,
        "observed_xhr": 8,
        "html_form": 9,
        "html_link": 10,
        "download": 11,
        "route_transition": 12,
        "static_extract": 13,
        "browser_probe": 14,
        "browser_dom": 15,
        "browser_action": 15,
    }
    mutation_penalty = 10 if cap.side_effect in {"remote_mutation", "browser_mutation"} else 0
    return source_order.get(cap.source_type, 8) + mutation_penalty


def _is_browser_route(cap: WebCapability) -> bool:
    return cap.source_type in {"browser_probe", "browser_dom", "browser_action"}


def _goal_score(cap: WebCapability, tokens: set[str]) -> float:
    if not tokens:
        return 0.0
    haystack = _tokens(f"{cap.name} {cap.description} {cap.tool_name}")
    return len(tokens & haystack) / max(1, len(tokens))


def _capability_blocker(cap: WebCapability) -> Optional[str]:
    if cap.confidence < 0.2:
        return "low_confidence"
    if cap.auth_required and not cap.redaction_policy:
        return "missing_auth_policy"
    if cap.verifier.type == "none" and cap.side_effect in {"remote_mutation", "browser_mutation"}:
        return "verifier_unavailable"
    return None


def _tokens(value: str) -> set[str]:
    return {token for token in re.split(r"[^a-z0-9]+", value.lower()) if len(token) > 2}


# ---------------------------------------------------------------------------
# Output-schema normalization
#
# H3's response-shape inference (``head3_sniffer._infer_schema_single``) does
# not produce JSON Schema: it produces a compact private "type sketch" --
# scalar type tokens (``"str"``, ``"int"``, ``"float"``, ``"bool"``,
# ``"NoneType"``, ...), optionally suffixed with ``"?"``; plain ``dict``/
# ``list`` nesting for observed objects/arrays; and an explicit
# ``{"__optional": True, "__schema": <schema>}`` wrapper marking a
# non-scalar field that was only present in some observed samples (see
# ``head3_sniffer._wrap_optional``). ``normalize_output_schema`` rewrites
# that vocabulary into a valid JSON Schema (Draft 2020-12) node usable as
# ``CapabilityDescriptor.output_schema`` (and therefore foldable into
# ``semantic_fingerprint``), so H1/H3 can surface real response shapes
# instead of discarding them.
# ---------------------------------------------------------------------------

_SKETCH_TYPE_TOKENS: Dict[str, str] = {
    "str": "string",
    "string": "string",
    "int": "integer",
    "integer": "integer",
    "float": "number",
    "number": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "nonetype": "null",
    "null": "null",
    "dict": "object",
    "object": "object",
    "list": "array",
    "array": "array",
}


def _unwrap_optional_sketch(node: Any) -> tuple[Any, bool]:
    if isinstance(node, Mapping) and node.get("__optional") is True and "__schema" in node:
        return node["__schema"], True
    if isinstance(node, str) and node.endswith("?"):
        return node[:-1], True
    return node, False


def _sketch_to_json_schema(node: Any) -> Dict[str, Any]:
    node, _ = _unwrap_optional_sketch(node)
    if isinstance(node, Mapping):
        properties: Dict[str, Any] = {}
        required: List[str] = []
        for raw_key, raw_value in node.items():
            key = str(raw_key)
            value, optional = _unwrap_optional_sketch(raw_value)
            properties[key] = _sketch_to_json_schema(value)
            if not optional:
                required.append(key)
        schema: Dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            schema["required"] = sorted(required)
        return schema
    if isinstance(node, (list, tuple)):
        if not node:
            return {"type": "array"}
        return {"type": "array", "items": _sketch_to_json_schema(node[0])}
    if isinstance(node, str):
        json_type = _SKETCH_TYPE_TOKENS.get(node.lower())
        return {"type": json_type} if json_type else {}
    # Unrecognized leaf shape (e.g. a raw Python value slipped through): fall
    # back to an unconstrained schema node rather than raising, since this is
    # best-effort shape recovery, not a strict contract.
    return {}


def normalize_output_schema(sketch: Any) -> Optional[Dict[str, Any]]:
    """Convert an H3-style private type-sketch into JSON Schema (Draft 2020-12).

    Returns ``None`` for ``None``/empty input so callers can omit
    ``output_schema`` entirely (rather than attach a vacuous ``{}`` schema)
    when no response shape was ever observed. The result is plain, mutable
    ``dict``/``list`` data -- exactly what ``CapabilityDescriptor.output_schema``
    and :func:`semantic_fingerprint` expect as input; it is validated the same
    way any other output_schema is, by ``CapabilityDescriptor``'s
    ``_output_is_schema`` field validator.
    """

    if sketch is None or sketch == {} or sketch == []:
        return None
    return _sketch_to_json_schema(sketch)
