"""WebMCP: the tools a page DECLARES, consumed as a Head-1 browser-rung probe.

WebMCP (W3C Web Machine Learning CG, Draft Report; Chrome origin trial) lets a
site register callable tools on `document.modelContext`:

    interface ModelContext : EventTarget {
      Promise<undefined> registerTool(ModelContextTool tool, optional options);
      Promise<sequence<RegisteredTool>> getTools(optional options);
      Promise<DOMString> executeTool(RegisteredTool tool, optional object input, optional options);
    };
    dictionary ModelContextTool { required DOMString name; USVString title;
      required DOMString description; object inputSchema;
      required ToolExecuteCallback execute; ToolAnnotations annotations; };
    dictionary ToolAnnotations { boolean readOnlyHint = false; boolean untrustedContentHint = false; };

`getTools` and `executeTool` are designed for in-page agents, so a script run in
the page -- Hydra's browser rung, via `page.evaluate` -- can enumerate a site's
declared tools and invoke them. A declared tool is the site telling an agent
how it wants to be used: it is compiled with `source_type="webmcp"`, trusted as
`declared`, and ranked ABOVE the tools Head 2 infers from the DOM of the same
page, because the author knows their own site.

Discovery is visit-then-introspect, so this is a browser-rung probe, not a
browserless one; a page without `document.modelContext` costs one evaluate and
yields nothing. The JavaScript below is exercised against a real Chromium in
tests (a page that polyfills `document.modelContext` with the spec's shape),
because a stubbed `evaluate` once hid every broken page read in this codebase.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

ACTION = "webmcp_tool"
SOURCE_TYPE = "webmcp"
TOOL_PREFIX = "webmcp_"
#: Bound so a page cannot flood the menu with declared tools.
MAX_DECLARED_TOOLS = 40

JS_WEBMCP_GET_TOOLS = """
async () => {
  const mc = document.modelContext;
  if (!mc || typeof mc.getTools !== 'function') return null;
  const tools = await mc.getTools();
  return (tools || []).map((t) => ({
    name: String(t.name || ''),
    title: t.title ? String(t.title) : '',
    description: String(t.description || ''),
    inputSchema: (t.inputSchema && typeof t.inputSchema === 'object') ? t.inputSchema : null,
    annotations: {
      readOnlyHint: !!(t.annotations && t.annotations.readOnlyHint),
      untrustedContentHint: !!(t.annotations && t.annotations.untrustedContentHint),
    },
  }));
}
"""

JS_WEBMCP_EXECUTE = """
async ([name, input]) => {
  const mc = document.modelContext;
  if (!mc || typeof mc.getTools !== 'function') throw new Error('WebMCP is not available on this page');
  const tools = await mc.getTools();
  const tool = (tools || []).find((t) => t.name === name);
  if (!tool) throw new Error('WebMCP tool not found: ' + name);
  const out = await mc.executeTool(tool, input || {});
  return typeof out === 'string' ? out : JSON.stringify(out);
}
"""


async def probe(page: Any) -> list[dict[str, Any]]:
    """The tools the page declares, or [] -- one evaluate, never an exception."""
    if page is None or not hasattr(page, "evaluate"):
        return []
    try:
        declared = await page.evaluate(JS_WEBMCP_GET_TOOLS)
    except Exception as exc:  # noqa: BLE001 - a probe that raises would cost the mount
        logger.info("webmcp: probe failed (%s); no declared tools", type(exc).__name__)
        return []
    if not isinstance(declared, list):
        return []
    out: list[dict[str, Any]] = []
    for item in declared[:MAX_DECLARED_TOOLS]:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            out.append(item)
    if out:
        logger.info("webmcp: the page declares %d tool(s): %s", len(out), ", ".join(str(t["name"]) for t in out[:8]))
    return out


def _safe_suffix(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_")[:48] or "tool"


def to_tools(declared: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Declared tools as Hydra tool dicts -- the shape Head 2 emits, so the
    registry, the driver menu and the executor need no special case beyond the
    `webmcp_tool` action."""
    tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in declared:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        tool_name = TOOL_PREFIX + _safe_suffix(name)
        if tool_name in seen:
            continue
        seen.add(tool_name)
        schema = item.get("inputSchema")
        if not isinstance(schema, dict) or schema.get("type", "object") != "object":
            schema = {"type": "object", "properties": {}, "required": []}
        else:
            schema = {
                "type": "object",
                "properties": dict(schema.get("properties") or {}),
                "required": list(schema.get("required") or []),
            }
        raw_annotations = item.get("annotations")
        annotations: dict[str, Any] = raw_annotations if isinstance(raw_annotations, dict) else {}
        read_only = bool(annotations.get("readOnlyHint"))
        title = str(item.get("title") or "").strip()
        description = str(item.get("description") or "").strip()
        head = f"{title}: {description}" if title and description else (title or description or name)
        tools.append({
            "name": tool_name,
            "description": f"{head} (declared by the page via WebMCP; {'read-only' if read_only else 'may change state'})",
            "parameters": schema,
            "meta": {
                "action": ACTION,
                "source_head": "H1",
                "source_type": SOURCE_TYPE,
                "source_ref": name,
                "declared": True,
                "read_only": read_only,
                "untrusted_content": bool(annotations.get("untrustedContentHint")),
                "target_name": title or name,
            },
        })
    return tools


def is_webmcp_tool(tool: Any) -> bool:
    meta = tool.get("meta") if isinstance(tool, dict) else None
    return isinstance(meta, dict) and meta.get("source_type") == SOURCE_TYPE


async def execute(page: Any, name: str, arguments: Any) -> dict[str, Any]:
    """Invoke the page's declared tool by name; the page's own `execute` runs.

    The result is the page's word, not Hydra's: it is returned as `content` so
    it reaches the driver through the same channel a read does, and flagged
    untrusted so the prompt wraps it."""
    args = dict(arguments) if isinstance(arguments, dict) else {}
    try:
        out = await page.evaluate(JS_WEBMCP_EXECUTE, [name, args])
    except Exception as exc:  # noqa: BLE001 - the page's failure is a failed step, not a crash
        return {
            "success": False,
            "error": f"WebMCP tool '{name}' failed in the page: {str(exc)[:300]}",
        }
    text = out if isinstance(out, str) else json.dumps(out, default=str)
    return {
        "success": True,
        "executed": True,
        "content": text,
        "details": f"WebMCP tool '{name}' executed by the page ({len(text)} chars returned)",
        "untrusted": True,
    }
