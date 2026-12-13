"""Private executable bindings for canonical Hydra capabilities."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Literal, Mapping, Optional, Protocol, TypeAlias
from urllib.parse import parse_qsl, urlparse

from ..capabilities import (
    AuthRequirement,
    AvailabilityState,
    CapabilityDescriptor,
    CapabilitySource,
    Condition,
    CostEstimate,
    FreshnessPolicy,
    FrozenDict,
    ProvenanceDescriptor,
    RedactionPolicy,
    TrustLevel,
    VerifierDescriptor,
    capability_id_for,
    freeze_json,
    semantic_fingerprint,
    thaw_json,
)
from ..side_effects import SideEffect
from ..side_effects import classify_tool_operation


ParameterLocation: TypeAlias = Literal["path", "query", "header", "cookie", "body"]
McpTransport: TypeAlias = Literal["streamable-http", "sse", "stdio"]


def _frozen_object(value: Mapping[str, Any]) -> FrozenDict:
    frozen = freeze_json(value)
    if not isinstance(frozen, FrozenDict):
        raise ValueError("binding value must be a JSON object")
    return frozen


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
_STRUCTURAL_SECRET_FIELDS = {
    "auth_handles",
    "sensitive_args",
    "sensitive_params",
}


def _is_sensitive_name(value: str) -> bool:
    lowered = value.lower()
    return any(part in lowered for part in _SECRET_NAME_PARTS)


def _is_empty_or_redacted(value: Any) -> bool:
    return value in (None, "", "[REDACTED]") or value in ((), [], {})


def _reject_legacy_secret_values(value: Any, *, path: str = "meta") -> None:
    if isinstance(value, Mapping):
        for raw_key, item in value.items():
            key = str(raw_key)
            child_path = f"{path}.{key}"
            if key in _STRUCTURAL_SECRET_FIELDS or key.endswith("_params"):
                _reject_legacy_canaries(item, path=child_path)
                continue
            if _is_sensitive_name(key) and not _is_empty_or_redacted(item):
                raise ValueError(f"secret-bearing legacy metadata is not allowed at {child_path}")
            if key in {"url", "endpoint"} and isinstance(item, str):
                parsed = urlparse(item)
                if parsed.username or parsed.password:
                    raise ValueError(f"secret-bearing legacy URL is not allowed at {child_path}")
                _reject_legacy_secret_values(
                    dict(parse_qsl(parsed.query, keep_blank_values=True)),
                    path=f"{child_path}.query",
                )
            _reject_legacy_secret_values(item, path=child_path)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_legacy_secret_values(item, path=f"{path}[{index}]")
    else:
        _reject_legacy_canaries(value, path=path)


def _reject_legacy_canaries(value: Any, *, path: str) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            _reject_legacy_canaries(str(key), path=f"{path}.<key>")
            _reject_legacy_canaries(item, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_legacy_canaries(item, path=f"{path}[{index}]")
    elif isinstance(value, str):
        upper = value.upper()
        if any(marker in upper for marker in _SECRET_CANARIES):
            raise ValueError(f"secret canary is not allowed at {path}")


def _extract_auth_handles(meta: Mapping[str, Any]) -> tuple[str, ...]:
    return _validate_auth_handles(meta.get("auth_handles") or ())


def _validate_auth_handles(raw_handles: Any) -> tuple[str, ...]:
    if not isinstance(raw_handles, (list, tuple)):
        raise ValueError("auth_handles must be a list of opaque H6 references")
    handles: list[str] = []
    for raw_handle in raw_handles:
        handle = str(raw_handle).strip()
        _reject_legacy_canaries(handle, path="meta.auth_handles")
        if not handle.startswith(("vault:", "h6:")) or any(
            marker in handle for marker in ("=", "Bearer ", " ")
        ):
            raise ValueError("auth_handles must contain only opaque H6 references")
        handles.append(handle)
    return tuple(dict.fromkeys(handles))


def _sanitize_legacy_metadata(meta: Mapping[str, Any]) -> dict[str, Any]:
    _reject_legacy_secret_values(meta)
    return {
        str(key): thaw_json(freeze_json(value))
        for key, value in meta.items()
        if key != "auth_handles"
    }


def _frozen_private_object(value: Mapping[str, Any], *, path: str) -> FrozenDict:
    _reject_legacy_secret_values(value, path=path)
    return _frozen_object(value)


@dataclass(frozen=True, slots=True)
class HttpBinding:
    method: str
    url_template: str
    parameter_locations: Mapping[str, ParameterLocation] = field(default_factory=dict)
    query_defaults: Mapping[str, Any] = field(default_factory=dict)
    body_root_parameter: Optional[str] = None
    graphql_operation: Optional[Mapping[str, Any]] = None
    execution_metadata: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        method = str(self.method or "GET").upper()
        parsed = urlparse(str(self.url_template or ""))
        if not parsed.scheme or not parsed.hostname:
            raise ValueError("HTTP binding requires an absolute URL template")
        object.__setattr__(self, "method", method)
        object.__setattr__(self, "url_template", str(self.url_template))
        object.__setattr__(self, "parameter_locations", _frozen_object(self.parameter_locations))
        object.__setattr__(
            self,
            "query_defaults",
            _frozen_private_object(self.query_defaults, path="binding.query_defaults"),
        )
        if self.graphql_operation is not None:
            object.__setattr__(self, "graphql_operation", _frozen_object(self.graphql_operation))
        object.__setattr__(
            self,
            "execution_metadata",
            _frozen_private_object(self.execution_metadata, path="binding.execution_metadata"),
        )


@dataclass(frozen=True, slots=True)
class McpBinding:
    endpoint: str
    tool_name: str
    transport: McpTransport
    protocol_version: str = "2025-06-18"
    app_name: Optional[str] = None
    execution_metadata: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not str(self.tool_name or "").strip():
            raise ValueError("MCP binding requires a tool_name")
        if self.transport != "stdio":
            parsed = urlparse(str(self.endpoint or ""))
            if not parsed.scheme or not parsed.hostname:
                raise ValueError("remote MCP binding requires an absolute endpoint")
        object.__setattr__(self, "endpoint", str(self.endpoint))
        object.__setattr__(self, "tool_name", str(self.tool_name))
        object.__setattr__(
            self,
            "execution_metadata",
            _frozen_private_object(self.execution_metadata, path="binding.execution_metadata"),
        )


@dataclass(frozen=True, slots=True)
class StaticBinding:
    data: Any
    source_fingerprint: str
    execution_metadata: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not str(self.source_fingerprint).startswith("sha256:"):
            raise ValueError("static binding requires a source fingerprint")
        _reject_legacy_secret_values(self.data, path="binding.data")
        object.__setattr__(self, "data", freeze_json(self.data))
        object.__setattr__(self, "source_fingerprint", str(self.source_fingerprint))
        object.__setattr__(
            self,
            "execution_metadata",
            _frozen_private_object(self.execution_metadata, path="binding.execution_metadata"),
        )


@dataclass(frozen=True, slots=True)
class BrowserBinding:
    action: str
    semantic_target: Mapping[str, Any]
    selector: Optional[str] = field(default=None, repr=False)
    postconditions: tuple[Condition, ...] = ()
    execution_metadata: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not str(self.action or "").strip():
            raise ValueError("browser binding requires an action")
        object.__setattr__(self, "action", str(self.action))
        object.__setattr__(self, "semantic_target", _frozen_object(self.semantic_target))
        object.__setattr__(self, "postconditions", tuple(self.postconditions))
        object.__setattr__(
            self,
            "execution_metadata",
            _frozen_private_object(self.execution_metadata, path="binding.execution_metadata"),
        )


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    capability_id: str
    argument_map: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not str(self.capability_id or "").strip():
            raise ValueError("workflow step requires a capability_id")
        object.__setattr__(self, "capability_id", str(self.capability_id))
        object.__setattr__(self, "argument_map", _frozen_object(self.argument_map))


@dataclass(frozen=True, slots=True)
class WorkflowBinding:
    steps: tuple[WorkflowStep, ...]
    step_fingerprints: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(self, "step_fingerprints", tuple(self.step_fingerprints))
        if len(self.steps) != len(self.step_fingerprints):
            raise ValueError("workflow steps and fingerprints must have equal length")


CapabilityBinding: TypeAlias = (
    HttpBinding | McpBinding | StaticBinding | BrowserBinding | WorkflowBinding
)

_BROWSER_ACTIONS = {
    "navigate",
    "click",
    "type",
    "evaluate_js",
    "scroll",
    "extract_content",
    "extract",
    "semantic_extract",
    "visual_mark",
    "id_click",
    "select_option",
    "set_input_files",
    "press_key",
    "hover",
    # Pointer drag (sliders, drag-and-drop, price filters). Listed here for the
    # reason the comment below states: omitting an action does not hide it, it
    # makes it a tool that exists right up until it is used.
    "drag",
    # Tab/popup switching -- the executor's active page follows the session's
    # enclave, so this must bind like every other semantic browser action.
    "switch_page",
    "screenshot",
    "pdf",
    # History navigation. Omitting an action here does not merely hide it: the
    # tool still compiles and the driver still chooses it, and only then does
    # binding raise "unsupported legacy action" -- a tool that exists right up
    # until it is used.
    "go_back",
    "go_forward",
    # H2's form-submit and file-download capabilities (head2_compiler.py's
    # ``_h2_form_tool``/``_h2_link_tool``) identify their target purely via
    # role/name/identity (no plaintext selector or URL survives redaction),
    # so they compile the same way every other semantic browser action does:
    # as a ``BrowserBinding`` keyed on that stable semantic target.
    "submit_form",
    "download_file",
    # DELIBERATELY REMOVED: "fill_and_submit_form". It was reserved here for a
    # future compound action, but nothing minted it and ActionExecutor.execute
    # had no branch for it -- so the ONLY thing the reservation could do was let
    # a tool compile that would fail at execution time with "Unknown action",
    # which is this defect (SW-DATA41) in latent form. Reserve capacity by
    # WIRING the action, never by accepting a name the executor cannot run.
    # tests/runtime/test_every_minted_action_is_executable.py holds the line.
}


class ExecutionVerifier(Protocol):
    async def verify(self, output: Any, *, context: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class ExecutableCapability:
    descriptor: CapabilityDescriptor
    binding: CapabilityBinding
    auth_handles: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    verifier: Optional[ExecutionVerifier] = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "auth_handles", _validate_auth_handles(self.auth_handles))
        object.__setattr__(
            self,
            "aliases",
            tuple(
                dict.fromkeys(
                    str(item) for item in self.aliases if str(item).strip()
                )
            ),
        )


def binding_semantics(binding: CapabilityBinding) -> FrozenDict:
    """Return selector-, secret-, and runtime-free operation semantics."""

    if isinstance(binding, HttpBinding):
        parsed = urlparse(binding.url_template)
        operation: dict[str, Any] = {
            "kind": "http",
            "method": binding.method,
            "path": parsed.path or "/",
            "parameter_locations": thaw_json(binding.parameter_locations),
        }
        if binding.graphql_operation is not None:
            operation["graphql_operation"] = thaw_json(binding.graphql_operation)
    elif isinstance(binding, McpBinding):
        parsed = urlparse(binding.endpoint)
        if binding.transport == "stdio":
            server_identity = binding.app_name or parsed.netloc or parsed.path
        else:
            server_identity = parsed.path or "/"
        operation = {
            "kind": "mcp",
            "tool_name": binding.tool_name,
            "transport": binding.transport,
            "app_name": binding.app_name,
            "server_identity": server_identity,
        }
    elif isinstance(binding, StaticBinding):
        operation = {
            "kind": "static",
            "source_fingerprint": binding.source_fingerprint,
        }
    elif isinstance(binding, BrowserBinding):
        raw_target = thaw_json(binding.semantic_target)
        # ``target_context`` is the STABLE disambiguator for identically-named
        # controls (a product grid's six "Add to cart" buttons carry distinct
        # nearby-product context -- "Sauce Labs Onesie" vs "...Backpack"). It is
        # NOT a brittle selector, so including it keeps the semantics
        # selector-free while making genuinely-different operations distinct --
        # without it all six buttons share one binding key and five are dropped
        # from the registry as "duplicates", so the agent can only ever click one.
        stable_keys = ("role", "name", "target_name", "capability", "target_context")
        stable_target = {
            key: raw_target[key]
            for key in stable_keys
            if key in raw_target
        }
        identity = raw_target.get("identity")
        if isinstance(identity, Mapping):
            for key in stable_keys:
                if key in identity:
                    stable_target.setdefault(key, identity[key])
        operation = {
            "kind": "browser",
            "action": binding.action,
            "semantic_target": stable_target,
        }
    elif isinstance(binding, WorkflowBinding):
        operation = {
            "kind": "workflow",
            "step_fingerprints": list(binding.step_fingerprints),
        }
    else:  # pragma: no cover - the closed union is enforced by registry validation
        raise TypeError(f"Unsupported capability binding: {type(binding).__name__}")
    return _frozen_object(operation)


def binding_origin(binding: CapabilityBinding) -> Optional[str]:
    if isinstance(binding, HttpBinding):
        parsed = urlparse(binding.url_template)
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    if isinstance(binding, McpBinding) and binding.transport != "stdio":
        parsed = urlparse(binding.endpoint)
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    return None


def binding_execution_metadata(binding: CapabilityBinding) -> dict[str, Any]:
    """Materialize private driver metadata without exposing it to catalogs."""

    raw_metadata = getattr(binding, "execution_metadata", FrozenDict({}))
    metadata = thaw_json(raw_metadata)
    if not isinstance(metadata, dict):
        metadata = {}
    if isinstance(binding, HttpBinding):
        metadata.setdefault("action", "api_call")
        metadata["method"] = binding.method
        metadata["url"] = binding.url_template
        locations = thaw_json(binding.parameter_locations)
        for location in ("path", "query", "header", "cookie", "body"):
            metadata[f"{location}_params"] = [
                name for name, value in locations.items() if value == location
            ]
        metadata["query_defaults"] = thaw_json(binding.query_defaults)
        if binding.body_root_parameter is not None:
            metadata["body_root_param"] = binding.body_root_parameter
        if binding.graphql_operation is not None:
            metadata["graphql_operation"] = thaw_json(binding.graphql_operation)
    elif isinstance(binding, McpBinding):
        metadata.setdefault("action", "mcp_call")
        metadata["url"] = binding.endpoint
        metadata["mcp_tool"] = binding.tool_name
        metadata["mcp_transport"] = binding.transport
        metadata["mcp_protocol_version"] = binding.protocol_version
        if binding.app_name is not None:
            metadata["mcp_app_name"] = binding.app_name
    elif isinstance(binding, StaticBinding):
        metadata.setdefault("action", "static_data_query")
        metadata["app_data"] = thaw_json(binding.data)
    elif isinstance(binding, BrowserBinding):
        metadata.setdefault("action", binding.action)
        target = thaw_json(binding.semantic_target)
        for key, value in target.items():
            metadata.setdefault(key, value)
        if binding.selector is not None:
            metadata["selector"] = binding.selector
        if binding.postconditions:
            metadata["postconditions"] = [thaw_json(item) for item in binding.postconditions]
    elif isinstance(binding, WorkflowBinding):
        metadata.setdefault("action", "verified_workflow")
        metadata["steps"] = [
            {
                "capability_id": step.capability_id,
                "semantic_fingerprint": fingerprint,
                "argument_map": thaw_json(step.argument_map),
            }
            for step, fingerprint in zip(binding.steps, binding.step_fingerprints)
        ]
    return metadata


#: The verifier this module INVENTS for a consequential capability whose source
#: declared none -- a placeholder, never an observation.
#:
#: It exists for exactly one reason: ``runtime/registry.py`` ("verifier is
#: required for consequential capability") refuses to register a non-READ_ONLY
#: capability whose ``verifier`` is ``None``, so absence cannot be carried
#: through. Nothing performs the check it names -- ``execution_result`` appears
#: nowhere else in the repository -- and every non-READ_ONLY ``SideEffect``
#: receives this identical stamp, so it distinguishes nothing.
#:
#: Its VALUE is deliberately frozen. ``descriptor_for_binding`` folds the
#: verifier into ``semantic_fingerprint``, and ``capability_id`` is derived from
#: that fingerprint, so relabelling this stamp would move the id of every
#: mutating capability compiled from legacy metadata.
#:
#: Readers must treat it as "no verifier was declared", not as evidence of
#: verifiability: ``runtime/planner.py`` (``_verifier_strength``) compares
#: against this exact value so the invented stamp earns no rank credit.
SYNTHESIZED_VERIFIER = VerifierDescriptor(
    type="runtime_evidence",
    checks=("execution_result",),
)


def _legacy_verifier(meta: Mapping[str, Any], effect: SideEffect) -> Optional[VerifierDescriptor]:
    raw = meta.get("verifier") or meta.get("postcondition") or meta.get("postconditions")
    if isinstance(raw, Mapping):
        checks = raw.get("checks")
        if isinstance(checks, (list, tuple)):
            normalized_checks = tuple(str(item) for item in checks)
        else:
            normalized_checks = tuple(sorted(str(key) for key in raw))
        return VerifierDescriptor(
            type=str(raw.get("type") or "postcondition"),
            checks=normalized_checks,
        )
    if isinstance(raw, (list, tuple)):
        return VerifierDescriptor(type="postcondition", checks=tuple(map(str, raw)))
    if raw:
        return VerifierDescriptor(type=str(raw))
    if effect is not SideEffect.READ_ONLY:
        return SYNTHESIZED_VERIFIER
    return None


def _legacy_source(meta: Mapping[str, Any], action: str) -> CapabilitySource:
    source = str(meta.get("source_type") or "").lower()
    aliases = {
        "openapi": CapabilitySource.OPENAPI,
        "api": CapabilitySource.API,
        "graphql": CapabilitySource.GRAPHQL,
        "mcp": CapabilitySource.MCP,
        "mcp_app": CapabilitySource.MCP,
        "embedded_app_data": CapabilitySource.EMBEDDED_DATA,
        "observed_xhr": CapabilitySource.OBSERVED_XHR,
        "sitemap": CapabilitySource.SITEMAP,
        "html_form": CapabilitySource.FORM,
        "browser_dom": CapabilitySource.DOM,
        "verified_workflow": CapabilitySource.WORKFLOW,
    }
    if source in aliases:
        return aliases[source]
    if action in {"api_call", "graphql_call"}:
        return CapabilitySource.API
    if action in {"mcp_call", "mcp_app_call"}:
        return CapabilitySource.MCP
    if action == "static_data_query":
        return CapabilitySource.EMBEDDED_DATA
    if action == "verified_workflow":
        return CapabilitySource.WORKFLOW
    return CapabilitySource.DOM


def _legacy_binding(meta: Mapping[str, Any]) -> CapabilityBinding:
    action = str(meta.get("action") or "").strip()
    if action in {"api_call", "graphql_call"}:
        url = str(meta.get("url") or "")
        parameter_locations: dict[str, ParameterLocation] = {}
        for location in ("path", "query", "header", "cookie", "body"):
            names = meta.get(f"{location}_params")
            if isinstance(names, (list, tuple)):
                for name in names:
                    parameter_locations[str(name)] = location  # type: ignore[assignment]
        raw_query_defaults = meta.get("query_defaults")
        query_defaults: Mapping[str, Any] = (
            raw_query_defaults if isinstance(raw_query_defaults, Mapping) else {}
        )
        return HttpBinding(
            method=str(
                meta.get("method")
                or ("POST" if action == "graphql_call" else "GET")
            ),
            url_template=url,
            parameter_locations=parameter_locations,
            query_defaults=query_defaults,
            body_root_parameter=(
                str(meta["body_root_param"])
                if meta.get("body_root_param") is not None
                else None
            ),
            graphql_operation=(
                meta.get("graphql_operation")
                if isinstance(meta.get("graphql_operation"), Mapping)
                else None
            ),
            execution_metadata=meta,
        )
    if action in {"mcp_call", "mcp_app_call"}:
        raw_app = meta.get("mcp_app")
        app: Mapping[str, Any] = raw_app if isinstance(raw_app, Mapping) else {}
        default_transport = "stdio" if action == "mcp_app_call" else "streamable-http"
        transport = str(meta.get("mcp_transport") or default_transport)
        if transport not in {"stdio", "sse", "streamable-http"}:
            transport = "streamable-http"
        app_name = str(meta.get("mcp_app_name") or app.get("server") or "").strip()
        tool_name = str(
            meta.get("mcp_tool")
            or meta.get("upstream_tool")
            or app.get("tool")
            or meta.get("tool_name")
            or ""
        )
        return McpBinding(
            endpoint=str(meta.get("url") or meta.get("endpoint") or f"stdio://{app_name or 'local'}"),
            tool_name=tool_name,
            transport=transport,  # type: ignore[arg-type]
            protocol_version=str(meta.get("mcp_protocol_version") or "2025-06-18"),
            app_name=app_name or None,
            execution_metadata=meta,
        )
    if action == "static_data_query":
        data = meta.get("app_data", meta.get("data"))
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
        return StaticBinding(
            data=data,
            source_fingerprint="sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
            execution_metadata=meta,
        )
    if action == "verified_workflow":
        raw_steps = meta.get("steps")
        steps: list[WorkflowStep] = []
        fingerprints: list[str] = []
        if isinstance(raw_steps, (list, tuple)):
            for raw_step in raw_steps:
                if not isinstance(raw_step, Mapping):
                    continue
                raw_argument_map = raw_step.get("argument_map")
                argument_map: Mapping[str, Any] = (
                    raw_argument_map
                    if isinstance(raw_argument_map, Mapping)
                    else {}
                )
                steps.append(
                    WorkflowStep(
                        capability_id=str(raw_step.get("capability_id") or ""),
                        argument_map=argument_map,
                    )
                )
                fingerprints.append(str(raw_step.get("semantic_fingerprint") or "unknown"))
        return WorkflowBinding(tuple(steps), tuple(fingerprints))
    if action in _BROWSER_ACTIONS:
        semantic_target = {
            key: meta[key]
            for key in (
                "role", "target_name", "name", "capability", "identity",
                # Carry the stable nearby-context disambiguator so the binding
                # semantics can tell six identically-named "Add to cart" buttons
                # apart (see binding_semantics) instead of deduping them to one.
                "target_context",
            )
            if key in meta
        }
        if not semantic_target:
            semantic_target = {"action": action}
        return BrowserBinding(
            action=action,
            semantic_target=semantic_target,
            selector=(str(meta.get("selector")) if meta.get("selector") else None),
            execution_metadata=meta,
        )
    raise ValueError(f"unsupported legacy action: {action or '<missing>'}")


def legacy_tool_from_capability(
    capability: Mapping[str, Any],
) -> Optional[dict[str, Any]]:
    """Convert one canonical capability dict into the legacy tool-dict shape.

    This is the inverse translation ``executable_from_legacy_tool`` expects
    as input. It is a pure function of ``capability`` (no session/SDK state)
    so any caller -- ``HydraSDK`` or an adapter's registry fallback -- can
    reuse it without depending on a live SDK instance.
    """

    raw_meta = capability.get("meta")
    meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    source_type = str(capability.get("source_type") or "")
    if not meta.get("action"):
        if source_type == "mcp_app":
            meta["action"] = "mcp_app_call"
        elif source_type == "verified_workflow":
            meta["action"] = "verified_workflow"
        else:
            return None
    meta.setdefault("source_type", source_type)
    meta.setdefault("side_effect", capability.get("side_effect"))
    meta.setdefault("verifier", capability.get("verifier"))
    meta.setdefault("confidence", capability.get("confidence"))
    if capability.get("id"):
        meta.setdefault("legacy_capability_id", str(capability.get("id")))
    name = str(capability.get("tool_name") or capability.get("name") or "").strip()
    if not name:
        return None
    return {
        "name": name,
        "description": str(capability.get("description") or name),
        "parameters": capability.get("input_schema") or {},
        "output_schema": capability.get("output_schema"),
        "confidence": capability.get("confidence"),
        "meta": meta,
    }


def legacy_tools_from_capabilities(
    capabilities: Optional[Any],
) -> Optional[list[dict[str, Any]]]:
    """Convert a list of canonical capability dicts into legacy tool dicts.

    Returns ``None`` (rather than an empty list) when ``capabilities`` is not
    a non-empty list, or when none of its entries convert successfully, so
    callers can cleanly fall back to another source (e.g. a persisted
    ``jit_tools`` projection) with ``result or fallback``.
    """

    if not isinstance(capabilities, list) or not capabilities:
        return None
    tools = [
        tool
        for tool in (
            legacy_tool_from_capability(capability)
            for capability in capabilities
            if isinstance(capability, Mapping)
        )
        if tool is not None
    ]
    return tools or None


def rehydrate_warm_seed_tools(
    capabilities: Optional[Any],
    jit_tools: Optional[Any],
) -> Optional[list[dict[str, Any]]]:
    """Rebuild the warm-mount registry seed from a persisted profile.

    A persisted profile stores BOTH the redaction-safe public
    ``capabilities`` (url-stripped -- ``_redaction_safe_meta`` keeps only
    ``url_hash``/``url_length``) and the private ``jit_tools`` projection
    (``to_jit_tools`` -- carrying the full execution metadata, incl. the
    concrete ``url``, only in the local archive DB, never in the public
    catalog).

    Seeding a warm registry from the capabilities alone fails:
    ``executable_from_legacy_tool`` rejects every HTTP tool with "HTTP
    binding requires an absolute URL template", leaving the registry empty
    and the restored route-plan primary (a valid COLD-registry
    ``capability_id``) unresolvable. So prefer the ``jit_tools`` projection,
    which is a lossless mirror of the cold registry: re-compiling it
    reproduces the EXACT cold ``capability_id`` the persisted route-plan
    references (see ``registry.to_jit_tools`` <-> ``executable_from_legacy_tool``
    round-trip). This is a read of the private archive copy purely to
    reconstruct the private bindings -- it never re-introduces ``url`` into
    the public capabilities, so the redaction boundary is preserved.

    Falls back to the capability-derived tools for older/minimal profiles
    saved without ``jit_tools`` (e.g. archive-only unit fixtures). Returns
    ``None`` when neither source yields tools, so callers can treat it as a
    cache miss.
    """

    jit_list = (
        [tool for tool in jit_tools if isinstance(tool, Mapping) and tool.get("name")]
        if isinstance(jit_tools, list)
        else []
    )
    if jit_list:
        return [dict(tool) for tool in jit_list]
    return legacy_tools_from_capabilities(capabilities)


def executable_from_legacy_tool(
    tool: Mapping[str, Any],
    *,
    namespace: str,
    origin: str,
) -> ExecutableCapability:
    """Compile one legacy JIT descriptor into a complete registry entry."""

    name = str(tool.get("name") or "").strip()
    if not name:
        raise ValueError("legacy tool requires a name")
    raw_meta = tool.get("meta")
    unsafe_meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
    auth_handles = _extract_auth_handles(unsafe_meta)
    meta: Mapping[str, Any] = _sanitize_legacy_metadata(unsafe_meta)
    binding = _legacy_binding(meta)
    effect = classify_tool_operation(dict(meta))
    verifier = _legacy_verifier(meta, effect)
    raw_schema = tool.get("parameters") or tool.get("inputSchema") or {}
    input_schema = raw_schema if isinstance(raw_schema, Mapping) else {}
    raw_output = tool.get("output_schema") or tool.get("outputSchema")
    output_schema = raw_output if isinstance(raw_output, Mapping) else None
    source = _legacy_source(meta, str(meta.get("action") or ""))
    effective_origin = binding_origin(binding) or origin
    auth_required = bool(
        auth_handles
        or meta.get("auth_required")
        or meta.get("requires_auth")
        or meta.get("security")
    )
    sensitive_fields: tuple[str, ...] = tuple(
        str(item)
        for item in (meta.get("sensitive_params") or meta.get("sensitive_args") or ())
    )
    descriptor = descriptor_for_binding(
        binding,
        namespace=namespace,
        name=name,
        description=str(tool.get("description") or name),
        source=source,
        origin=effective_origin,
        side_effect=effect,
        trust=TrustLevel.OBSERVED,
        confidence=float(tool.get("confidence") or meta.get("confidence") or 0.75),
        input_schema=input_schema,
        output_schema=output_schema,
        auth_requirements=(AuthRequirement(kind="bound"),) if auth_required else (),
        verifier=verifier,
        provenance=ProvenanceDescriptor(
            source_head=str(meta.get("source_head") or "migration"),
            discovered_via=str(meta.get("source_type") or meta.get("action") or "legacy"),
            artifact_fingerprint="sha256:" + hashlib.sha256(
                json.dumps(
                    {"name": name, "operation": thaw_json(binding_semantics(binding))},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        ),
        redaction_policy=RedactionPolicy(sensitive_input_fields=sensitive_fields),
    )
    aliases = tuple(
        alias
        for item in (
            meta.get("legacy_capability_id"),
            *(meta.get("legacy_aliases") or ()),
        )
        if item
        for alias in (str(item),)
        if alias not in {descriptor.capability_id, descriptor.name}
    )
    return ExecutableCapability(
        descriptor=descriptor,
        binding=binding,
        auth_handles=auth_handles,
        aliases=aliases,
    )


def descriptor_for_binding(
    binding: CapabilityBinding,
    *,
    namespace: str,
    name: str,
    description: str,
    source: CapabilitySource,
    origin: str,
    side_effect: SideEffect,
    trust: TrustLevel,
    confidence: float,
    input_schema: Optional[Mapping[str, Any]] = None,
    output_schema: Optional[Mapping[str, Any]] = None,
    intent_tags: tuple[str, ...] = (),
    auth_requirements: tuple[AuthRequirement, ...] = (),
    freshness: Optional[FreshnessPolicy] = None,
    cost: Optional[CostEstimate] = None,
    runtime_constraints: tuple[str, ...] = (),
    preconditions: tuple[Condition, ...] = (),
    postconditions: tuple[Condition, ...] = (),
    verifier: Optional[VerifierDescriptor] = None,
    fallback_ids: tuple[str, ...] = (),
    provenance: Optional[ProvenanceDescriptor] = None,
    redaction_policy: Optional[RedactionPolicy] = None,
    availability: AvailabilityState = AvailabilityState.AVAILABLE,
) -> CapabilityDescriptor:
    public_input = input_schema or {"type": "object", "properties": {}, "required": []}
    fingerprint = semantic_fingerprint(
        origin=origin,
        operation=binding_semantics(binding),
        input_schema=public_input,
        output_schema=output_schema,
        side_effect=side_effect,
        verifier=verifier,
    )
    return CapabilityDescriptor.model_validate(
        {
            "capability_id": capability_id_for(fingerprint),
            "semantic_fingerprint": fingerprint,
            "namespace": namespace,
            "name": name,
            "description": description,
            "intent_tags": intent_tags,
            "input_schema": public_input,
            "output_schema": output_schema,
            "source": source,
            "origin": origin,
            "auth_requirements": auth_requirements,
            "side_effect": side_effect,
            "trust": trust,
            "confidence": confidence,
            "freshness": freshness or FreshnessPolicy(),
            "cost": cost or CostEstimate(),
            "runtime_constraints": runtime_constraints,
            "preconditions": preconditions,
            "postconditions": postconditions,
            "verifier": verifier,
            "fallback_ids": fallback_ids,
            "provenance": provenance
            or ProvenanceDescriptor(
                source_head="migration",
                discovered_via=source.value,
                artifact_fingerprint=fingerprint,
            ),
            "redaction_policy": redaction_policy or RedactionPolicy(),
            "availability": availability,
        }
    )
