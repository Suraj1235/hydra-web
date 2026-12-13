"""AutoGen adapter for the Hydra ACI framework.

Provides three integration modes:

1. ``format_tools()``: Returns OpenAI-compatible tool-schema dicts suitable
   for AutoGen's LLM tool-use API (``{"type": "function", "function": {...}}``
   with a proper JSON Schema ``parameters`` block).
2. ``create_functions()``: Returns async callables that can be registered with
   AutoGen's ``ConversableAgent`` via ``register_for_execution()``.
3. ``execute_action()``: Direct async execution bridge.

All execution is routed through :class:`~hydra_aci.adapters.base.BaseAdapter`
helpers so that JIT tool resolution, schema refreshing, and canonical error
shapes are handled uniformly.

**AutoGen tool registration pattern** — AutoGen's ``ConversableAgent``
consumes tools in one of two ways:

- Pass the raw OpenAI-compatible schema list to the underlying ``llm_config``
  (``tools`` key), or
- Use ``register_for_llm()`` as a *decorator* on a type-annotated Python
  callable (not on a raw dict).  ``create_functions()`` returns callables
  suitable for this pattern.

Example using ``create_functions`` with ``register_for_execution``::

    adapter = AutoGenAdapter(sdk)
    functions = adapter.create_functions(session_id)
    for func in functions:
        agent.register_for_execution()(func)

Example passing raw schemas via llm_config::

    adapter = AutoGenAdapter(sdk)
    tools = adapter.format_tools(session_id)   # OpenAI-compatible list
    # tools can be passed directly as the "tools" key in llm_config
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Iterable, List

from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.autogen")


class AutoGenAdapter(BaseAdapter):
    """Adapter for Microsoft AutoGen framework integration.

    Inherits shared plumbing from :class:`~hydra_aci.adapters.base.BaseAdapter`:
    tool resolution, action execution with schema refresh, and canonical error
    shaping.
    """

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Return session JIT tools as OpenAI-compatible tool-schema dicts.

        Each entry is a standard OpenAI function-calling envelope::

            {
                "type": "function",
                "function": {
                    "name": "<tool_name>",
                    "description": "<description>",
                    "parameters": {          # JSON Schema object
                        "type": "object",
                        "properties": { ... },
                        "required": [ ... ]
                    }
                },
                "execution_hint": { ... }    # Hydra action-type metadata
            }

        The ``parameters`` block is a proper JSON Schema object (not a flat
        list of ``{name, type, description, required}`` dicts), so it can be
        passed directly to any OpenAI-compatible LLM backend, including
        AutoGen's built-in ``ConversableAgent`` with an OpenAI model.

        The optional ``execution_hint`` key is AutoGen-specific metadata;
        callers that pass the schema list directly to ``llm_config`` can
        ignore it — LLMs will not see extra keys outside the ``function``
        envelope.

        Args:
            session_id: Active session identifier.

        Returns:
            A list of OpenAI-compatible tool-schema dicts.  Returns an empty
            list if the session is not found or has no JIT tools.
        """
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as AutoGen tool schemas."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as AutoGen tool schemas."""
        autogen_tools: List[Dict[str, Any]] = []
        for tool in descriptors:
            # Build a properly normalised JSON Schema parameters block —
            # identical to what OpenAIAdapter emits so that the schema is
            # consumable by any OpenAI-compatible backend AutoGen sits on top of.
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))

            tool_meta = tool.get("meta", {})
            hydra_meta = tool_meta.get("hydra", {})
            autogen_tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": parameters,
                    },
                    # execution_hint is AutoGen-internal metadata; not part of
                    # the JSON Schema and invisible to the underlying LLM.
                    "execution_hint": {
                        "action": tool_meta.get("action", ""),
                        "role": tool_meta.get("role", ""),
                        "mutates_dom": tool_meta.get("action", "")
                        in ("click", "type", "id_click"),
                        "capability_id": hydra_meta.get("capability_id", ""),
                        "source_head": hydra_meta.get("source_head", tool_meta.get("source_head", "")),
                        "source_type": hydra_meta.get("source_type", tool_meta.get("source_type", "")),
                    },
                }
            )
        return autogen_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Return the static ``hydra_execute`` tool descriptor for AutoGen.

        Returns an OpenAI-compatible tool-schema dict (same envelope as
        ``format_tools``) so this can be combined with the JIT tool list and
        passed directly to ``llm_config["tools"]`` without further massaging.

        Returns:
            A dict describing the generic Hydra executor tool.
        """
        return {
            "type": "function",
            "function": {
                "name": "hydra_execute",
                "description": self.HYDRA_EXECUTE_DESCRIPTION,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "Target URL",
                        },
                        "goal": {
                            "type": "string",
                            "description": "Natural-language goal to accomplish",
                        },
                        "mode": {
                            "type": "string",
                            "description": "Execution mode (stealth|fast)",
                        },
                    },
                    "required": ["target", "goal"],
                },
            },
        }

    def create_functions(self, session_id: str) -> List[Callable]:
        """Create async callables for each JIT tool.

        Each function has proper type annotations and a docstring compatible
        with AutoGen's ``register_for_execution()`` pattern.  Execution is
        routed through :meth:`~BaseAdapter._execute_and_refresh` so that
        schema refreshes happen automatically after mutating actions.

        Args:
            session_id: Active session identifier.

        Returns:
            A list of async callables, one per JIT tool.  Returns an empty
            list if the session is not found or has no JIT tools.
        """
        session = self.sdk.kernel.sessions.get(session_id)
        if not session:
            return []

        functions: List[Callable] = []
        for tool in self._session_tool_descriptors(session_id):
            params = tool.get("parameters", {})
            properties = params.get("properties", {})
            param_names = list(properties.keys())

            func = _make_autogen_func(
                adapter=self,
                session_id=session_id,
                tool_name=tool["name"],
                tool_description=tool["description"],
                param_names=param_names,
            )
            functions.append(func)

        return functions

    async def execute_action(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Bridge AutoGen function calls to Hydra's ActionExecutor.

        Handles the special ``hydra_execute`` tool and all JIT tools via
        :meth:`~BaseAdapter._execute_and_refresh`.

        Args:
            session_id: Active session identifier.
            tool_name: Name of the tool to invoke.
            arguments: Keyword arguments to forward to the executor.

        Returns:
            A result dict.  On failure returns the canonical error shape
            ``{"success": False, "error": "..."}``.
        """
        if tool_name == "hydra_execute":
            return await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth"),
            )

        return await self._execute_and_refresh(session_id, tool_name, arguments)


# ---------------------------------------------------------------------------
# Factory helper — avoids the late-binding closure trap in create_functions
# ---------------------------------------------------------------------------


def _make_autogen_func(
    *,
    adapter: AutoGenAdapter,
    session_id: str,
    tool_name: str,
    tool_description: str,
    param_names: List[str],
) -> Callable:
    """Return an async callable bound to *adapter* for one JIT tool.

    Using a factory function prevents the late-binding closure bug that would
    occur if the inner ``async def`` captured loop variables directly.

    Args:
        adapter: The owning :class:`AutoGenAdapter`.
        session_id: Active session identifier captured for this tool.
        tool_name: The tool's canonical name.
        tool_description: Human-readable description used as ``__doc__``.
        param_names: Ordered list of parameter names (used for annotations).

    Returns:
        An async callable suitable for AutoGen's ``register_for_execution()``.
    """
    _adapter = adapter
    _session_id = session_id
    _tool_name = tool_name

    async def _autogen_tool(**kwargs: Any) -> Any:
        return await _adapter._execute_and_refresh(_session_id, _tool_name, kwargs)

    _autogen_tool.__name__ = tool_name
    _autogen_tool.__doc__ = tool_description
    for pname in param_names:
        if pname not in _autogen_tool.__annotations__:
            _autogen_tool.__annotations__[pname] = str

    return _autogen_tool
