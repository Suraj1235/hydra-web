"""Small, transport-neutral helpers for MCP tool contracts and results."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Mapping

from .structured_logging import redact_secrets


GENERIC_OBJECT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": True,
}


_STATIC_POLICY: dict[str, tuple[str, bool]] = {
    "navigate": ("unknown", True),
    "hydra_execute": ("destructive", True),
    "hydra_mount": ("read_only", True),
    "hydra_probe": ("read_only", True),
    "hydra_refresh": ("read_only", True),
    "hydra_call_tool": ("destructive", True),
    "hydra_inspect_session": ("read_only", False),
    "hydra_memory": ("destructive", False),
    "hydra_compile": ("read_only", True),
    "hydra_search_tools": ("read_only", False),
    "hydra_import_mcp": ("idempotent_write", True),
    "hydra_auth_connect": ("authentication", True),
    "hydra_approve": ("destructive", True),
    "hydra_run": ("destructive", True),
    "hydra_open_preview": ("read_only", False),
    "hydra_preview_status": ("read_only", False),
    "hydra_close_preview": ("idempotent_write", False),
}


def annotations_for_side_effect(
    side_effect: str | None,
    *,
    open_world: bool = True,
) -> dict[str, bool]:
    """Translate Hydra's closed side-effect vocabulary into MCP hints."""
    effect = str(side_effect or "unknown").strip().lower()
    read_only = effect in {"read", "read_only"}
    idempotent = read_only or effect == "idempotent_write"
    destructive = effect in {"destructive", "financial"}
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": bool(open_world),
    }


def enrich_static_tool(tool: Mapping[str, Any]) -> dict[str, Any]:
    """Return a bootstrap tool with complete MCP metadata."""
    enriched = deepcopy(dict(tool))
    name = str(enriched.get("name") or "")
    effect, open_world = _STATIC_POLICY.get(name, ("unknown", True))
    enriched.setdefault("title", _title(name))
    enriched.setdefault("outputSchema", deepcopy(GENERIC_OBJECT_SCHEMA))
    enriched["annotations"] = annotations_for_side_effect(
        effect,
        open_world=open_world,
    )
    return enriched


def enrich_dynamic_tool(
    tool: Mapping[str, Any],
    *,
    side_effect: str | None,
    output_schema: Mapping[str, Any] | None,
    open_world: bool,
) -> dict[str, Any]:
    """Return a generated capability tool with canonical MCP metadata."""
    enriched = deepcopy(dict(tool))
    name = str(enriched.get("name") or "")
    enriched.setdefault("title", _title(name))
    enriched["outputSchema"] = deepcopy(
        dict(output_schema) if output_schema else GENERIC_OBJECT_SCHEMA
    )
    enriched["annotations"] = annotations_for_side_effect(
        side_effect,
        open_world=open_world,
    )
    return enriched


def normalize_tool_result(result: Any) -> dict[str, Any]:
    """Return an MCP CallToolResult with legacy text and structured content."""
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        component_meta = deepcopy(result.get("_meta"))
        normalized = deepcopy(result)
        normalized.pop("_meta", None)
        normalized.setdefault("isError", False)
        if "structuredContent" not in normalized:
            normalized["structuredContent"] = _structured_from_content(
                normalized["content"],
                is_error=bool(normalized["isError"]),
            )
        safe = redact_secrets(normalized)
        if component_meta is not None:
            safe["_meta"] = component_meta
        return safe

    safe = redact_secrets(result)
    structured = safe if isinstance(safe, dict) else {"value": safe}
    is_error = bool(isinstance(structured, dict) and structured.get("isError"))
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(safe, default=str),
            }
        ],
        "structuredContent": structured,
        "isError": is_error,
    }


def error_tool_result(message: str) -> dict[str, Any]:
    """Create a redacted MCP error result with a stable structured envelope."""
    safe_message = str(redact_secrets(message))
    return {
        "content": [{"type": "text", "text": f"Error: {safe_message}"}],
        "structuredContent": {
            "ok": False,
            "error": {"message": safe_message},
        },
        "isError": True,
    }


def _structured_from_content(content: list[Any], *, is_error: bool) -> dict[str, Any]:
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        text = item.get("text")
        if not isinstance(text, str):
            continue
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, list):
            return {"items": payload}
    if is_error:
        text = next(
            (
                str(item.get("text"))
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ),
            "Tool call failed",
        )
        return {"ok": False, "error": {"message": text.removeprefix("Error: ").strip()}}
    return {"ok": True}


def _title(name: str) -> str:
    words = name.replace("hydra_", "").replace("_", " ").strip()
    return f"Hydra {words.title()}" if words else "Hydra Tool"
