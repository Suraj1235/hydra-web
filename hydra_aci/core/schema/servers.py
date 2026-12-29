"""Admitted MCP servers and tool pins (§12.1.3, §16.7; SCH-50..55, SAF-62).

Why: nothing a discovered server offers is callable until the person admits it,
and a tool that changes (or appears) after admission is a new tool that stays
withheld until the person sees it. Our definitions; the doc names the pins.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field

from .base import FrozenDict, NonEmpty, SchemaModel, Timestamp, canonical_json, freeze_json, thaw_json
from .bindings import McpServerId


def server_id(artifact: str) -> str:
    """``mcp:<sha256>`` of what is run: the endpoint URL or package@version#integrity."""

    return "mcp:" + hashlib.sha256(artifact.encode("utf-8")).hexdigest()


def tool_pin(origin: str, name: str, input_schema: Any, description: str = "") -> str:
    """Hash of one tool's identity, schema and description, pinned at first sight."""

    payload = [origin, name, thaw_json(freeze_json(input_schema or {})), description]
    return "sha256:" + hashlib.sha256(canonical_json(payload)).hexdigest()


ToolPins = Annotated[dict[str, str], AfterValidator(FrozenDict)]


class AdmittedServer(SchemaModel):
    id: McpServerId
    artifact: NonEmpty  # endpoint URL, or package@version#integrity
    transport: Literal["streamable-http", "stdio"]
    owner: NonEmpty
    tools: ToolPins = Field(default_factory=lambda: FrozenDict())  # name -> tool_pin
    scopes: tuple[str, ...] = ()
    read_only: bool = False
    admitted_at: Timestamp
    revoked: bool = False

    def withheld(self, offered: Mapping[str, str]) -> tuple[str, ...]:
        """Offered tools that are new or changed since admission (all, if revoked)."""

        if self.revoked:
            return tuple(sorted(offered))
        return tuple(sorted(name for name, pin in offered.items() if self.tools.get(name) != pin))
