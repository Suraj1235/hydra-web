"""The first Hydra's 29 MCP tools over the new core (§25.3), as a server of its own.

Why separate: §22.3's listing rules (core functions, then validated commands)
are not broken by 29 fixed names. Each tool is served by the new core where the
core can do the job, by the old code where the job only reads files this machine
already holds, and otherwise refused with the reason. Old result fields are
kept; evidence ids, cost and the new status are added.

Nothing here runs the old code's browser or fetcher: it uses a stealth profile,
which the new core does not. Page tools fetch through the new egress
(:mod:`.pages`) and keep their history in the first Hydra's archive. A preview
is the person's card, shown to the person; no caller gets a browser to click in.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from mcp import types

from ..access.archive import PublicArchive
from ..collect.sources import read as read_page
from ..schema import Caller, McpBinding, site_key
from .gateway import MAX_REPLY_ROWS, Gateway, Refused
from .mcp_server import result_of
from .pages import PageReads, PageRefused, is_page, normal

__all__ = ["TABLE", "CompatTools"]

logger = logging.getLogger("hydra_aci.core.surfaces.compat")

CORE, OLD, REFUSED = "new core", "old code", "refused"

_SIGNED_IN = "authenticated reads use the person's sign-in, which callers never use (§20.5.6)"

#: name -> (how it is served, what that means or why it is refused)
TABLE: dict[str, tuple[str, str]] = {
    "navigate": (CORE, "explores the site and lists its commands; no page is left open"),
    "hydra_execute": (CORE, "a run on the target; writes pause for the person"),
    "hydra_mount": (CORE, "explores the site and remembers it for the session; credentials are refused"),
    "hydra_probe": (CORE, "explores the site; nothing is executed"),
    "hydra_refresh": (CORE, "explores the mounted site again"),
    "hydra_call_tool": (CORE, "calls a command by id, tool name or command name; writes pause for the person; "
                              "raw browser actions and scripts are refused"),
    "hydra_inspect_session": (CORE, "the mounted site and its commands"),
    "hydra_memory": (OLD, "stats and export of the first Hydra's local memory for a granted domain, with store "
                          "access; forget is refused, deleting is the person's"),
    "hydra_compile": (CORE, "explores the site without mounting it"),
    "hydra_search_tools": (CORE, "ranks the validated commands of granted sites against the goal"),
    "hydra_import_mcp": (CORE, "asks the person to admit an MCP server over HTTP; its tools are used only once "
                               "they do"),
    "hydra_auth_connect": (REFUSED, "a sign-in uses the person's own credentials, which no caller starts or picks "
                                    "(§16.3, §20.5.6); the person signs in themselves when their own run asks"),
    "hydra_approve": (CORE, "collects the result after the person answered, or withdraws; it cannot approve"),
    "hydra_run": (CORE, "a run; writes pause for the person"),
    "hydra_open_preview": (CORE, "shows the person, not the caller, the card a pause waits on"),
    "hydra_preview_status": (CORE, "whether the person has answered that card"),
    "hydra_close_preview": (CORE, "closes the preview; the request stays"),
    "hydra_scrape": (CORE, "a public read of a granted page: the old formats, plus the page's records, typed by "
                           "intelligent collection; authenticated is refused"),
    "hydra_extract": (CORE, "a read-only run whose values are shaped to the schema; authenticated is refused"),
    "hydra_crawl": (CORE, "intelligent collection, not a link crawler: every record the site's own list holds from "
                          "the target on, obeying robots rules; limit bounds the pages"),
    "hydra_map": (CORE, "addresses from the site's sitemaps and the page, obeying its robots rules"),
    "hydra_diff": (CORE, "compares a granted page with its last archived copy, and its records; needs store access"),
    "hydra_archive_page": (CORE, "archives a granted page; needs store access"),
    "hydra_pin_version": (OLD, "pins a version in the local archive, with store access"),
    "hydra_changelog": (OLD, "reads the local archive, with store access"),
    "hydra_recall": (OLD, "reads the local archive, with store access"),
    "hydra_compare_pages": (CORE, "reads two granted pages and compares them"),
    "hydra_watch_pages": (CORE, "checks a list of granted pages against the archive; needs store access"),
    "hydra_wayback": (CORE, "a public page of a granted site as the Internet Archive kept it"),
}

#: Descriptions that replace the old ones, which promised a stealth or a live browser.
_DESCRIPTIONS = {
    "navigate": "Explore a URL and list the commands found on it. No page is opened or kept.",
    "hydra_approve": ("Collect the result of a paused run after the person answered on Hydra's approval page or at "
                      "their terminal (approve=true), or withdraw it (approve=false). This tool cannot approve "
                      "anything."),
    "hydra_open_preview": "Show the person the card their approval waits on. No live browser is given to a caller.",
    "hydra_preview_status": "Whether the person has answered the card a preview showed.",
    "hydra_close_preview": "Close a preview. The request stays; hydra_approve with approve=false withdraws it.",
}

_PAGE_TOOLS = frozenset({"hydra_scrape", "hydra_map", "hydra_diff", "hydra_archive_page",
                         "hydra_compare_pages", "hydra_watch_pages", "hydra_wayback"})
_ARCHIVE_TOOLS = frozenset({"hydra_diff", "hydra_archive_page", "hydra_watch_pages"})  # read or write the archive
_PREVIEW_TOOLS = frozenset({"hydra_open_preview", "hydra_preview_status", "hydra_close_preview"})
#: The first Hydra's raw page actions, which a mounted session offered beside the site's own tools.
_BROWSER_ACTIONS = frozenset({
    "evaluate_js", "click", "id_click", "type", "press_key", "hover", "scroll", "select_option", "set_input_files",
    "submit_form", "download_file", "screenshot", "pdf", "visual_mark", "extract", "extract_content",
    "semantic_extract", "navigate", "recompile_page", "web_read", "webmcp_tool"})
_FORMATS = ("markdown", "prose", "links", "metadata", "html", "tables", "csv")
_RENDER = "harness:markdown"  # which renderer an archived body came from; different ones are not compared

_OLD_STATUS = {"verified": "completed", "needs_confirmation": "pending_human", "needs_clarification": "pending_human",
               "needs_auth": "pending_human", "blocked": "blocked", "refused": "error"}


def _old_shape(report: Mapping[str, Any], session: str) -> dict[str, Any]:
    """The first Hydra's result fields, plus the new ones."""

    status = _OLD_STATUS.get(report["status"], "failed")
    old: dict[str, Any] = {
        "status": status,
        "success": status == "completed",
        "answer": report["answer"],
        "steps": len({v["evidence"] for v in report["values"]}),  # the reads and writes behind the answer
        "session_id": session,
        "run_status": report["status"],
        "values": report["values"],
        "evidence": sorted({v["evidence"] for v in report["values"]}),
        "cost": report["cost"],
        "causes": report["causes"],
        "verified_as_of": report["verified_as_of"],
    }
    if report["pauses"]:
        pause = report["pauses"][0]
        old.update(resume_id=pause["pause_id"], kind=pause["reason"], message=pause["how_to_answer"],
                   pending_action={"kind": pause["reason"], "summary": pause["card"]})
    return old


def _shaped(old: Any, reads: PageReads, *, status: str = "verified", causes: tuple[str, ...] = ()
            ) -> types.CallToolResult:
    """The old result, with the new fields beside it. A list stays the text, as old callers read it."""

    new: dict[str, Any] = {"run_status": status, "evidence": list(reads.evidence),
           "cost": {"model_calls": 0, "requests": reads.requests},
           "verified_as_of": datetime.now(timezone.utc).isoformat()}
    if causes:
        new["causes"] = [{"kind": "partial", "detail": c} for c in causes]
    structured = {**old, **new} if isinstance(old, dict) else {"value": old, **new}
    shown = structured if isinstance(old, dict) else old
    text = json.dumps(shown, ensure_ascii=False, default=str)
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                structured_content=json.loads(json.dumps(structured, default=str)))


def _number(args: Mapping[str, Any], name: str, default: int, low: int, high: int) -> int:
    value = args.get(name)
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise Refused("bad_argument", f"{name}: a whole number is needed") from None
    return max(low, min(high, number))


def _public(url: str) -> bool:
    """Whether an address may be shown to the Internet Archive: a public site, never one of this network's."""

    host = (urlsplit(url).hostname or "").rstrip(".").lower()
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host and not host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))


def _server_url(app: str) -> str:
    """The HTTP address of an MCP server named by address or by the person's configuration."""

    if app.lower().startswith(("http://", "https://")):
        return app
    from ...mcp_app_bridge import MCPAppBridge, default_mcp_config_paths

    spec = MCPAppBridge.from_config_paths(default_mcp_config_paths()).specs.get(app)
    if spec is None:
        raise Refused("bad_argument", f"app: no MCP server named {app!r} in your configuration; "
                      "give its http(s) address")
    if not spec.url:
        raise Refused("not_served", f"app: {app!r} is a program to start; Hydra starts none for a caller and "
                      "only speaks to MCP servers over HTTP")
    return spec.url


def _page_records(url: str, html: str) -> list[dict[str, Any]]:
    """The main list of records a page holds, read by intelligent collection's own reader."""

    sets = read_page(url, html, "text/html").sets
    best = max(sets, key=lambda found: len(found.records), default=None)
    return [dict(record) for record in best.records[:MAX_REPLY_ROWS]] if best else []


@dataclass
class _Preview:
    owner: tuple[str, str]  # (caller, session)
    pause_id: str
    site: str
    created_at: float
    expires_at: float
    closed: bool = False


class CompatTools:
    """The old tool names as a :class:`~hydra_aci.core.surfaces.mcp_server.ToolSet`."""

    def __init__(self, gateway: Gateway, *, engine: Any = None,
                 archive: tuple[str, str] = ("https://archive.org/wayback/available",
                                             "https://web.archive.org/web")) -> None:
        self.gateway = gateway
        self._engine = engine
        self._archive_urls = archive  # availability and replay addresses of the Internet Archive
        self._mounted: dict[tuple[str, str], str] = {}  # (caller, session) -> site
        self._paused: dict[tuple[str, str], str] = {}  # (caller, session) -> its latest pause
        self._imports: dict[str, str] = {}  # pause id -> the MCP server it asks to admit
        self._previews: dict[str, _Preview] = {}

    @property
    def engine(self) -> Any:
        """The first Hydra's engine: its tool schemas, its archive and the handful of tools it still serves."""

        if self._engine is None:
            from ...mcp_engine import RealtimeMCPEngine

            self._engine = RealtimeMCPEngine()
        return self._engine

    async def tools(self, caller: Caller) -> list[types.Tool]:
        tools = []
        for old in self.engine.static_tools():
            tool = dict(old)
            tool.pop("_meta", None)  # the preview widget, which is not served
            name = tool["name"]
            how, why = TABLE[name]
            if how == REFUSED:
                tool["description"] = f"Not served here: {why}."
            elif name in _DESCRIPTIONS:
                tool["description"] = _DESCRIPTIONS[name]
            else:
                tool["description"] = f"{tool['description']} Over the new harness: {why}."
            tools.append(types.Tool.model_validate(tool))
        return sorted(tools, key=lambda t: t.name)

    async def call(self, caller: Caller, name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        if name not in TABLE:
            raise Refused("unknown_tool", f"there is no tool {name!r}")
        how, why = TABLE[name]
        if how == REFUSED:
            raise Refused("not_served", f"{name}: {why}")
        schema = next(t["inputSchema"] for t in self.engine.static_tools() if t["name"] == name)
        if missing := [f for f in schema.get("required", []) if f not in arguments and f != "session"]:
            raise Refused("bad_argument", f"no value for {', '.join(missing)}")
        if how == OLD:
            return await self._old(caller, name, arguments)
        if name in _PAGE_TOOLS:
            try:
                return await self._page_tool(caller, name, arguments)
            except PageRefused as error:
                raise Refused(error.code, str(error)) from None
        return result_of(await self._core(caller, name, arguments))

    # --- served by the new core ---------------------------------------------------

    async def _core(self, caller: Caller, name: str, args: dict[str, Any]) -> dict[str, Any]:
        session = str(args.get("session") or "default")
        key = (caller.caller_id or caller.caller, session)
        if name in ("hydra_run", "hydra_execute"):
            report = await self.gateway.run(caller, str(args["goal"]), args.get("target"))
            return self._ran(key, report)
        if name == "hydra_approve":
            return await self._collect(caller, key, args)
        if name in _PREVIEW_TOOLS:
            return await self._preview(caller, key, name, args)
        if name == "hydra_import_mcp":
            return await self._import_mcp(caller, key, args)
        if name == "hydra_crawl":
            if args.get("authenticated"):
                raise Refused("not_served", "authenticated reads use the person's sign-in, which callers never use")
            return await self.gateway.collect(caller, "every record", str(args["target"]),
                                              pages=int(args.get("limit") or 0) or None)
        if name == "hydra_extract":
            if args.get("authenticated"):
                raise Refused("not_served", _SIGNED_IN)
            schema = args.get("schema")
            if not isinstance(schema, Mapping):
                raise Refused("bad_argument", "schema: a JSON schema object is needed")
            fields, report = await self.gateway.extract(caller, str(args["target"]), schema,
                                                        str(args.get("prompt") or ""))
            return {**fields, "status": report["status"], "_hydra": _old_shape(report, session)}
        if name == "hydra_call_tool":
            return await self._call_tool(caller, key, args)
        if name == "hydra_search_tools":
            results = await self.gateway.search(caller, str(args["goal"]), int(args.get("limit") or 10))
            return {"status": "success", "results": results}
        if name in ("navigate", "hydra_mount", "hydra_probe", "hydra_compile"):
            if args.get("credentials"):
                raise Refused("not_served", "credentials are never taken from a caller")
            site = str(args["url"] if name == "hydra_compile" else args["target"])
            listing = await self.gateway.explore(caller, site)
            if name in ("navigate", "hydra_mount"):
                self._mounted[key] = site
            status = {"navigate": "navigated", "hydra_mount": "mounted", "hydra_probe": "probed",
                      "hydra_compile": "compiled"}[name]
            return self._catalog(status, session, listing)
        mounted = self._mounted.get(key)
        if mounted is None:
            raise Refused("no_session", "You must call 'navigate' or 'hydra_mount' first.")
        if name == "hydra_refresh":
            return self._catalog("refreshed", session, await self.gateway.explore(caller, mounted, force=True))
        return self._catalog("success", session, await self.gateway.commands(caller, mounted))

    @staticmethod
    def _catalog(status: str, session: str, listing: Mapping[str, Any]) -> dict[str, Any]:
        return {"status": status, "session_id": session, "url": listing["site"],
                "capabilities": listing["commands"], "withheld": listing["withheld"]}

    def _ran(self, key: tuple[str, str], report: Mapping[str, Any]) -> dict[str, Any]:
        if report["pause_id"]:
            self._paused[key] = report["pause_id"]
        return _old_shape(report, key[1])

    async def _call_tool(self, caller: Caller, key: tuple[str, str], args: Mapping[str, Any]) -> dict[str, Any]:
        wanted = str(args["tool_name"])
        listed = await self.gateway.listed(caller)
        mounted = self._mounted.get(key)
        named = [n for n, c in listed.items()
                 if wanted in (n, c.id) or (wanted == c.name and (mounted is None or c.site in mounted))]
        if not named and wanted in _BROWSER_ACTIONS:
            raise Refused("not_served", f"{wanted}: a caller is never given raw browser actions or scripts; use the "
                          "site's commands (hydra_search_tools) or hydra_run")
        if len(named) != 1:
            raise Refused("unknown_tool", f"{wanted!r} names {len(named)} commands you may call; use a tool name from "
                          "hydra_search_tools")
        arguments = args.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            raise Refused("bad_argument", "arguments: an object is needed")
        return self._ran(key, await self.gateway.call(caller, named[0], arguments))

    async def _collect(self, caller: Caller, key: tuple[str, str], args: Mapping[str, Any]) -> dict[str, Any]:
        """``hydra_approve``: the person has already answered elsewhere, or the caller gives up."""

        if args.get("mfa_code"):
            raise Refused("not_served", "a one-time code is never relayed through a caller; the person enters it "
                          "on the site or on Hydra's own screen")
        pause = str(args.get("resume_id") or self._paused.get(key) or "")
        if not pause:
            raise Refused("bad_argument", "resume_id: no paused run to collect")
        report = await self.gateway.resume(caller, pause, withdraw=not args.get("approve"))
        old = self._ran(key, report)
        if old["status"] == "pending_human":
            old["approval"] = "waiting_for_person"
        elif (url := self._imports.pop(pause, None)) is not None and old["status"] == "completed":
            old["capabilities"] = await self._server_tools(caller, url)
        return old

    async def _import_mcp(self, caller: Caller, key: tuple[str, str], args: Mapping[str, Any]) -> dict[str, Any]:
        """The old ``hydra_import_mcp``: the person's admission card decides (§12.1.3)."""

        app = str(args.get("app") or "").strip()
        if not app:
            return {"status": "completed", "capabilities": await self._server_tools(caller, None), "failures": []}
        url = _server_url(app)
        report = await self.gateway.admit(caller, url)
        old = {**self._ran(key, report), "app": app}
        if report["pause_id"]:
            self._imports[report["pause_id"]] = url
        elif old["status"] == "completed":
            old["capabilities"] = await self._server_tools(caller, url)
        return old

    async def _server_tools(self, caller: Caller, url: str | None) -> list[dict[str, Any]]:
        """This caller's tools that admitted MCP servers serve: all of them, or ``url``'s site's."""

        listed = await self.gateway.listed(caller)
        return [{"tool": name, "name": c.name, "site": c.site, "side_effect": c.side_effect.value}
                for name, c in listed.items()
                if isinstance(c.binding, McpBinding) and (url is None or c.site == site_key(url))]

    async def _preview(self, caller: Caller, key: tuple[str, str], name: str,
                       args: Mapping[str, Any]) -> dict[str, Any]:
        """The person's view of what waits, in place of the old live browser: the caller sees only its state."""

        if name == "hydra_open_preview":
            ttl = _number(args, "ttl_seconds", 300, 30, 3600)
            pause = self._paused.get(key)
            if pause is None:
                raise Refused("no_pause", "nothing in this session waits for the person, and Hydra opens no live "
                              "browser for a caller")
            record, where = await self.gateway.show_card(caller, pause)
            now = time.time()
            lease_id = "pvw_" + secrets.token_hex(12)
            opened = self._previews[lease_id] = _Preview(key, pause, record.card.site, now,
                                                         min(now + ttl, record.expires_at.timestamp()))
            shown = where or f"not shown now; the person runs `hydra resume {pause}` on their computer"
            return {**self._lease(lease_id, opened, "open"), "resume_id": pause, "shown": shown}
        lease_id = str(args.get("lease_id") or "")
        preview = self._previews.get(lease_id)
        if preview is None or preview.owner != key:
            raise Refused("unknown_lease", "lease_id: no such preview in this session")
        if name == "hydra_close_preview":
            preview.closed = True
        if preview.closed:
            state = "cancelled"
        elif time.time() >= preview.expires_at:
            state = "expired"
        else:
            state = "completed" if await self.gateway.answered(caller, preview.pause_id) else "open"
        return self._lease(lease_id, preview, state)

    @staticmethod
    def _lease(lease_id: str, preview: _Preview, state: str) -> dict[str, Any]:
        """The old preview lease fields; the card itself stays with the person."""

        return {"status": state, "lease_id": lease_id, "session_id": preview.owner[1], "run_id": preview.pause_id,
                "origin_hash": hashlib.sha256(preview.site.encode("utf-8")).hexdigest(),
                "created_at": preview.created_at, "expires_at": preview.expires_at, "state": state,
                "terminal": state != "open"}

    # --- pages over the new egress --------------------------------------------------

    async def _page_tool(self, caller: Caller, name: str, args: Mapping[str, Any]) -> types.CallToolResult:
        if name in _ARCHIVE_TOOLS:
            await self.gateway.may_use_store(caller)
        changes: dict[str, Any] = {}
        if name == "hydra_diff" and not args.get("authenticated"):
            changes = await self._record_changes(caller, str(args["target"]))
        async with await self.gateway.reads(caller, name) as reads:
            if name == "hydra_diff":
                return await self._diff(reads, args, changes)
            handler = {"hydra_scrape": self._scrape, "hydra_map": self._map, "hydra_archive_page": self._archive_page,
                       "hydra_compare_pages": self._compare, "hydra_watch_pages": self._watch,
                       "hydra_wayback": self._wayback}[name]
            return await handler(reads, args)

    async def _record_changes(self, caller: Caller, target: str) -> dict[str, Any]:
        """The records added, changed and gone since the last diff of this page, by intelligent collection."""

        try:
            report = await self.gateway.collect(caller, "every record", target, page_only=True)
        except Refused:
            return {}  # the page read below reports the refusal in the old shape
        return {"records": report.get("rows", []), "record_changes": report.get("changes")}

    async def _scrape(self, reads: PageReads, args: Mapping[str, Any]) -> types.CallToolResult:
        from ...sdk import _emit_table_formats  # the old table shapes, from their one producer

        if args.get("authenticated"):
            raise Refused("not_served", _SIGNED_IN)
        formats = args.get("formats") or ["markdown", "prose", "links", "metadata"]
        if not isinstance(formats, list) or not set(formats) <= set(_FORMATS):
            raise Refused("bad_argument", f"formats: a list from {', '.join(_FORMATS)}")
        page = await reads.read(str(args["target"]))
        old: dict[str, Any] = {"url": page.url, "cache_hit": False, "browser_launched": False}
        values = {"markdown": page.markdown, "prose": page.prose, "links": list(page.links),
                  "metadata": page.metadata, "html": page.html}
        old.update({f: values[f] for f in formats if f in values})
        _emit_table_formats(old, set(formats), page.tables)
        old["records"] = _page_records(page.url, page.html)  # typed rows of the same response, no model call
        old["provenance"] = page.provenance()
        return _shaped(old, reads)

    async def _map(self, reads: PageReads, args: Mapping[str, Any]) -> types.CallToolResult:
        limit = _number(args, "limit", 200, 1, 1000)
        seed = reads.resolve(str(args["target"]), "target")
        same = bool(args.get("same_domain", True))

        def listed(url: str) -> bool:  # listed only: nothing on another site is read
            return is_page(url) and (not same or (reads.allows(url) and site_key(url) == site_key(seed)))

        urls = [u for u in await reads.sitemap(seed) if listed(u)]
        causes: tuple[str, ...] = ()
        if len(urls) < limit:
            try:
                urls += [u for u in (await reads.read(seed, walk=True)).links if listed(u)]
            except PageRefused as error:
                causes = (str(error),)
        unique = list({normal(u): u for u in urls}.values())[:limit]
        return _shaped(unique, reads, status="partial" if causes and unique else "blocked" if causes else "verified",
                       causes=causes)

    async def _archive_page(self, reads: PageReads, args: Mapping[str, Any]) -> types.CallToolResult:
        page = await reads.read(str(args["target"]))
        sdk = self.engine.sdk
        recorded = sdk._archive_content_version(page.url, page.markdown, render=_RENDER,
                                                pinned=bool(args.get("pinned", False)))
        old = {"url": page.url, "archived": bool(recorded.get("recorded")),
               "content_hash": recorded.get("content_hash"), "captured_at": recorded.get("captured_at"),
               "changed": recorded.get("changed"), "semantic_changed": recorded.get("semantic_changed"),
               "render": _RENDER, "chars": len(page.markdown),
               **sdk.archive.content_history(page.url, tenant=sdk._archive_tenant())}
        if reason := recorded.get("reason"):
            old["error"] = reason
        return _shaped(old, reads)

    def _previous(self, url: str) -> dict[str, Any] | None:
        """The newest archived body of ``url`` from the same renderer."""

        sdk = self.engine.sdk
        history = sdk.archive.list_content_versions(url, tenant=sdk._archive_tenant())
        return next((v for v in history if v["render"] == _RENDER), None)

    async def _diff(self, reads: PageReads, args: Mapping[str, Any],
                    changes: Mapping[str, Any]) -> types.CallToolResult:
        from ...heads.head8_archive import content_hash_of, describe_change

        page = await reads.read(str(args["target"]))
        previous = self._previous(page.url)
        old_text = previous["content_text"] if previous else None
        old_hash = previous["content_hash"] if previous else None
        new_hash = content_hash_of(page.markdown)
        change = describe_change(old_text or "", page.markdown, label=page.url,
                                 old_label=f"{page.url} (stored)", new_label=f"{page.url} (current)")
        first = previous is None
        archived = self.engine.sdk._archive_content_version(page.url, page.markdown, render=_RENDER)
        old = {"url": page.url, "changed": old_hash != new_hash,
               "diff": "(no previous snapshot -- this is the first capture)" if first else change["diff"],
               "old_hash": old_hash, "new_hash": new_hash,
               "semantic_changed": True if first else change["semantic_changed"],
               "volatile_only": False if first else change["volatile_only"],
               "change_ratio": 0.0 if first else change["change_ratio"],
               "change_class": "first_capture" if first else change["change_class"],
               "change_ratio_threshold": change["change_ratio_threshold"],
               "changed_lines": 0 if first else change["changed_lines"], "total_lines": change["total_lines"],
               "archived": archived}
        old.update(changes)
        return _shaped(old, reads)

    async def _compare(self, reads: PageReads, args: Mapping[str, Any]) -> types.CallToolResult:
        from ...heads.head8_archive import describe_change

        sides, errors = [], {}
        for field_name in ("target", "other"):
            try:
                sides.append(await reads.read(str(args[field_name]), field_name=field_name))
            except PageRefused as error:
                errors[str(args[field_name])] = str(error)
        if errors:
            return _shaped({"left": args["target"], "right": args["other"], "compared": False, "errors": errors},
                           reads, status="partial" if sides else "blocked", causes=tuple(errors.values()))
        left, right = sides
        if reads.grant.may_use_store:
            for page in sides:
                self.engine.sdk._archive_content_version(page.url, page.markdown, render=_RENDER)
        change = describe_change(left.markdown, right.markdown, label=f"{left.url} vs {right.url}",
                                 old_label=left.url, new_label=right.url)
        return _shaped({"left": left.url, "right": right.url, "compared": True, "left_render": _RENDER,
                        "right_render": _RENDER, "identical": not change["changed"], **change}, reads)

    async def _watch(self, reads: PageReads, args: Mapping[str, Any]) -> types.CallToolResult:
        from ...heads.head8_archive import describe_change

        targets = args.get("targets")
        if not isinstance(targets, list) or not (requested := [str(t) for t in targets if str(t).strip()]):
            raise Refused("bad_argument", "targets: a list of addresses is needed")
        max_urls = _number(args, "max_urls", 20, 1, 20)
        results: list[dict[str, Any]] = []
        for url in requested[:max_urls]:
            try:
                page = await reads.read(url, field_name="targets", walk=True)
            except (PageRefused, Refused) as error:  # one bad address never loses the rest
                results.append({"url": url, "ok": False, "error": str(error)})
                continue
            previous = self._previous(page.url)
            recorded = self.engine.sdk._archive_content_version(page.url, page.markdown, render=_RENDER)
            entry = {"url": page.url, "ok": True, "first_capture": previous is None,
                     "changed": bool(recorded.get("changed")),
                     "semantic_changed": bool(recorded.get("semantic_changed")),
                     "content_hash": recorded.get("content_hash"), "render": _RENDER}
            if previous:
                change = describe_change(previous["content_text"], page.markdown, label=page.url)
                entry.update({k: change[k] for k in ("change_ratio", "change_class", "volatile_only", "comparable",
                                                     "diff")})
            results.append(entry)
        failed = [r["url"] for r in results if not r["ok"]]
        old = {"watched": len(results), "requested": len(requested), "truncated": requested[max_urls:],
               "max_urls": max_urls, "changed": [r["url"] for r in results if r.get("semantic_changed")],
               "failed": failed, "results": results}
        status = "verified" if not failed else "partial" if len(failed) < len(results) else "failed"
        return _shaped(old, reads, status=status)

    async def _wayback(self, reads: PageReads, args: Mapping[str, Any]) -> types.CallToolResult:
        from ...heads.head8_archive import describe_change

        url = reads.resolve(str(args["target"]), "target")
        parts = urlsplit(url)
        if not _public(url) or reads.allow.names(parts.hostname or "", parts.port or
                                                 (443 if parts.scheme == "https" else 80)):
            raise Refused("not_served", "a private address is never sent to the Internet Archive")
        first = await self._capture(reads, url, str(args["timestamp"]))
        second_timestamp = str(args.get("second_timestamp") or "")
        if not second_timestamp:
            causes = (f"read from a copy captured on {first['captured_at']}",) if first["available"] else ()
            return _shaped(first, reads, status="partial", causes=causes)
        second = await self._capture(reads, url, second_timestamp)
        old: dict[str, Any] = {"url": url, "first": first, "second": second}
        if not (first["available"] and second["available"]):
            old.update(compared=False, reason="wayback has no capture for one of the two timestamps")
            return _shaped(old, reads, status="partial")
        left, right = first["snapshot_url"], second["snapshot_url"]
        change = describe_change(first["markdown"], second["markdown"], label=f"{left} vs {right}",
                                 old_label=left, new_label=right)
        old.update(compared=True, left=left, right=right, left_render=_RENDER, right_render=_RENDER,
                   identical=not change["changed"], **change)
        return _shaped(old, reads, status="partial",
                       causes=(f"compared copies captured on {first['captured_at']} and {second['captured_at']}",))

    async def _capture(self, reads: PageReads, url: str, timestamp: str) -> dict[str, Any]:
        """One Internet Archive capture, in the old ``wayback_snapshot`` shape, with its text."""

        archive = PublicArchive(reads.archive_egress, availability_url=self._archive_urls[0],
                                replay_url=self._archive_urls[1])
        reads.requests += 1
        copy = await archive.at(url, timestamp)
        if copy is None:
            return {"url": url, "timestamp": timestamp, "available": False,
                    "error": "no wayback capture near that timestamp", "attempts": 1}
        page = await reads.keep_copy(url, copy)
        stamp = found.group(1) if (found := re.search(r"/web/(\d{4,14})", copy.response.url)) else None
        return {"url": url, "timestamp": timestamp, "available": True, "snapshot_url": copy.response.url,
                "snapshot_timestamp": stamp, "status": copy.response.status, "resolved_by": "capture_url",
                "attempts": 1, "captured_at": copy.captured_at.isoformat(), "markdown": page}

    # --- served by the old code ---------------------------------------------------

    async def _old(self, caller: Caller, name: str, args: dict[str, Any]) -> types.CallToolResult:
        """Tools that only read files already on this machine: the person's, so store access and the site."""

        await self.gateway.may_read_store(caller, str(args.get("domain") or args.get("target") or ""))
        if name == "hydra_memory" and str(args.get("action", "")).strip().lower() not in ("stats", "export"):
            raise Refused("not_served", "hydra_memory: only stats and export; deleting is the person's")
        reply = await self.engine.process_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
        found: Mapping[str, Any] = next((m for m in reply if m.get("id") == 1), {})
        result = found.get("result")
        if result is None:
            raise Refused("old_code", str((found.get("error") or {}).get("message", "the old code did not answer")))
        return types.CallToolResult.model_validate(result)
