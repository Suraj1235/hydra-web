"""CrewAI adapter for the Hydra ACI framework.

Provides two integration modes:

1. Dynamic mode (``format_tools`` + ``execute_action``): returns JSON-schema
   dicts compatible with CrewAI's tool registration API.
2. Native mode (``create_crewai_tools``): returns real ``CrewAIBaseTool``
   *subclass* instances whose ``_run`` method is properly bound to this
   adapter's execution path, without any monkeypatching.

Optional dependency guard: the module-level ``CREWAI_AVAILABLE`` flag is set
to ``True`` only when ``crewai`` and ``pydantic`` are importable.  All code
that requires those packages lives behind that flag or in
``create_crewai_tools`` which raises ``ImportError`` explicitly.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any, Dict, Iterable, List, Optional

from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.crewai")

try:
    from crewai.tools import BaseTool as CrewAIBaseTool
    from pydantic import BaseModel, Field

    CREWAI_AVAILABLE = True
except ImportError:
    CREWAI_AVAILABLE = False
    CrewAIBaseTool = object  # type: ignore[assignment,misc]
    BaseModel = object  # type: ignore[assignment,misc]


def _run_coroutine_sync(coro: Any) -> Any:
    """Run *coro* synchronously, regardless of whether a loop is already running.

    If called from within a running event loop (e.g. inside FastAPI, Jupyter,
    or an async test), the coroutine is dispatched to a *fresh* event loop
    running in a dedicated thread so that the current loop is not blocked.
    If no loop is running, :func:`asyncio.run` is used directly.

    Args:
        coro: An awaitable (coroutine object) to run to completion.

    Returns:
        The return value of the awaitable.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        # We are inside a running loop — use a worker thread with its own loop.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(asyncio.run, coro)
            return future.result()
    else:
        return asyncio.run(coro)


class CrewAIToolAdapter(BaseAdapter):
    """Adapter for CrewAI framework integration.

    Provides two modes:

    1. Dynamic mode: ``format_tools()`` + ``execute_action()`` for per-page
       JIT tools.
    2. Native mode: ``create_crewai_tools()`` returns actual CrewAI
       ``BaseTool`` *subclass* instances that can be assigned directly to
       CrewAI agents.

    Usage (dynamic)::

        adapter = CrewAIToolAdapter(sdk)
        tools = adapter.format_tools(session_id)
        result = await adapter.execute_action(session_id, "click_login", {})

    Usage (native)::

        tools = adapter.create_crewai_tools(session_id)
        agent = Agent(role="browser", tools=tools)
    """

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Return session JIT tools as CrewAI-compatible tool-schema dicts.

        Useful for dynamic tool registration when you need to iterate tools
        before creating ``CrewAIBaseTool`` instances.

        Args:
            session_id: Active session identifier.

        Returns:
            A list of dicts with ``name``, ``description``, ``parameters``,
            and ``meta`` keys.  Returns an empty list if the session is not
            found or has no JIT tools.
        """
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as CrewAI tool specs."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as CrewAI tool specs."""
        crewai_tools: List[Dict[str, Any]] = []
        for tool in descriptors:
            parameters = dict(tool.get("parameters", {}))
            self._normalize_parameters(parameters)
            crewai_tools.append(
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": parameters,
                    "meta": tool.get("meta", {}),
                }
            )
        return crewai_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Return the static ``hydra_execute`` tool descriptor for CrewAI.

        Returns:
            A dict describing the generic Hydra executor tool.
        """
        return {
            "name": "hydra_execute",
            "description": self.HYDRA_EXECUTE_DESCRIPTION,
            "parameters": self._normalize_parameters(
                {
                    "properties": {
                        "target": {"type": "string", "description": "Target URL"},
                        "goal": {
                            "type": "string",
                            "description": "Natural-language goal",
                        },
                        "mode": {
                            "type": "string",
                            "description": "Execution mode (stealth|fast)",
                        },
                    },
                    "required": ["target", "goal"],
                }
            ),
        }

    def create_crewai_tools(self, session_id: str) -> List[Any]:
        """Create native CrewAI ``BaseTool`` subclass instances for each JIT tool.

        Each returned object is a proper subclass (not a monkeypatched instance)
        whose ``_run`` method delegates execution to
        :meth:`~BaseAdapter._execute_and_refresh` via a robust sync wrapper
        that handles both running and non-running event loop contexts.

        Args:
            session_id: Active session identifier.

        Returns:
            A list of :class:`CrewAIBaseTool` subclass instances.

        Raises:
            ImportError: If ``crewai`` is not installed.
            ValueError: If *session_id* does not correspond to an active session.
        """
        if not CREWAI_AVAILABLE:
            raise ImportError(
                "crewai is required. Install with: pip install crewai"
            )

        session = self.sdk.kernel.sessions.get(session_id)
        if not session:
            raise ValueError(f"Session {session_id} not found")

        registry_tools = self._session_tool_descriptors(session_id)
        tools: List[Any] = []

        for tool_meta in registry_tools:
            tool_meta.get("meta", {})
            props = tool_meta.get("parameters", {}).get("properties", {})
            required = tool_meta.get("parameters", {}).get("required", [])

            # Build a Pydantic args model for the tool when it has parameters.
            field_definitions: Dict[str, Any] = {}
            for param_name, param_schema in props.items():
                param_type: type = str
                if param_schema.get("type") == "integer":
                    param_type = int
                elif param_schema.get("type") == "boolean":
                    param_type = bool

                default = ... if param_name in required else None
                desc = param_schema.get("description", "")
                field_definitions[param_name] = (
                    param_type,
                    Field(default=default, description=desc),
                )

            model_name = f"HydraTool_{tool_meta['name']}"[:64]
            args_model: Optional[type] = (
                type(model_name, (BaseModel,), field_definitions)
                if field_definitions
                else None
            )

            # Build a proper subclass (not a monkeypatched object) whose
            # _run is bound at class-definition time to this adapter instance
            # and the captured tool metadata.
            _adapter = self
            _captured_session = session_id
            _captured_tool_name = tool_meta["name"]

            # We need to reference these inside the class body, so we close
            # over them via a factory to avoid the late-binding pitfall.
            tool_instance = _make_crewai_tool(
                adapter=_adapter,
                session_id=_captured_session,
                tool_name=_captured_tool_name,
                tool_description=tool_meta["description"],
                args_model=args_model,
            )
            tools.append(tool_instance)

        return tools

    async def execute_action(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Bridge CrewAI tool calls to Hydra's ActionExecutor.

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
# Factory helper — creates a proper BaseTool subclass (not a monkeypatch)
# ---------------------------------------------------------------------------


def _make_crewai_tool(
    *,
    adapter: CrewAIToolAdapter,
    session_id: str,
    tool_name: str,
    tool_description: str,
    args_model: Optional[type],
) -> Any:
    """Return a ``CrewAIBaseTool`` *subclass* instance for one JIT tool.

    The ``_run`` method is properly defined on the subclass (not
    monkeypatched onto an instance) and uses :func:`_run_coroutine_sync` so
    that it works correctly whether or not a running event loop is present.

    Args:
        adapter: The owning :class:`CrewAIToolAdapter`.
        session_id: Active session identifier captured for this tool.
        tool_name: The tool's canonical name.
        tool_description: Human-readable description for the LLM.
        args_model: Optional Pydantic ``BaseModel`` class for parameter
            validation.  Pass ``None`` if the tool takes no parameters.

    Returns:
        An instance of a dynamically-generated ``CrewAIBaseTool`` subclass.
    """
    # Capture references for the closure inside _run.
    _adapter = adapter
    _session_id = session_id
    _tool_name = tool_name

    class_attrs: Dict[str, Any] = {}
    if args_model is not None:
        class_attrs["args_schema"] = args_model

    def _run(self_tool: Any, **kwargs: Any) -> str:  # noqa: N803 (self naming)
        coro = _adapter._execute_and_refresh(_session_id, _tool_name, kwargs)
        result = _run_coroutine_sync(coro)
        return str(result)

    class_attrs["_run"] = _run

    # Dynamically build a proper subclass so CrewAI's internal validation
    # sees a real method rather than a patched attribute.
    subclass = type(
        f"HydraCrewAITool_{tool_name}",
        (CrewAIBaseTool,),
        class_attrs,
    )

    instance = subclass(
        name=tool_name,
        description=tool_description,
    )
    return instance
