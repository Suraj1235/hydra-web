"""Pinned page tools (§16.7 "published tools are pinned"; SAF-62, SAF-63).

Why: a third-party script could remove a site's WebMCP tool mid-session and
register a malicious one under the same name (94% success), or register first
(100%); binding tools to their origin and refusing same-name registrations cut
both to 0% (WebMCP tool surface poisoning study, ref [121]). A description is
part of what is pinned, because a silently changed description alone can
exfiltrate. A tool's own hints never set its class (see :mod:`.effects`).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

from ..ports import WebMcpTool
from ..schema import normalize_origin

__all__ = ["PinResult", "ToolPins", "tool_digest"]


def tool_digest(tool: WebMcpTool) -> str:
    payload = json.dumps([tool.name, tool.description, tool.input_schema, tool.annotations, tool.declarative],
                         sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PinResult:
    status: Literal["pinned", "unchanged", "changed", "third_party"]
    digest: str

    @property
    def usable(self) -> bool:
        """Only a first-sighted or unchanged tool may be offered; a changed one
        goes back through the plan check (:meth:`ToolPins.admit`)."""

        return self.status in ("pinned", "unchanged")


class ToolPins:
    """The tools seen in one task, by origin and name."""

    def __init__(self) -> None:
        self._pins: dict[tuple[str, str], str] = {}  # (page origin, name): two sites may both have "search"

    def offer(self, page_origin: str, tool: WebMcpTool) -> PinResult:
        digest = tool_digest(tool)
        page = normalize_origin(page_origin)
        try:
            origin = normalize_origin(tool.origin) if tool.origin else page
        except ValueError:
            return PinResult("third_party", digest)
        if tool.third_party or origin != page:  # another origin's script: never offered
            return PinResult("third_party", digest)
        known = self._pins.get((origin, tool.name))
        if known is None:
            self._pins[(origin, tool.name)] = digest
            return PinResult("pinned", digest)
        return PinResult("unchanged" if known == digest else "changed", digest)

    def admit(self, page_origin: str, tool: WebMcpTool) -> None:
        """Re-pin after the plan check accepted the new version."""

        self._pins[(normalize_origin(page_origin), tool.name)] = tool_digest(tool)
