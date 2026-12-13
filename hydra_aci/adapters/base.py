"""BaseAdapter: shared foundation for all Hydra adapter implementations.

Provides tool-listing helpers, tool-call dispatch, schema refresh triggering,
and a canonical error-response shape so every adapter behaves consistently.
Concrete adapters must override :meth:`format_tools` and
:meth:`format_static_tool`.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
from typing import Any, Dict, Iterable, List, Tuple
from urllib.parse import urlparse

from ..action_executor import ActionExecutor
from ..capabilities import CapabilityDescriptor, namespace_from_target, thaw_json
from ..runtime.bindings import (
    binding_execution_metadata,
    executable_from_legacy_tool,
    legacy_tool_from_capability,
)
from ..runtime.registry import CapabilityRegistry

logger = logging.getLogger("hydra_aci.adapters.base")

# Actions that mutate page state and require a schema refresh afterwards.
_REFRESH_ACTIONS = ("click", "type", "id_click")


class BaseAdapter:
    """Abstract base class for all Hydra LLM/framework adapters.

    Subclasses must implement :meth:`format_tools` and
    :meth:`format_static_tool`.  All other shared behaviour — parameter
    normalisation, tool resolution, action execution with optional schema
    refresh, and canonical error shaping — is provided here.
    """

    #: One-line description surfaced by every adapter's static hydra_execute
    #: tool so that LLM clients understand what the tool does.
    HYDRA_EXECUTE_DESCRIPTION: str = (
        "Autonomously executes a goal on any website using Hydra. "
        "Navigates to the target, discovers interactive elements, and "
        "performs the requested action."
    )

    def __init__(self, sdk: Any) -> None:
        """Initialise the adapter.

        Args:
            sdk: A :class:`~hydra_aci.sdk.HydraSDK` instance (or compatible
                test double).  Stored as ``self.sdk``.  An
                :class:`~hydra_aci.action_executor.ActionExecutor` is also
                constructed immediately and stored as ``self.executor``.
        """
        self.sdk = sdk
        self.executor: ActionExecutor = ActionExecutor(sdk)

    # ------------------------------------------------------------------
    # Abstract interface — subclasses MUST implement these two methods.
    # ------------------------------------------------------------------

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Return JIT tools for *session_id* in the adapter's native format.

        Raises:
            NotImplementedError: Always — subclasses must override this.
        """
        raise NotImplementedError(
            f"{type(self).__name__} must implement format_tools()"
        )

    def format_static_tool(self) -> Dict[str, Any]:
        """Return the single static ``hydra_execute`` tool descriptor.

        Raises:
            NotImplementedError: Always — subclasses must override this.
        """
        raise NotImplementedError(
            f"{type(self).__name__} must implement format_static_tool()"
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Return canonical capability descriptors in Hydra's internal shape.

        Subclasses override this to emit provider/framework-native shapes. The
        default is useful for tests and function-based adapters that need the
        normalized, redaction-safe descriptor form.

        Args:
            capabilities: Canonical Web Capability IR dicts or dataclass-like
                objects.

        Returns:
            Legacy-compatible Hydra tool descriptors with ``name``,
            ``description``, ``parameters``, and redaction-safe ``meta``.
        """
        return self.capabilities_to_tool_descriptors(capabilities)

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_parameters(parameters: Dict[str, Any]) -> Dict[str, Any]:
        """Ensure *parameters* contains the required JSON-Schema scaffolding.

        Fills in ``type``, ``properties``, and ``required`` with their
        default values if they are absent, leaving any existing keys intact.

        Args:
            parameters: A tool-parameter dict (possibly partial or empty).

        Returns:
            The same dict, mutated in place, with defaults applied.
        """
        if "type" not in parameters:
            parameters["type"] = "object"
        if "properties" not in parameters:
            parameters["properties"] = {}
        if "required" not in parameters:
            parameters["required"] = []
        return parameters

    @classmethod
    def capabilities_to_tool_descriptors(
        cls, capabilities: Iterable[Any]
    ) -> List[Dict[str, Any]]:
        """Convert canonical Web Capability IR into adapter-neutral tools.

        The returned descriptors intentionally match the older ``jit_tools``
        shape so existing adapter implementations can become thin translators
        without duplicating capability semantics. Only redaction-safe Hydra
        metadata is carried forward.
        """
        descriptors: List[Dict[str, Any]] = []
        for ordinal, capability in enumerate(capabilities or []):
            descriptor = cls._capability_to_tool_descriptor(capability, ordinal)
            if descriptor is not None:
                descriptors.append(descriptor)
        return descriptors

    def _session_tool_descriptors(self, session_id: str) -> List[Dict[str, Any]]:
        """Return tools projected from the session's executable registry."""
        session = self.sdk.kernel.sessions.get(session_id)
        if not session:
            return []
        registry = self._session_registry(session_id, session)
        tools: List[Dict[str, Any]] = []
        for descriptor in registry.list_descriptors():
            tool = self._capability_to_tool_descriptor(descriptor, len(tools))
            if tool is None:
                continue
            entry = registry.resolve_id(descriptor.capability_id)
            execution_meta = binding_execution_metadata(entry.binding)
            public_meta = tool.setdefault("meta", {})
            hydra_meta = public_meta.setdefault("hydra", {})
            for key in ("action", "role", "target_name"):
                value = execution_meta.get(key)
                if value is not None:
                    public_meta[key] = value
                    hydra_meta[key] = value
            tools.append(tool)
        return tools

    def _session_registry(
        self,
        session_id: str,
        session: Dict[str, Any],
    ) -> CapabilityRegistry:
        registry = session.get("capability_registry")
        if isinstance(registry, CapabilityRegistry):
            return registry

        target = str(session.get("target") or "")
        page = getattr(session.get("enclave"), "page", None)
        page_url = getattr(page, "url", None)
        raw_origin = target or (page_url if isinstance(page_url, str) else "")
        parsed = urlparse(raw_origin)
        if parsed.scheme and parsed.hostname:
            port = f":{parsed.port}" if parsed.port is not None else ""
            origin = f"{parsed.scheme}://{parsed.hostname}{port}"
        else:
            origin = "https://legacy.invalid"
        namespace = namespace_from_target(target or origin)
        # Build from the canonical capability descriptors -- never from
        # session["jit_tools"], which is only ever a regenerated projection
        # of a registry (written by HydraSDK._sync_session_capabilities).
        legacy_tools = (
            legacy_tool_from_capability(capability)
            for capability in (session.get("capabilities") or [])
            if isinstance(capability, dict)
        )
        entries = tuple(
            executable_from_legacy_tool(
                tool,
                namespace=namespace,
                origin=origin,
            )
            for tool in legacy_tools
            if isinstance(tool, dict)
        )
        registry = CapabilityRegistry.build(entries)
        runtime = session.get("runtime")
        replace_registry = getattr(runtime, "replace_registry", None)
        if callable(replace_registry):
            replace_registry(registry.public_payload())
        session["capability_registry"] = registry
        return registry

    @classmethod
    def _capability_to_tool_descriptor(
        cls, capability: Any, ordinal: int
    ) -> Dict[str, Any] | None:
        if capability is None:
            return None
        if isinstance(capability, CapabilityDescriptor):
            return {
                "name": capability.name,
                "description": capability.description,
                "parameters": cls._normalize_parameters(
                    dict(thaw_json(capability.input_schema))
                ),
                "output_schema": dict(thaw_json(capability.output_schema) or {}),
                "meta": {"hydra": cls._capability_hydra_meta(capability)},
            }
        name = cls._capability_value(capability, "tool_name")
        if not name:
            name = cls._capability_value(capability, "name")
        name = str(name or f"capability_{ordinal}")
        description = str(
            cls._capability_value(capability, "description") or name
        )
        parameters = cls._normalize_parameters(
            dict(cls._capability_value(capability, "input_schema") or {})
        )
        hydra_meta = cls._capability_hydra_meta(capability)
        return {
            "name": name,
            "description": description,
            "parameters": parameters,
            "output_schema": dict(
                cls._capability_value(capability, "output_schema") or {}
            ),
            "meta": {"hydra": hydra_meta},
        }

    @staticmethod
    def _capability_value(capability: Any, key: str, default: Any = None) -> Any:
        if isinstance(capability, dict):
            return capability.get(key, default)
        return getattr(capability, key, default)

    @classmethod
    def _capability_hydra_meta(cls, capability: Any) -> Dict[str, Any]:
        if isinstance(capability, CapabilityDescriptor):
            return {
                "capability_id": capability.capability_id,
                "capability_name": capability.name,
                "namespace": capability.namespace,
                "source_head": capability.provenance.source_head,
                "source_type": capability.source.value,
                "side_effect": capability.side_effect.value,
                "auth_required": bool(capability.auth_requirements),
                "confidence": capability.confidence,
                "verifier": (
                    thaw_json(capability.verifier)
                    if capability.verifier is not None
                    else {"type": "none", "checks": []}
                ),
                "fallback_chain": list(capability.fallback_ids),
                "redaction_policy": thaw_json(capability.redaction_policy),
                "ir_version": capability.schema_version,
            }
        raw_meta = cls._capability_value(capability, "meta") or {}
        if not isinstance(raw_meta, dict):
            raw_meta = {}
        source_head = (
            raw_meta.get("source_head")
            or cls._capability_value(capability, "source_head")
            or ""
        )
        source_type = (
            cls._capability_value(capability, "source_type")
            or raw_meta.get("source_type")
            or ""
        )
        hydra_meta: Dict[str, Any] = {
            "capability_id": str(cls._capability_value(capability, "id") or ""),
            "capability_name": str(cls._capability_value(capability, "name") or ""),
            "namespace": str(cls._capability_value(capability, "namespace") or ""),
            "source_head": str(source_head),
            "source_type": str(source_type),
            "side_effect": str(cls._capability_value(capability, "side_effect") or ""),
            "auth_required": bool(cls._capability_value(capability, "auth_required")),
            "confidence": cls._safe_float(
                cls._capability_value(capability, "confidence")
            ),
            "verifier": cls._safe_verifier(
                cls._capability_value(capability, "verifier")
            ),
            "fallback_chain": [
                str(item)
                for item in (cls._capability_value(capability, "fallback_chain") or [])
            ],
            "redaction_policy": cls._safe_redaction_policy(
                cls._capability_value(capability, "redaction_policy")
            ),
            "ir_version": str(cls._capability_value(capability, "ir_version") or ""),
        }
        action = raw_meta.get("action")
        if action:
            hydra_meta["action"] = str(action)
        role = raw_meta.get("role")
        if role:
            hydra_meta["role"] = str(role)
        target_name = raw_meta.get("target_name")
        if target_name:
            hydra_meta["target_name"] = str(target_name)
        identity = raw_meta.get("identity")
        if isinstance(identity, dict):
            hydra_meta["identity"] = cls._safe_identity(identity)
        if raw_meta.get("url"):
            raw_url = str(raw_meta.get("url") or "")
            hydra_meta["url_hash"] = hashlib.sha256(
                raw_url.encode("utf-8")
            ).hexdigest()
            hydra_meta["url_length"] = len(raw_url)
        return hydra_meta

    @staticmethod
    def _safe_float(value: Any) -> float:
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _safe_verifier(cls, verifier: Any) -> Dict[str, Any]:
        if isinstance(verifier, dict):
            checks = verifier.get("checks", [])
            return {
                "type": str(verifier.get("type") or "none"),
                "checks": [str(check) for check in checks if check is not None],
            }
        verifier_type = getattr(verifier, "type", "none")
        checks = getattr(verifier, "checks", [])
        return {
            "type": str(verifier_type or "none"),
            "checks": [str(check) for check in checks if check is not None],
        }

    @staticmethod
    def _safe_redaction_policy(policy: Any) -> Dict[str, Any]:
        if not isinstance(policy, dict):
            return {}
        safe: Dict[str, Any] = {}
        for key in ("sensitive_input_fields", "redact_result_keys"):
            values = policy.get(key)
            if isinstance(values, list):
                safe[key] = [str(value) for value in values if value is not None]
        return safe

    @staticmethod
    def _safe_identity(identity: Dict[str, Any]) -> Dict[str, Any]:
        safe: Dict[str, Any] = {}
        for key, value in identity.items():
            lowered = str(key).lower()
            if any(
                marker in lowered
                for marker in ("hash", "fingerprint", "id", "source_type")
            ):
                safe[str(key)] = value
        return safe

    def _resolve_tool(
        self, session_id: str, tool_name: str
    ) -> Tuple[Any, Dict[str, Any]]:
        """Look up *tool_name* in the JIT tool list for *session_id*.

        Args:
            session_id: Active session identifier.
            tool_name: The ``name`` key of the desired JIT tool.

        Returns:
            A ``(page, meta)`` tuple where *page* is the live Playwright
            page from the session enclave and *meta* is the tool's metadata
            dict.

        Raises:
            KeyError: If *session_id* does not exist, or *tool_name* is not
                present in the session's JIT tool list.
        """
        session, entry = self._resolve_entry(session_id, tool_name)
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None)
        meta = binding_execution_metadata(entry.binding)
        meta["capability_id"] = entry.descriptor.capability_id
        meta["semantic_fingerprint"] = entry.descriptor.semantic_fingerprint
        meta["side_effect"] = entry.descriptor.side_effect.value
        return page, meta

    def _resolve_entry(self, session_id: str, tool_name: str) -> Tuple[Dict[str, Any], Any]:
        """Resolve one executable registry entry for an active session."""
        session = self.sdk.kernel.sessions.get(session_id)
        if session is None:
            raise KeyError(f"Session '{session_id}' not found.")
        registry = self._session_registry(session_id, session)
        try:
            return session, registry.resolve(tool_name)
        except KeyError as exc:
            raise KeyError(
                f"Tool '{tool_name}' not found in session '{session_id}'."
            ) from exc

    async def _execute_and_refresh(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Resolve *tool_name*, execute it, and refresh schemas when needed.

        After a successful ``click``, ``type``, or ``id_click`` action the
        page DOM changes; this method calls
        :meth:`~hydra_aci.sdk.HydraSDK.refresh_schemas` to keep the JIT tool
        list current.

        Args:
            session_id: Active session identifier.
            tool_name: Name of the JIT tool to execute.
            arguments: Keyword arguments forwarded to the action executor.

        Returns:
            The result dict produced by
            :class:`~hydra_aci.action_executor.ActionExecutor`.  On tool
            resolution failure a canonical error dict is returned instead
            (``{"success": False, "error": "..."}``) — no exception is
            raised.
        """
        try:
            session, entry = self._resolve_entry(session_id, tool_name)
        except KeyError as exc:
            return self.error(str(exc))

        execute_registry_entry = getattr(self.sdk, "_execute_registry_entry", None)
        if inspect.iscoroutinefunction(execute_registry_entry):
            result = await execute_registry_entry(
                session_id,
                session,
                entry,
                arguments,
            )
            return result

        page, meta = self._resolve_tool(session_id, tool_name)
        result = await self.executor.execute(
            page, meta, arguments, session_id
        )

        if result.get("success") and meta.get("action") in _REFRESH_ACTIONS:
            await self.sdk.refresh_schemas(session_id)

        return result

    @staticmethod
    def error(msg: str) -> Dict[str, Any]:
        """Return a canonical Hydra error response dict.

        Args:
            msg: Human-readable error description.

        Returns:
            ``{"success": False, "error": msg}``
        """
        return {"success": False, "error": msg}
