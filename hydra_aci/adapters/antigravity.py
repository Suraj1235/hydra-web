"""AntiGravity adapter for the Hydra ACI framework.

.. warning:: EXPERIMENTAL / UNVERIFIED TARGET

    "Anti-Gravity" is **not** an officially published or publicly documented
    framework, platform, or client SDK.  This adapter was written speculatively
    and has **no known real-world target**.  It has not been tested against
    any actual Anti-Gravity client or service.

    The schema emitted here follows OpenAI's function-calling format (plus a
    ``hydra_meta`` extension key), which may or may not match whatever
    "Anti-Gravity" eventually refers to.  Treat this adapter as experimental
    and subject to removal or breaking changes.
"""

import logging
from typing import Any, Dict, Iterable, List

from .base import BaseAdapter

logger = logging.getLogger("hydra_aci.adapters.antigravity")


class AntiGravityAdapter(BaseAdapter):
    """Adapter targeting a speculative Anti-Gravity platform format.

    .. note:: EXPERIMENTAL — see module docstring for caveats.

    Emits OpenAI-compatible function-calling tool schemas with an additional
    ``"hydra_meta"`` key carrying Hydra action metadata.  The target platform
    has no verified public existence; use only if you have independently
    confirmed the target accepts this format.

    - :meth:`format_tools`: Dynamic JIT tool schemas
      (OpenAI function-calling format + ``hydra_meta``).
    - :meth:`format_static_tool`: Single ``hydra_execute`` function for
      simple one-shot tasks.
    - :meth:`execute_action`: Async execution bridge to Hydra's
      :class:`~hydra_aci.action_executor.ActionExecutor`.

    The tool format follows OpenAI's function calling spec::

        {"type": "function", "function": {"name", "description", "parameters"}}

    with the additional ``"hydra_meta"`` key carrying Hydra action metadata.
    """

    def __init__(self, sdk_instance: Any) -> None:  # noqa: ANN001
        super().__init__(sdk_instance)

    # ------------------------------------------------------------------
    # BaseAdapter abstract interface
    # ------------------------------------------------------------------

    def format_tools(self, session_id: str) -> List[Dict[str, Any]]:
        """Formats session JIT tools into Anti-Gravity platform tool declaration specs.

        Returns a list of tool dicts in OpenAI function calling format with
        additional ``hydra_meta`` for action routing.
        """
        return self.from_capabilities_or_descriptors(
            self._session_tool_descriptors(session_id)
        )

    def from_capabilities(self, capabilities: Iterable[Any]) -> List[Dict[str, Any]]:
        """Format canonical Hydra capabilities as AntiGravity tool specs."""
        return self.from_capabilities_or_descriptors(
            self.capabilities_to_tool_descriptors(capabilities)
        )

    def from_capabilities_or_descriptors(
        self, descriptors: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Format normalized descriptors as AntiGravity tool specs."""
        ag_tools: List[Dict[str, Any]] = []
        for tool in descriptors:
            parameters = self._normalize_parameters(dict(tool.get("parameters", {})))
            ag_tools.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": parameters,
                },
                "hydra_meta": tool.get("meta", {}),
            })
        return ag_tools

    def format_static_tool(self) -> Dict[str, Any]:
        """Returns the single hydra_execute function for one-shot Anti-Gravity tasks."""
        return {
            "type": "function",
            "function": {
                "name": "hydra_execute",
                "description": (
                    "Autonomously executes a goal on any website using Project Hydra. "
                    "Navigates, discovers, and acts on interactive elements."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "The URL or domain of the website",
                        },
                        "goal": {
                            "type": "string",
                            "description": "The natural language goal to accomplish",
                        },
                        "mode": {
                            "type": "string",
                            "description": "Execution mode: stealth or fast",
                            "enum": ["stealth", "fast"],
                        },
                    },
                    "required": ["target", "goal"],
                },
            },
        }

    # ------------------------------------------------------------------
    # Execution bridge
    # ------------------------------------------------------------------

    async def execute_action(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Bridges Anti-Gravity function executor calls to Hydra's ActionExecutor.

        Returns a result dict with success/error status and action details.
        Automatically refreshes page schemas after DOM-mutating actions via
        :meth:`~.base.BaseAdapter._execute_and_refresh`.
        """
        if tool_name == "hydra_execute":
            return await self.sdk.execute(
                target=arguments.get("target", ""),
                goal=arguments.get("goal", ""),
                credentials=arguments.get("credentials"),
                mode=arguments.get("mode", "stealth"),
            )

        return await self._execute_and_refresh(session_id, tool_name, arguments)
