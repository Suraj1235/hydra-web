"""LangChain adapter for the Hydra ACI framework.

Exposes two public helpers:

- :func:`get_langchain_tools`: returns the static ``HydraExecuteTool``
  (a ``BaseTool`` subclass) that runs an arbitrary goal on any site.
- :func:`get_dynamic_tools`: returns per-page JIT tools as
  ``StructuredTool`` instances with both sync (``_run``) and async
  (``_arun``) implementations.

The optional-dependency guard keeps ``LANGCHAIN_AVAILABLE`` as a module-level
boolean; class definitions that require ``langchain-core`` and ``pydantic``
live inside the ``if LANGCHAIN_AVAILABLE:`` block.

Async / event-loop handling
---------------------------
LangChain's sync ``_run`` is invoked from user code that may already be
inside a running event loop (FastAPI, Jupyter, pytest-asyncio, etc.).  The
robust pattern used here is:

1. Try ``asyncio.get_running_loop()``.
2. If a loop is already running, dispatch the coroutine to a dedicated
   thread (with its own fresh ``asyncio.run`` event loop) via
   ``concurrent.futures.ThreadPoolExecutor``.  This avoids both the
   "event loop is closed" crash and the ``RuntimeError: This event loop is
   already running`` crash.
3. If no loop is running, call ``asyncio.run`` directly.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Any, List, Optional

from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.langchain")

try:
    from langchain_core.tools import BaseTool, StructuredTool
    from pydantic import BaseModel, Field

    LANGCHAIN_AVAILABLE = True
except ImportError:
    LANGCHAIN_AVAILABLE = False
    BaseTool = object  # type: ignore[assignment,misc]
    BaseModel = object  # type: ignore[assignment,misc]
    StructuredTool = None  # type: ignore[assignment,misc]

    def tool(*args: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
        def wrapper(f: Any) -> Any:
            return f

        return wrapper


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _run_coroutine_sync(coro: Any) -> Any:
    """Run *coro* synchronously regardless of the current event-loop state.

    Safe to call from within a running event loop (e.g. FastAPI, Jupyter,
    or ``pytest-asyncio``).  In that case the coroutine is dispatched to a
    worker thread with its own fresh event loop.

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


def _schema_to_pydantic(tool_meta: dict) -> "type[BaseModel]":
    """Build a Pydantic model class from a JIT tool's JSON-Schema parameters.

    Args:
        tool_meta: A JIT tool dict containing a ``parameters`` key with
            ``properties`` and ``required`` sub-keys.

    Returns:
        A dynamically-created :class:`pydantic.BaseModel` subclass.
    """
    from pydantic import Field as _Field
    from pydantic import create_model as _create_model

    fields: dict = {}
    params = tool_meta.get("parameters", {})
    props = params.get("properties", {})
    required = params.get("required", [])

    for name, prop in props.items():
        prop_type: type = str
        if prop.get("type") == "integer":
            prop_type = int
        elif prop.get("type") == "boolean":
            prop_type = bool

        default = ... if name in required else None
        desc = prop.get("description", "")
        fields[name] = (prop_type, _Field(default=default, description=desc))

    return _create_model(f"DynamicModel_{tool_meta['name']}", **fields)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_langchain_tools(sdk: Optional[Any] = None) -> List[Any]:
    """Return a list containing the static :class:`HydraExecuteTool`.

    Args:
        sdk: An optional :class:`~hydra_aci.sdk.HydraSDK` instance.  When
            ``None`` a new SDK instance is created on first use.

    Returns:
        A single-element list ``[HydraExecuteTool(sdk=sdk)]``.

    Raises:
        ImportError: If ``langchain-core`` is not installed.
    """
    if not LANGCHAIN_AVAILABLE:
        raise ImportError(
            "langchain-core is not installed. "
            "Please install it to use LangChain adapters."
        )
    return [HydraExecuteTool(sdk=sdk)]  # type: ignore[name-defined]


def get_dynamic_tools(session_id: str, sdk: Any) -> List[Any]:
    """Return dynamically-generated LangChain tools for the current page.

    Each tool corresponds to one JIT tool in the session, with both a sync
    ``_run`` and an async ``_arun`` implementation.  ``_run`` uses
    :func:`_run_coroutine_sync` so it is safe to call from a running loop.

    Args:
        session_id: Active session identifier.
        sdk: A :class:`~hydra_aci.sdk.HydraSDK` instance.

    Returns:
        A list of :class:`langchain_core.tools.StructuredTool` instances.

    Raises:
        ImportError: If ``langchain-core`` is not installed.
        ValueError: If *session_id* is not found in the SDK.
    """
    if not LANGCHAIN_AVAILABLE:
        raise ImportError(
            "langchain-core is not installed. "
            "Please install it to use LangChain adapters."
        )

    session = sdk.kernel.sessions.get(session_id)
    if not session:
        raise ValueError(f"Session {session_id} not found")

    adapter = BaseAdapter(sdk)
    registry_tools = adapter._session_tool_descriptors(session_id)

    tools: List[Any] = []
    for meta in registry_tools:
        schema_model = _schema_to_pydantic(meta)

        def _make_arun(captured_meta: dict) -> Any:
            async def _arun(**kwargs: Any) -> str:
                res = await sdk.call_tool(
                    session_id,
                    captured_meta["name"],
                    kwargs,
                )
                return str(res)

            return _arun

        def _make_run(captured_meta: dict) -> Any:
            def _run(**kwargs: Any) -> Any:
                coro = sdk.call_tool(
                    session_id,
                    captured_meta["name"],
                    kwargs,
                )
                return _run_coroutine_sync(coro)

            return _run

        structured_tool = StructuredTool(
            name=meta["name"],
            description=meta["description"],
            args_schema=schema_model,
            func=_make_run(meta),
            coroutine=_make_arun(meta),
        )
        tools.append(structured_tool)

    return tools


def from_capabilities(capabilities: List[Any]) -> List[dict]:
    """Return dependency-light LangChain tool specs from Hydra capabilities.

    Native ``StructuredTool`` construction remains in :func:`get_dynamic_tools`
    because it requires ``langchain-core``. This function gives harness setup
    code and tests a zero-optional-dependency way to inspect the same canonical
    capability surface.
    """
    return BaseAdapter.capabilities_to_tool_descriptors(capabilities)


# ---------------------------------------------------------------------------
# Static tool class — only defined when langchain-core is available
# ---------------------------------------------------------------------------

if LANGCHAIN_AVAILABLE:

    class HydraExecuteInput(BaseModel):  # type: ignore[valid-type]
        target: str = Field(  # type: ignore[call-arg]
            description="The URL or domain of the website to interact with"
        )
        goal: str = Field(  # type: ignore[call-arg]
            description="The natural language goal to accomplish on the site"
        )
        mode: str = Field(  # type: ignore[call-arg]
            default="stealth",
            description="Execution mode: stealth or fast",
        )

    class HydraExecuteTool(BaseTool):  # type: ignore[valid-type]
        """LangChain ``BaseTool`` that runs a natural-language goal on any site.

        Both sync (``_run``) and async (``_arun``) paths are provided.
        ``_run`` uses :func:`_run_coroutine_sync` so it does not crash when
        called from within a running event loop.
        """

        name: str = "hydra_execute"
        description: str = (
            "Autonomously executes a goal on any website using Project Hydra."
        )
        args_schema: type[BaseModel] = HydraExecuteInput  # type: ignore[valid-type]
        sdk: Any = None

        def __init__(self, sdk: Optional[Any] = None, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            if sdk is None:
                from hydra_aci.sdk import HydraSDK

                sdk = HydraSDK()
            self.sdk = sdk

        def _run(
            self, target: str, goal: str, mode: str = "stealth"
        ) -> str:
            """Synchronous execution wrapper — safe inside a running loop.

            Uses :func:`_run_coroutine_sync` to avoid crashing when called
            from an async context (FastAPI, Jupyter, pytest-asyncio, etc.).

            Args:
                target: The URL or domain to navigate to.
                goal: The natural-language goal to accomplish.
                mode: Execution mode (``"stealth"`` or ``"fast"``).

            Returns:
                A human-readable summary string containing the trace ID.
            """
            coro = self.sdk.execute(target=target, goal=goal, mode=mode)
            result = _run_coroutine_sync(coro)
            return f"Execution completed. Trace: {result.get('trace')}"

        async def _arun(
            self, target: str, goal: str, mode: str = "stealth"
        ) -> str:
            """Asynchronous execution path.

            Args:
                target: The URL or domain to navigate to.
                goal: The natural-language goal to accomplish.
                mode: Execution mode (``"stealth"`` or ``"fast"``).

            Returns:
                A human-readable summary string containing the trace ID.
            """
            result = await self.sdk.execute(
                target=target, goal=goal, mode=mode
            )
            return f"Execution completed. Trace: {result.get('trace')}"
