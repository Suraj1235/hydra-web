"""Transport-neutral real-time MCP engine for Hydra.

The engine is the live MCP facade over Hydra's ACI runtime.  It does not depend
on destination websites exposing MCP.  Instead, it turns Hydra-discovered API,
DOM, network, and browser capabilities into MCP tools and emits
``tools/list_changed`` notifications when that synthesized catalog changes.
Requests that carry ``params._meta.progressToken`` can also receive
``notifications/progress`` while tool calls run, and clients that opt in with
``logging/setLevel`` receive redaction-safe ``notifications/message`` events.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, quote, unquote, urlparse

from hydra_aci import __version__
from hydra_aci.adapters.mcp import MCPAdapter, MCP_PROTOCOL_VERSION, negotiate_protocol_version
from hydra_aci.auth import LoginOrchestrator
from hydra_aci.egress import is_person_only_url
from hydra_aci.heads.head4_schema import relevance_score, tokenise_goal
from hydra_aci.mcp_contracts import enrich_static_tool, error_tool_result, normalize_tool_result
from hydra_aci.person_approval import PersonApprovalGate
from hydra_aci.preview import PreviewFrame, PreviewInputEvent, PreviewLeaseManager, PreviewServer
from hydra_aci.preview.ui import render_mcp_app_ui
from hydra_aci.runtime.registry import CapabilityRegistry
from hydra_aci.sdk import HydraSDK
from hydra_aci.side_effects import PendingKind
from hydra_aci.structured_logging import redact_secrets

logger = logging.getLogger("hydra_aci.mcp_engine")
MCP_LOG_LEVELS = {
    "debug": 10,
    "info": 20,
    "notice": 25,
    "warning": 30,
    "error": 40,
    "critical": 50,
    "alert": 60,
    "emergency": 70,
}

# Task 11 bootstrap tools: advertised via static_tools() so tools/list is
# honest about the catalog. All four now dispatch to real SDK/broker/auth
# behavior (hydra_compile -> HydraSDK.compile, hydra_search_tools -> the live
# capability catalog, hydra_import_mcp -> the Task-10 MCPAppBridge,
# hydra_auth_connect -> the Task-9 LoginOrchestrator) -- see the dedicated
# dispatch branches in ``_process_tool_call`` for each.

# Task 11 Wave 2: explicit multi-session key property, shared verbatim
# across every tool's inputSchema that can address a non-default session.
_SESSION_KEY_PROPERTY: Dict[str, Any] = {
    "type": "string",
    "description": (
        "Optional explicit multi-session key. Omit to target the default "
        "Hydra session (back-compat); pass the same key given to "
        "hydra_mount/hydra_probe to address one of several concurrently "
        "mounted sessions instead of closing/replacing the default one."
    ),
}

# Default bounded page size for MCP cursor pagination (tools/list,
# resources/list). Chosen well above today's catalog sizes so existing
# single-page callers observe identical behavior (no nextCursor) unless a
# caller explicitly requests a smaller page_size.
_DEFAULT_PAGE_SIZE = 50
_PREVIEW_UI_URI = "ui://hydra/session-preview.html"

#: Static tools that act on a mounted page. These, and every page tool, are
#: refused while that session awaits the person, so what runs after an approval
#: is what the person saw.
_PAGE_ACTING_TOOLS = frozenset(
    {"navigate", "hydra_refresh", "hydra_call_tool", "hydra_auth_connect"}
)


def _encode_cursor(offset: int) -> str:
    """Encode an opaque MCP pagination cursor for a stable-ordering offset.

    Task 11 Wave 0 seam: the encoding is real (base64url of a small JSON
    envelope) so callers can round-trip it, but nothing produces a non-``None``
    cursor yet -- see ``RealtimeMCPEngine._paginate``.
    """
    raw = json.dumps({"offset": max(0, int(offset))}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: Optional[str]) -> int:
    """Decode an opaque MCP pagination cursor back to an offset.

    Unknown, malformed, or foreign cursors decode to offset ``0`` rather than
    raising, matching MCP guidance to treat cursors as opaque tokens.
    """
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        payload = json.loads(raw)
        offset = int(payload.get("offset", 0))
    except Exception:
        return 0
    return offset if offset >= 0 else 0


@dataclass(frozen=True)
class ToolCatalogEvent:
    """Redaction-safe internal event for transport adapters."""

    revision: int
    session_id: Optional[str]
    reason: str
    tool_count: int
    method: str = "notifications/tools/list_changed"


class RealtimeMCPEngine:
    """Own the MCP lifecycle and live Hydra tool catalog.

    Transports such as stdio or future Streamable HTTP should delegate JSON-RPC
    requests to this class and only handle I/O framing.  The engine keeps the
    active Hydra session, tracks a monotonically increasing tool-catalog
    revision, and returns ordered JSON-RPC response/notification messages.
    """

    def __init__(
        self,
        sdk: Optional[HydraSDK] = None,
        session_id_factory: Optional[Callable[[], str]] = None,
        preview_lease_manager: Optional[PreviewLeaseManager] = None,
        preview_server_factory: Optional[Callable[[PreviewLeaseManager], Any]] = None,
        approval_gate: Optional[PersonApprovalGate] = None,
    ) -> None:
        self.sdk = sdk or HydraSDK()
        # Paused financial/destructive calls are answered by the person on a
        # loopback page, never by a tool call (see person_approval).
        self.approval_gate = approval_gate or PersonApprovalGate()
        self.adapter = MCPAdapter(self.sdk)
        self.default_session_id: Optional[str] = None
        # Bounded page size for tools/list and resources/list cursor
        # pagination. Configurable per-engine (e.g. for tests exercising
        # multi-page walks); defaults high enough that today's catalogs fit
        # on a single page with no nextCursor.
        self.page_size: int = _DEFAULT_PAGE_SIZE
        self._session_id_factory = session_id_factory or (lambda: str(uuid.uuid4()))
        self._preview_leases = preview_lease_manager or PreviewLeaseManager()
        self._preview_server_factory = preview_server_factory or (
            lambda manager: PreviewServer(
                lease_manager=manager,
                input_handler=self._handle_preview_input,
                frame_provider=self._capture_preview_frame,
            )
        )
        self._preview_server: Any = None
        self._preview_frame_sequences: Dict[str, int] = {}
        self.tool_catalog_revision = 0
        self.resource_catalog_revision = 0
        self._tool_catalog_events: List[ToolCatalogEvent] = []
        self._tool_catalog_fingerprint = self._fingerprint_tools(self.list_current_tools())
        self._resource_catalog_fingerprint = self._fingerprint_resources(
            self.list_current_resources()
        )
        self._resource_subscriptions: Dict[str, str] = {}
        self.protocol_version = MCP_PROTOCOL_VERSION
        self._inflight_requests: Dict[Any, asyncio.Task[List[Dict[str, Any]]]] = {}
        self._client_cancelled_requests: set[Any] = set()
        self.logging_level = "warning"
        # Task 11 Wave 2: mid-tool-call elicitation. ``_pending_elicitations``
        # maps an elicit request id to the asyncio.Future awaiting the
        # client's matching JSON-RPC response; ``_elicit_sinks`` is a stack
        # of the queues backing whichever ``tools/call`` invocations are
        # currently in flight, so ``_elicit`` can deliver its
        # ``elicitation/create`` request into the right ordered message
        # stream (see ``_elicit_push`` / ``process_request_stream``).
        self._pending_elicitations: Dict[Any, "asyncio.Future[Any]"] = {}
        self._elicit_sinks: List[asyncio.Queue] = []
        # Task 11 Wave 2: explicit multi-session registry. Maps an
        # MCP-level session key -- either an explicit ``arguments["session"]``
        # or, absent that, ``params["_meta"]["mcpSessionId"]`` (mirroring the
        # existing ``_meta.progressToken`` convention) -- to the underlying
        # Hydra ``session_id`` it mounted. Calls that supply neither are
        # untouched by this registry and keep targeting
        # ``self.default_session_id`` exactly as before (back-compat).
        self.session_registry: Dict[str, str] = {}
        # Task 11 Wave 3: real broker/auth collaborators for the
        # hydra_import_mcp/hydra_auth_connect bootstrap tools. Bound as
        # engine attributes (rather than called inline off ``self.sdk``) so
        # tests can substitute a fixture bridge/orchestrator the same way
        # ``_login_orchestrator``/``_mcp_app_bridge`` were originally
        # sketched in Wave 0 -- ``self.sdk.mcp_app_bridge`` is the same
        # Task-10 broker instance a real ``HydraSDK`` already constructs
        # (trust store and all), never a second, parallel one.
        # ``getattr`` (not a direct attribute access) because some callers
        # construct the engine around a minimal SDK stand-in that only
        # implements the subset of ``HydraSDK`` they need (e.g. the
        # version-consistency check in
        # ``tests/release/test_version_consistency.py``); the real bridge is
        # lazily constructed on first use instead (see the
        # ``hydra_import_mcp`` dispatch branch).
        self._mcp_app_bridge = getattr(self.sdk, "mcp_app_bridge", None)
        self._login_orchestrator = LoginOrchestrator()

    def static_tools(self) -> List[Dict[str, Any]]:
        """Return tools available before any destination page is compiled."""
        return [enrich_static_tool(tool) for tool in [
            {
                "name": "navigate",
                "description": (
                    "Navigate the stealth browser to a URL and discover "
                    "session-specific actions for the page."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {
                            "type": "string",
                            "description": "URL to navigate to",
                        }
                    },
                    "required": ["target"],
                },
            },
            self.adapter.format_static_tool(),
            {
                "name": "hydra_mount",
                "description": (
                    "Mount a website as a persistent Hydra web capability "
                    "workspace and return its canonical capability catalog."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "URL or domain to mount"},
                        "goal": {
                            "type": "string",
                            "description": "Optional task context for route planning",
                        },
                        "credentials": {
                            "type": "object",
                            "description": "Optional scoped credentials for H6 Vault injection",
                        },
                        "session": _SESSION_KEY_PROPERTY,
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_probe",
                "description": (
                    "Mount a website for browser-as-probe discovery, then "
                    "return direct machine-usable capabilities separately "
                    "from browser-action fallbacks without executing a "
                    "generated capability."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "URL or domain to probe"},
                        "goal": {
                            "type": "string",
                            "description": "Optional task context for probe route planning",
                        },
                        "credentials": {
                            "type": "object",
                            "description": "Optional scoped credentials for H6 Vault injection",
                        },
                        "session": _SESSION_KEY_PROPERTY,
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_refresh",
                "description": (
                    "Re-scout the mounted site and refresh its capability catalog."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {"session": _SESSION_KEY_PROPERTY},
                    "required": [],
                },
            },
            {
                "name": "hydra_call_tool",
                "description": (
                    "Call a mounted Hydra capability by canonical id, namespaced "
                    "capability name, or original tool name."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "tool_name": {
                            "type": "string",
                            "description": "Capability id/name or original Hydra tool name",
                        },
                        "arguments": {"type": "object", "description": "Tool arguments"},
                        "session": _SESSION_KEY_PROPERTY,
                    },
                    "required": ["tool_name"],
                },
            },
            {
                "name": "hydra_inspect_session",
                "description": "Inspect the current mounted Hydra session and route plan.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"session": _SESSION_KEY_PROPERTY},
                    "required": [],
                },
            },
            {
                "name": "hydra_memory",
                "description": "Inspect or manage H8 web memory for a domain.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["stats", "export", "forget"],
                            "description": "Memory operation to perform",
                        },
                        "domain": {
                            "type": "string",
                            "description": "Optional domain for stats; required for export and forget",
                        },
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "hydra_compile",
                "description": (
                    "Discovery-only compile of a URL: scout the destination and "
                    "return its capability catalog without mounting a "
                    "persistent Hydra session."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": "URL to compile"},
                        "goal": {
                            "type": "string",
                            "description": "Optional task context for discovery",
                        },
                    },
                    "required": ["url"],
                },
            },
            {
                "name": "hydra_search_tools",
                "description": (
                    "Search Hydra's capability catalog for tools matching a goal."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "goal": {
                            "type": "string",
                            "description": "Natural-language goal to search for",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of results to return",
                        },
                    },
                    "required": ["goal"],
                },
            },
            {
                "name": "hydra_import_mcp",
                "description": (
                    "Import an upstream MCP server's tools into the current "
                    "Hydra session via the Hydra MCP app bridge."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "app": {
                            "type": "string",
                            "description": "Registered upstream MCP app name",
                        },
                    },
                    "required": [],
                },
            },
            {
                "name": "hydra_auth_connect",
                "description": (
                    "Initiate a login/auth flow for a domain via Hydra's login "
                    "orchestrator."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "domain": {
                            "type": "string",
                            "description": "Domain to authenticate against",
                        },
                        "credentials_ref": {
                            "type": "string",
                            "description": (
                                "Name of a credential already stored in the Hydra vault "
                                "for this domain (e.g. via SecurityVault.set_secret), used "
                                "as the password field. An optional companion "
                                "'{credentials_ref}_username' vault entry supplies the "
                                "username field. Required -- hydra_auth_connect never "
                                "accepts a plaintext secret as an MCP argument."
                            ),
                        },
                        "session": _SESSION_KEY_PROPERTY,
                    },
                    "required": ["domain"],
                },
            },
            {
                "name": "hydra_approve",
                "description": (
                    "Continue or cancel a run that paused for a person. Financial "
                    "and destructive actions can only be approved by the person "
                    "themselves on Hydra's approval page: this tool cannot approve "
                    "them. After they have, call it with approve=true to continue; "
                    "approve=false cancels. For an 'mfa' pause, pass the person's "
                    "one-time code as mfa_code. Use the resume_id from the "
                    "'pending_human' result."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session": _SESSION_KEY_PROPERTY,
                        "resume_id": {
                            "type": "string",
                            "description": "The resume_id from the pending_human result.",
                        },
                        "approve": {
                            "type": "boolean",
                            "description": (
                                "True to continue (financial/destructive: only takes "
                                "effect once the person has approved); False to cancel."
                            ),
                        },
                        "mfa_code": {
                            "type": "string",
                            "description": "MFA/one-time code, when the pause kind is 'mfa'.",
                        },
                    },
                    "required": ["session", "approve"],
                },
            },
            {
                "name": "hydra_run",
                "description": (
                    "Run a goal end-to-end (mount+plan+execute+verify) with "
                    "an optional target; the goal-first Hydra run contract. "
                    "When the goal needs SEVERAL sources and more than one "
                    "destination resolves, Hydra fans out into one independent "
                    "sub-run per destination (max 3) and merges them: `answer` "
                    "attributes each value to its host, `destinations` lists "
                    "every destination run, `steps` is the TOTAL, and "
                    "`route_plan.failed_destinations` names any that failed -- "
                    "a run can be completed with a good PARTIAL answer and a "
                    "failed source listed there, so check it. `max_steps` "
                    "applies per sub-run; `wall_budget_seconds` is one shared "
                    "deadline for the whole fan-out."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "goal": {"type": "string"},
                        "target": {
                            "type": "string",
                            "description": (
                                "Optional destination URL or domain. Omit it when "
                                "Hydra should resolve a suitable destination from the goal. "
                                "Naming a target also opts OUT of fan-out: an explicit "
                                "destination is always run on its own."
                            ),
                        },
                        "max_steps": {"type": "integer"},
                    },
                    "required": ["goal"],
                },
            },
            {
                "name": "hydra_open_preview",
                "description": (
                    "Open a short-lived, local-only live view of the mounted Hydra "
                    "browser for direct human inspection or finalization."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session": _SESSION_KEY_PROPERTY,
                        "ttl_seconds": {
                            "type": "integer",
                            "minimum": 30,
                            "maximum": 3600,
                        },
                    },
                    "required": [],
                },
                "_meta": {
                    "ui": {"resourceUri": _PREVIEW_UI_URI},
                    "openai/outputTemplate": _PREVIEW_UI_URI,
                },
            },
            {
                "name": "hydra_preview_status",
                "description": "Read redaction-safe status for a Hydra preview lease.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session": _SESSION_KEY_PROPERTY,
                        "lease_id": {"type": "string"},
                    },
                    "required": ["lease_id"],
                },
            },
            {
                "name": "hydra_close_preview",
                "description": "Close a Hydra preview lease owned by the mounted session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session": _SESSION_KEY_PROPERTY,
                        "lease_id": {"type": "string"},
                    },
                    "required": ["lease_id"],
                },
            },
            # DATA VERBS -- parity with the SDK and CLI. Measured: scrape,
            # extract, crawl, map and diff existed on the SDK and were
            # unreachable over MCP, so a Claude Code or Codex user saw a smaller
            # Hydra than a Python user -- which nobody reports as a bug, they
            # just conclude the capability is absent.
            {
                "name": "hydra_scrape",
                "description": (
                    "Fetch one URL as structured content, without a browser where "
                    "possible. Returns the requested formats."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "formats": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "markdown | prose | links | metadata | html",
                        },
                        "authenticated": {"type": "boolean"},
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_extract",
                "description": "Extract typed fields from one URL against a JSON schema.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "schema": {
                            "type": "object",
                            "description": "JSON schema of the fields wanted.",
                        },
                        "prompt": {"type": "string"},
                        "authenticated": {"type": "boolean"},
                    },
                    "required": ["target", "schema"],
                },
            },
            {
                "name": "hydra_crawl",
                "description": "Follow links under a root URL and return their content.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "limit": {"type": "integer"},
                        "max_depth": {"type": "integer"},
                        "same_domain": {"type": "boolean"},
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_map",
                "description": "Enumerate the URLs reachable under a root URL.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "limit": {"type": "integer"},
                        "same_domain": {"type": "boolean"},
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_diff",
                "description": "Compare a URL against its last recorded snapshot.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"target": {"type": "string"}},
                    "required": ["target"],
                },
            },
            # ARCHIVE VERBS -- a permanent local history of a page, and the
            # reads over it. The snapshot cache behind `hydra_diff` keeps one
            # body per domain and expires it; these keep every version.
            {
                "name": "hydra_archive_page",
                "description": (
                    "Capture a URL into the permanent local content archive. "
                    "Every distinct body is kept, so a later question about what "
                    "the page used to say has an answer."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "pinned": {
                            "type": "boolean",
                            "description": "Exempt this version from eviction.",
                        },
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_pin_version",
                "description": (
                    "Exempt an archived version of a URL from eviction, or release "
                    "it. Defaults to the newest archived version."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "content_hash": {"type": "string"},
                        "pinned": {"type": "boolean"},
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_changelog",
                "description": (
                    "Every recorded change to an archived URL, oldest first, each "
                    "with its unified diff and a changed-lines ratio separating a "
                    "trivial tweak from a redesign."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["target"],
                },
            },
            {
                "name": "hydra_recall",
                "description": (
                    "What an archived URL said at a past moment. Reports a miss "
                    "rather than substituting the current body."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "at": {
                            "type": "string",
                            "description": "ISO-8601 timestamp or epoch seconds.",
                        },
                    },
                    "required": ["target", "at"],
                },
            },
            {
                "name": "hydra_compare_pages",
                "description": "Diff two URLs against each other directly (both fetched now).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "other": {"type": "string"},
                    },
                    "required": ["target", "other"],
                },
            },
            {
                "name": "hydra_watch_pages",
                "description": (
                    "Check a LIST of URLs for changes in one request; reports which "
                    "ones really changed, ignoring re-rendered timestamps."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "targets": {"type": "array", "items": {"type": "string"}},
                        "max_urls": {"type": "integer"},
                        "concurrency": {"type": "integer"},
                    },
                    "required": ["targets"],
                },
            },
            {
                "name": "hydra_wayback",
                "description": (
                    "Read a URL from the Wayback Machine at a timestamp; with a "
                    "second timestamp, diff the two captures."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string"},
                        "timestamp": {
                            "type": "string",
                            "description": "Wayback timestamp, e.g. 20200101.",
                        },
                        "second_timestamp": {"type": "string"},
                    },
                    "required": ["target", "timestamp"],
                },
            },
        ]]

    def list_current_tools(self) -> List[Dict[str, Any]]:
        """Return static tools plus synthesized JIT tools for the active session."""
        tools = self.static_tools()
        if self.default_session_id:
            tools.extend(self.adapter.format_tools(self.default_session_id))
        return tools

    def list_current_resources(self) -> List[Dict[str, Any]]:
        """Return read-only MCP resources for the current Hydra runtime state."""
        resources = [
            {
                "uri": "hydra://hydra/capabilities",
                "name": "Hydra MCP capabilities",
                "description": (
                    "Redaction-safe summary of the live Hydra MCP engine and "
                    "available protocol surfaces."
                ),
                "mimeType": "application/json",
            },
            {
                "uri": "hydra://hydra/tools/static",
                "name": "Hydra static tools",
                "description": "Static MCP tools available before a page is compiled.",
                "mimeType": "application/json",
            },
            {
                "uri": _PREVIEW_UI_URI,
                "name": "Hydra secure browser preview",
                "description": (
                    "MCP Apps component for a local-only, user-controlled Hydra "
                    "browser handoff."
                ),
                "mimeType": "text/html;profile=mcp-app",
            },
        ]

        if self._current_session() is None:
            return resources

        resources.extend(
            [
                {
                    "uri": "hydra://session/current",
                    "name": "Current Hydra session",
                    "description": (
                        "Redaction-safe session metadata for the currently "
                        "mounted web destination."
                    ),
                    "mimeType": "application/json",
                },
                {
                    "uri": "hydra://session/current/tools",
                    "name": "Current Hydra tool catalog",
                    "description": (
                        "The static and synthesized MCP tools currently exposed "
                        "for this Hydra session."
                    ),
                    "mimeType": "application/json",
                },
                {
                    "uri": "hydra://session/current/capabilities",
                    "name": "Current Hydra capability catalog",
                    "description": (
                        "Canonical web capability IR for the mounted site, "
                        "including source type, side-effect class, verifier, "
                        "and fallback policy."
                    ),
                    "mimeType": "application/json",
                },
                {
                    "uri": "hydra://session/current/route-plan",
                    "name": "Current Hydra route plan",
                    "description": (
                        "Structured-first route ordering and fallback reasons "
                        "for the mounted capability catalog."
                    ),
                    "mimeType": "application/json",
                },
                {
                    "uri": "hydra://session/current/tool-catalog-events",
                    "name": "Hydra tool catalog events",
                    "description": (
                        "Redaction-safe revisions emitted when the synthesized "
                        "tool catalog changed."
                    ),
                    "mimeType": "application/json",
                },
            ]
        )
        for tool in self.list_current_tools():
            name = str(tool.get("name") or "").strip()
            if not name:
                continue
            resources.append(
                {
                    "uri": f"hydra://session/current/tools/{quote(name, safe='')}",
                    "name": f"Hydra tool: {name}",
                    "description": f"Schema and description for MCP tool {name}.",
                    "mimeType": "application/json",
                }
            )
        return resources

    def _paginate(
        self,
        items: List[Dict[str, Any]],
        cursor: Optional[str],
        page_size: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Return one MCP cursor-paginated page plus the next opaque cursor.

        ``cursor`` is an opaque, stable-ordering offset token minted by
        ``_encode_cursor``/decoded by ``_decode_cursor``; unknown or missing
        cursors start from the beginning. ``page_size`` defaults to
        ``_DEFAULT_PAGE_SIZE`` -- high enough that today's catalogs (well
        under the default) fit on one page with no ``nextCursor``, so
        existing callers that read the full list in one shot see identical
        behavior. Only truly truncated results emit a non-``None`` cursor.
        """
        size = page_size if page_size is not None else _DEFAULT_PAGE_SIZE
        if size <= 0:
            size = _DEFAULT_PAGE_SIZE
        offset = _decode_cursor(cursor)
        page = items[offset : offset + size]
        next_offset = offset + size
        next_cursor = _encode_cursor(next_offset) if next_offset < len(items) else None
        return page, next_cursor

    def poll_tool_catalog_events(
        self,
        after_revision: int = 0,
    ) -> List[ToolCatalogEvent]:
        """Return redaction-safe tool-catalog events after ``after_revision``."""
        return [
            event
            for event in self._tool_catalog_events
            if event.revision > after_revision
        ]

    def sync_tool_catalog(self, reason: str) -> Optional[ToolCatalogEvent]:
        """Record a list-changed event when the visible tool catalog changed."""
        tools = self.list_current_tools()
        fingerprint = self._fingerprint_tools(tools)
        if fingerprint == self._tool_catalog_fingerprint:
            return None

        self._tool_catalog_fingerprint = fingerprint
        self.tool_catalog_revision += 1
        event = ToolCatalogEvent(
            revision=self.tool_catalog_revision,
            session_id=self.default_session_id,
            reason=reason,
            tool_count=len(tools),
        )
        self._tool_catalog_events.append(event)
        return event

    def sync_resource_catalog(self, reason: str) -> bool:
        """Return true when the visible MCP resource list changed."""
        del reason  # Kept for call-site symmetry and future diagnostics.
        resources = self.list_current_resources()
        fingerprint = self._fingerprint_resources(resources)
        if fingerprint == self._resource_catalog_fingerprint:
            return False
        self._resource_catalog_fingerprint = fingerprint
        self.resource_catalog_revision += 1
        return True

    async def process_line(self, line: str) -> List[str]:
        """Process a JSON-RPC line and return encoded response lines."""
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            return [
                json.dumps(
                    self._error_response(
                        None,
                        -32700,
                        f"Parse error: {exc}",
                    )
                )
            ]

        messages = await self.process_request(request)
        return [json.dumps(message, default=str) for message in messages]

    async def process_request(self, request: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Process one MCP JSON-RPC request and return ordered messages."""
        return [message async for message in self.process_request_stream(request)]

    async def process_request_stream(
        self,
        request: Dict[str, Any],
    ) -> AsyncIterator[Dict[str, Any]]:
        """Process one MCP request and yield ordered messages as they are ready."""
        if not isinstance(request, dict):
            yield self._error_response(None, -32600, "Invalid Request")
            return

        method = request.get("method")
        req_id = request.get("id")
        params = request.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            yield self._error_response(req_id, -32602, "Invalid params")
            return

        try:
            if method is None and req_id is not None and req_id in self._pending_elicitations:
                # A client reply to a server-initiated ``elicitation/create``
                # is a plain JSON-RPC response (``id`` + ``result``/``error``,
                # no ``method``). Resolve the matching in-flight ``_elicit``
                # await instead of falling through to "Method not found".
                self._resolve_pending_elicitation(req_id, request)
                return

            if method == "ping":
                yield self._response(req_id, {})
                return

            if method == "initialize":
                requested_version = params.get("protocolVersion")
                self.protocol_version = negotiate_protocol_version(
                    requested_version if isinstance(requested_version, str) else None
                )
                capabilities = self.adapter.get_server_capabilities(self.protocol_version)
                capabilities.setdefault("capabilities", {})["resources"] = {
                    "listChanged": True,
                    "subscribe": True,
                }
                capabilities.setdefault("capabilities", {})["prompts"] = {
                    "listChanged": False,
                }
                yield self._response(
                    req_id,
                    capabilities,
                )
                return

            if method == "prompts/list":
                yield self._response(req_id, {"prompts": self.list_prompts()})
                return

            if method == "prompts/get":
                prompt_result = self._get_prompt_response(params)
                if "error" in prompt_result:
                    error = prompt_result["error"]
                    yield self._error_response(
                        req_id,
                        error["code"],
                        error["message"],
                        data=error.get("data"),
                    )
                    return
                yield self._response(req_id, prompt_result["result"])
                return

            if method == "tools/list":
                cursor = params.get("cursor") if isinstance(params.get("cursor"), str) else None
                page, next_cursor = self._paginate(
                    self.list_current_tools(), cursor, page_size=self.page_size
                )
                result: Dict[str, Any] = {"tools": page}
                if next_cursor is not None:
                    result["nextCursor"] = next_cursor
                yield self._response(req_id, result)
                return

            if method == "resources/list":
                cursor = params.get("cursor") if isinstance(params.get("cursor"), str) else None
                page, next_cursor = self._paginate(
                    self.list_current_resources(), cursor, page_size=self.page_size
                )
                result = {"resources": page}
                if next_cursor is not None:
                    result["nextCursor"] = next_cursor
                yield self._response(req_id, result)
                return

            if method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri.strip():
                    yield self._error_response(
                        req_id,
                        -32602,
                        "Missing required parameter: uri",
                    )
                    return
                if uri == _PREVIEW_UI_URI:
                    yield self._response(
                        req_id,
                        {
                            "contents": [
                                {
                                    "uri": _PREVIEW_UI_URI,
                                    "mimeType": "text/html;profile=mcp-app",
                                    "text": render_mcp_app_ui(),
                                    "_meta": {
                                        "ui": {
                                            "csp": {
                                                "connectDomains": [
                                                    "http://127.0.0.1:*",
                                                    "ws://127.0.0.1:*",
                                                ]
                                            },
                                            "prefersBorder": False,
                                        }
                                    },
                                }
                            ]
                        },
                    )
                    return
                resource_payload = self._read_resource(uri)
                if resource_payload is None:
                    yield self._error_response(
                        req_id,
                        -32002,
                        "Resource not found",
                        data={"uri": uri},
                    )
                    return
                yield self._response(
                    req_id,
                    {
                        "contents": [
                            {
                                "uri": uri,
                                "mimeType": "application/json",
                                "text": json.dumps(
                                    redact_secrets(resource_payload),
                                    indent=2,
                                    sort_keys=True,
                                    default=str,
                                ),
                            }
                        ]
                    },
                )
                return

            if method == "resources/subscribe":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri.strip():
                    yield self._error_response(
                        req_id,
                        -32602,
                        "Missing required parameter: uri",
                    )
                    return
                fingerprint = self._resource_content_fingerprint(uri)
                if fingerprint is None:
                    yield self._error_response(
                        req_id,
                        -32002,
                        "Resource not found",
                        data={"uri": uri},
                    )
                    return
                self._resource_subscriptions[uri] = fingerprint
                yield self._response(req_id, {})
                return

            if method == "resources/unsubscribe":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri.strip():
                    yield self._error_response(
                        req_id,
                        -32602,
                        "Missing required parameter: uri",
                    )
                    return
                self._resource_subscriptions.pop(uri, None)
                yield self._response(req_id, {})
                return

            if method == "tools/call":
                progress_token = self._progress_token(params) if req_id is not None else None
                tool_label = self._tool_label(params)
                # Always create the event queue (not just when a progress
                # token or info logging is active): it is also the sink an
                # in-flight tool call uses to deliver a mid-call
                # ``elicitation/create`` request (Task 11 Wave 2), which must
                # reach the caller regardless of progress/logging settings.
                phase_queue: asyncio.Queue = asyncio.Queue()
                progress_state = {"last": 0}
                log_start = self._log_notification(
                    "info",
                    {
                        "event": "tool_call_started",
                        "request_id": req_id,
                        "session_id": self.default_session_id,
                        "tool": tool_label,
                        "tool_catalog_revision": self.tool_catalog_revision,
                    },
                )
                if log_start is not None:
                    yield log_start
                if progress_token is not None:
                    yield self._progress_notification(
                        progress_token,
                        1,
                        f"Hydra started tool call: {tool_label}",
                    )
                    progress_state["last"] = 1
                # Only thread a progress_callback down into the tool/adapter
                # call when something will actually consume progress events
                # (a progress token or info-level logging) -- preserves the
                # exact kwargs tools like hydra_execute forward to the SDK.
                # The queue itself is still always polled below so an
                # elicitation request (pushed via ``_elicit_push``, not this
                # callback) is delivered regardless.
                tool_coro = self._process_tool_call(
                    req_id,
                    params,
                    progress_callback=(
                        self._phase_event_callback(phase_queue)
                        if progress_token is not None or self._should_log("info")
                        else None
                    ),
                )
                self._elicit_sinks.append(phase_queue)
                messages = []
                run_task = asyncio.create_task(
                    self._run_cancellable(req_id, tool_coro)
                )
                phase_task: Optional[asyncio.Task[Any]] = asyncio.create_task(
                    phase_queue.get()
                )
                try:
                    while True:
                        wait_for = {run_task}
                        if phase_task is not None:
                            wait_for.add(phase_task)
                        done, _pending = await asyncio.wait(
                            wait_for,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if phase_task is not None and phase_task in done:
                            event = phase_task.result()
                            for notification in self._drain_tool_call_event(
                                event,
                                progress_token=progress_token,
                                req_id=req_id,
                                tool_label=tool_label,
                                progress_state=progress_state,
                            ):
                                yield notification
                            phase_task = asyncio.create_task(phase_queue.get())
                        if run_task in done:
                            if phase_task is not None and not phase_task.done():
                                phase_task.cancel()
                            messages = run_task.result()
                            while not phase_queue.empty():
                                event = phase_queue.get_nowait()
                                for notification in self._drain_tool_call_event(
                                    event,
                                    progress_token=progress_token,
                                    req_id=req_id,
                                    tool_label=tool_label,
                                    progress_state=progress_state,
                                ):
                                    yield notification
                            break
                finally:
                    if not run_task.done():
                        run_task.cancel()
                    if phase_task is not None and not phase_task.done():
                        phase_task.cancel()
                    self._elicit_sinks.pop()
                approval_notes = await self._announce_person_pauses()
                if progress_token is not None and messages:
                    yield self._progress_notification(
                        progress_token,
                        100,
                        f"Hydra completed tool call: {tool_label}",
                    )
                log_complete = self._log_notification(
                    "info",
                    {
                        "event": "tool_call_completed",
                        "request_id": req_id,
                        "session_id": self.default_session_id,
                        "tool": tool_label,
                        "tool_catalog_revision": self.tool_catalog_revision,
                        "message_count": len(messages),
                    },
                )
                if log_complete is not None:
                    yield log_complete
                for message in messages:
                    response = self._normalize_tool_response(message)
                    content = (response.get("result") or {}).get("content")
                    if isinstance(content, list):
                        content.extend({"type": "text", "text": note} for note in approval_notes)
                    yield response
                return

            if method == "notifications/cancelled":
                self._cancel_inflight_request(params)
                return

            if method == "logging/setLevel":
                level = params.get("level")
                if not isinstance(level, str) or level not in MCP_LOG_LEVELS:
                    yield self._error_response(
                        req_id,
                        -32602,
                        "Unsupported logging level",
                    )
                    return
                self.logging_level = level
                yield self._response(req_id, {})
                return

            # Client lifecycle notifications are one-way; ignore them silently.
            if req_id is None:
                return

            yield self._error_response(req_id, -32601, "Method not found")
        except Exception as exc:
            logger.exception("MCP engine failed to process %s", method)
            if req_id is None:
                return
            yield self._error_response(req_id, -32603, str(exc))

    async def _run_cancellable(
        self,
        req_id: Any,
        coro: Any,
    ) -> List[Dict[str, Any]]:
        if req_id is None or not self._is_hashable_request_id(req_id):
            return await coro

        if req_id in self._inflight_requests:
            return [
                self._error_response(
                    req_id,
                    -32600,
                    "Request id is already in progress.",
                )
            ]

        task = asyncio.create_task(coro)
        self._inflight_requests[req_id] = task
        try:
            return await task
        except asyncio.CancelledError:
            if req_id in self._client_cancelled_requests:
                return []
            raise
        finally:
            self._inflight_requests.pop(req_id, None)
            self._client_cancelled_requests.discard(req_id)

    def _cancel_inflight_request(self, params: Dict[str, Any]) -> None:
        request_id = params.get("requestId")
        if not self._is_hashable_request_id(request_id):
            return
        task = self._inflight_requests.get(request_id)
        if task is None or task.done():
            return
        self._client_cancelled_requests.add(request_id)
        task.cancel()

    async def _process_tool_call(
        self,
        req_id: Any,
        params: Dict[str, Any],
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[Dict[str, Any]]:
        tool_name = params.get("name")
        if "name" not in params or tool_name is None:
            return [
                self._response(
                    req_id,
                    self._tool_error("Missing required parameter: name"),
                )
            ]
        if not isinstance(tool_name, str) or not tool_name.strip():
            return [
                self._response(
                    req_id,
                    self._tool_error("Tool name must be a non-empty string."),
                )
            ]

        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return [
                self._response(
                    req_id,
                    self._tool_error("Tool arguments must be an object."),
                )
            ]

        # Task 11 Wave 2: when the caller does not pass an explicit
        # ``arguments["session"]`` key, fall back to
        # ``params["_meta"]["mcpSessionId"]`` as an implicit multi-session
        # key -- mirroring the existing ``_meta.progressToken`` convention so
        # a transport that already tracks an MCP-level session id gets
        # multi-session support without every call needing an explicit key.
        if "session" not in arguments:
            meta = params.get("_meta")
            meta_session_id = meta.get("mcpSessionId") if isinstance(meta, dict) else None
            if isinstance(meta_session_id, str) and meta_session_id.strip():
                arguments = dict(arguments)
                arguments["session"] = meta_session_id.strip()

        paused = self._refuse_while_awaiting_person(tool_name, arguments)
        if paused is not None:
            return [self._response(req_id, paused)]

        if tool_name == "navigate":
            target = arguments.get("target")
            if not target:
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: target"),
                    )
                ]
            try:
                message = await self.handle_navigate(str(target))
                result = {
                    "content": [{"type": "text", "text": message}],
                    "isError": False,
                }
                return self._with_optional_list_changed(
                    [self._response(req_id, result)],
                    reason="navigate",
                )
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(exc)))]

        if tool_name == "hydra_mount":
            target = arguments.get("target")
            if not target:
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: target"),
                    )
                ]
            session_key, session_key_error = self._explicit_session_key(arguments)
            if session_key_error is not None:
                return [self._response(req_id, session_key_error)]
            try:
                prior_session_id = (
                    self.session_registry.get(session_key) if session_key else self.default_session_id
                )
                if prior_session_id:
                    with contextlib.suppress(Exception):
                        await self.sdk.close_session(prior_session_id)
                result = await self.sdk.mount(
                    str(target),
                    # A caller that omits a goal wants the whole auto-compiled
                    # catalog, not a browser walk. "explore" is the planner's
                    # no-filter sentinel (sdk.py); the old descriptive sentence
                    # shared no vocabulary with any tool, so the planner
                    # GOAL_MISMATCH-rejected the entire structured session and
                    # fell back to a browser that fails on robots.txt -- i.e.
                    # the single most natural MCP call (mount, no goal) failed.
                    goal=(
                        arguments["goal"].strip()
                        if isinstance(arguments.get("goal"), str) and arguments["goal"].strip()
                        else "explore"
                    ),
                    credentials=(
                        arguments.get("credentials")
                        if isinstance(arguments.get("credentials"), dict)
                        else None
                    ),
                )
                mounted_session_id = result.get("session_id")
                if not isinstance(mounted_session_id, str) or not mounted_session_id:
                    raise RuntimeError("Hydra mount returned no session_id")
                if session_key:
                    self.session_registry[session_key] = mounted_session_id
                else:
                    self.default_session_id = mounted_session_id
                payload = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, default=str),
                        }
                    ],
                    "isError": False,
                }
                return self._with_optional_list_changed(
                    [self._response(req_id, payload)],
                    reason="hydra_mount",
                )
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(exc)))]

        if tool_name == "hydra_probe":
            target = arguments.get("target")
            if not target:
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: target"),
                    )
                ]
            session_key, session_key_error = self._explicit_session_key(arguments)
            if session_key_error is not None:
                return [self._response(req_id, session_key_error)]
            try:
                prior_session_id = (
                    self.session_registry.get(session_key) if session_key else self.default_session_id
                )
                if prior_session_id:
                    with contextlib.suppress(Exception):
                        await self.sdk.close_session(prior_session_id)
                result = await self.sdk.probe(
                    str(target),
                    # "probe capabilities" is the planner's no-filter sentinel
                    # (see the mount goal note above / sdk.py).
                    goal=(
                        arguments["goal"].strip()
                        if isinstance(arguments.get("goal"), str) and arguments["goal"].strip()
                        else "probe capabilities"
                    ),
                    credentials=(
                        arguments.get("credentials")
                        if isinstance(arguments.get("credentials"), dict)
                        else None
                    ),
                )
                probed_session_id = result.get("session_id")
                if not isinstance(probed_session_id, str) or not probed_session_id:
                    raise RuntimeError("Hydra probe returned no session_id")
                if session_key:
                    self.session_registry[session_key] = probed_session_id
                else:
                    self.default_session_id = probed_session_id
                payload = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(redact_secrets(result), default=str),
                        }
                    ],
                    "isError": False,
                }
                return self._with_optional_list_changed(
                    [self._response(req_id, payload)],
                    reason="hydra_probe",
                )
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(exc)))]

        if tool_name == "hydra_refresh":
            target_session_id, target_error = self._resolve_target_session_id(arguments)
            if target_error is not None:
                return [self._response(req_id, target_error)]
            if not target_session_id:
                return [
                    self._response(
                        req_id,
                        self._tool_error("You must call 'hydra_mount' or 'navigate' first."),
                    )
                ]
            try:
                result = await self.sdk.refresh(target_session_id)
                payload = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, default=str),
                        }
                    ],
                    "isError": False,
                }
                return self._with_optional_list_changed(
                    [self._response(req_id, payload)],
                    reason="hydra_refresh",
                )
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(exc)))]

        if tool_name == "hydra_call_tool":
            target_session_id, target_error = self._resolve_target_session_id(arguments)
            if target_error is not None:
                return [self._response(req_id, target_error)]
            if not target_session_id:
                return [
                    self._response(
                        req_id,
                        self._tool_error("You must call 'hydra_mount' or 'navigate' first."),
                    )
                ]
            requested_tool = arguments.get("tool_name") or arguments.get("name")
            if not isinstance(requested_tool, str) or not requested_tool.strip():
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: tool_name"),
                    )
                ]
            try:
                result = await self.sdk.call_tool(
                    target_session_id,
                    requested_tool.strip(),
                    arguments.get("arguments") if isinstance(arguments.get("arguments"), dict) else {},
                )
                payload = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, default=str),
                        }
                    ],
                    "isError": False,
                }
                return self._with_optional_list_changed(
                    [self._response(req_id, payload)],
                    reason=f"hydra_call_tool:{requested_tool}",
                )
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(exc)))]

        if tool_name == "hydra_inspect_session":
            target_session_id, target_error = self._resolve_target_session_id(arguments)
            if target_error is not None:
                return [self._response(req_id, target_error)]
            session = (
                self.sdk.kernel.sessions.get(target_session_id) if target_session_id else None
            )
            if not isinstance(session, dict):
                return [
                    self._response(
                        req_id,
                        self._tool_error("No Hydra session is currently mounted."),
                    )
                ]
            payload = {
                "session": self._session_resource_payload(session, session_id=target_session_id),
                "capabilities": self._public_capabilities(session, session_id=target_session_id),
                "route_plan": session.get("route_plan"),
            }
            return [
                self._response(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(redact_secrets(payload), default=str),
                            }
                        ],
                        "isError": False,
                    },
                )
            ]

        if tool_name == "hydra_memory":
            action = str(arguments.get("action") or "").strip().lower()
            domain_value = arguments.get("domain")
            domain = str(domain_value).strip() if domain_value is not None else None
            if action not in {"stats", "export", "forget"}:
                return [
                    self._response(
                        req_id,
                        self._tool_error("hydra_memory action must be one of: stats, export, forget"),
                    )
                ]
            if action in {"export", "forget"} and not domain:
                return [
                    self._response(
                        req_id,
                        self._tool_error("hydra_memory action requires domain for export and forget"),
                    )
                ]
            try:
                if action == "stats":
                    payload = {"stats": self.sdk.memory.stats(domain)}
                elif action == "export":
                    payload = {"bundle": self.sdk.memory.export(domain or "")}
                else:
                    self.sdk.memory.forget(domain or "")
                    payload = {
                        "status": "forgotten",
                        "domain": domain,
                        "stats": self.sdk.memory.stats(domain),
                    }
                return [
                    self._response(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(redact_secrets(payload), default=str),
                                }
                            ],
                            "isError": False,
                        },
                    )
                ]
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(exc)))]

        if tool_name == "hydra_compile":
            url = arguments.get("url")
            if not url:
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: url"),
                    )
                ]
            goal = arguments.get("goal")
            try:
                result = await self.sdk.compile(
                    str(url),
                    goal=goal if isinstance(goal, str) and goal.strip() else None,
                )
                payload = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(redact_secrets(result), default=str),
                        }
                    ],
                    "isError": False,
                }
                return [self._response(req_id, payload)]
            except Exception as exc:
                return [
                    self._response(
                        req_id, self._tool_error(str(redact_secrets(exc)))
                    )
                ]

        if tool_name == "hydra_search_tools":
            goal = arguments.get("goal")
            if not isinstance(goal, str) or not goal.strip():
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: goal"),
                    )
                ]
            limit = arguments.get("limit")
            limit_value: Optional[int] = None
            if limit is not None:
                try:
                    limit_value = int(limit)
                except (TypeError, ValueError):
                    return [
                        self._response(
                            req_id,
                            self._tool_error("limit must be an integer"),
                        )
                    ]
                if limit_value < 1:
                    return [
                        self._response(
                            req_id,
                            self._tool_error("limit must be >= 1"),
                        )
                    ]
            try:
                catalog = self._searchable_capability_catalog()
                goal_tokens = tokenise_goal(goal)
                ranked = sorted(
                    catalog,
                    key=lambda item: relevance_score(item, goal_tokens),
                    reverse=True,
                )
                if limit_value is not None:
                    ranked = ranked[:limit_value]
                payload = {"goal": goal, "results": ranked}
                return [
                    self._response(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(redact_secrets(payload), default=str),
                                }
                            ],
                            "isError": False,
                        },
                    )
                ]
            except Exception as exc:
                return [
                    self._response(
                        req_id, self._tool_error(str(redact_secrets(exc)))
                    )
                ]

        if tool_name == "hydra_import_mcp":
            app = arguments.get("app")
            app_name = str(app).strip() if isinstance(app, str) and app.strip() else None
            if self._mcp_app_bridge is None:
                from hydra_aci.mcp_app_bridge import MCPAppBridge, default_mcp_config_paths

                self._mcp_app_bridge = MCPAppBridge.from_config_paths(default_mcp_config_paths())
            try:
                report = await self._mcp_app_bridge.compile_available_capabilities_report()
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(redact_secrets(exc))))]

            if app_name is None:
                # No specific app requested: report every configured app's
                # compiled capabilities plus any typed trust/launch denials,
                # exactly as the bridge itself reports them.
                payload = {
                    "capabilities": report.capabilities,
                    "failures": [failure.to_safe_dict() for failure in report.failures],
                }
                return [
                    self._response(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(redact_secrets(payload), default=str),
                                }
                            ],
                            "isError": False,
                        },
                    )
                ]

            if app_name not in self._mcp_app_bridge.specs:
                return [
                    self._response(
                        req_id,
                        self._tool_error(
                            f"Unknown upstream MCP app: {app_name!r}. Configure it in an "
                            "MCP config file (see hydra_aci.mcp_app_bridge."
                            "default_mcp_config_paths) before importing."
                        ),
                    )
                ]

            failure = next(
                (item for item in report.failures if item.app_name == app_name), None
            )
            if failure is not None:
                # Never bypass trust: an untrusted/unapproved/invalid app
                # surfaces the bridge's own typed denial verbatim.
                return [
                    self._response(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(failure.to_safe_dict(), default=str),
                                }
                            ],
                            "isError": True,
                        },
                    )
                ]

            capabilities = [
                capability
                for capability in report.capabilities
                if isinstance(capability.get("meta"), dict)
                and isinstance(capability["meta"].get("mcp_app"), dict)
                and capability["meta"]["mcp_app"].get("server") == app_name
            ]
            payload = {"app": app_name, "capabilities": capabilities}
            return [
                self._response(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(redact_secrets(payload), default=str),
                            }
                        ],
                        "isError": False,
                    },
                )
            ]

        if tool_name == "hydra_auth_connect":
            domain = arguments.get("domain")
            if not isinstance(domain, str) or not domain.strip():
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: domain"),
                    )
                ]
            domain = domain.strip()

            # Task 11 Wave 2 (still real in Wave 3): a best-effort UX
            # confirmation ping through the elicitation round trip. This is
            # deliberately *not* a hard gate on the login attempt below --
            # the short bounded timeout exists so this call never hangs
            # when no client is attached (e.g. a direct engine-level test),
            # which means a genuine client rarely has a real chance to
            # answer before it elapses either. The actual authorization gate
            # is the vault-stored ``credentials_ref`` precondition: nothing
            # runs unless the caller already staged an explicit credential.
            await self._elicit(
                f"Confirm initiating a login/auth flow for {domain}?",
                {
                    "type": "object",
                    "properties": {"confirm": {"type": "boolean"}},
                    "required": ["confirm"],
                },
                timeout=0,
            )

            target_session_id, target_error = self._resolve_target_session_id(arguments)
            if target_error is not None:
                return [self._response(req_id, target_error)]
            if not target_session_id:
                return [
                    self._response(
                        req_id,
                        self._tool_error(
                            "No Hydra session is mounted for hydra_auth_connect. Call "
                            "hydra_mount for this domain first."
                        ),
                    )
                ]
            session = self.sdk.kernel.sessions.get(target_session_id)
            if not isinstance(session, dict):
                return [
                    self._response(
                        req_id,
                        self._tool_error(
                            "No Hydra session is mounted for hydra_auth_connect. Call "
                            "hydra_mount for this domain first."
                        ),
                    )
                ]
            enclave = session.get("enclave")
            page = getattr(enclave, "page", None) if enclave is not None else None
            if page is None:
                return [
                    self._response(
                        req_id,
                        self._tool_error(
                            "The mounted Hydra session has no live browser page for "
                            "hydra_auth_connect."
                        ),
                    )
                ]

            credentials_ref = arguments.get("credentials_ref")
            if not isinstance(credentials_ref, str) or not credentials_ref.strip():
                return [
                    self._response(
                        req_id,
                        self._tool_error(
                            "Missing required argument: credentials_ref (the name of a "
                            "credential already stored in the Hydra vault for this domain; "
                            "hydra_auth_connect never accepts a plaintext secret directly)."
                        ),
                    )
                ]
            credentials_ref = credentials_ref.strip()

            try:
                password_handle = self.sdk.vault.secret_handle(
                    credentials_ref,
                    domain=domain,
                    field_role="password",
                    session=target_session_id,
                )
            except KeyError:
                return [
                    self._response(
                        req_id,
                        self._tool_error(
                            f"No credential named {credentials_ref!r} is stored in the "
                            f"Hydra vault for domain {domain!r}. Store it first via "
                            "SecurityVault.set_secret before calling hydra_auth_connect."
                        ),
                    )
                ]
            credentials: Dict[str, Any] = {"password": password_handle}
            try:
                credentials["username"] = self.sdk.vault.get_secret(
                    f"{credentials_ref}_username",
                    domain=domain,
                    session=target_session_id,
                )
            except KeyError:
                pass

            camouflage = self.sdk._get_session_camouflage(target_session_id)
            try:
                result = await self._login_orchestrator.login(
                    session,
                    page,
                    domain,
                    credentials,
                    camouflage,
                    self.sdk.vault,
                    target_session_id,
                )
            except Exception as exc:
                return [self._response(req_id, self._tool_error(str(redact_secrets(exc))))]
            finally:
                del credentials

            success = bool(isinstance(result, dict) and result.get("success"))
            payload = {
                "domain": domain,
                "success": success,
                "authenticated": success,
                # Named to avoid "cookie"/"token" fragments that
                # redact_secrets()/_is_sensitive_key() treat as sensitive key
                # names -- this is a boolean status flag, never a secret
                # value, but the key name alone would otherwise trigger
                # redaction.
                "post_login_session_established": bool(
                    isinstance(result, dict) and result.get("cookies_captured")
                ),
            }
            return [
                self._response(
                    req_id,
                    {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(redact_secrets(payload), default=str),
                            }
                        ],
                        "isError": False,
                    },
                )
            ]

        if tool_name in {
            "hydra_open_preview",
            "hydra_preview_status",
            "hydra_close_preview",
        }:
            target_session_id, target_error = self._resolve_target_session_id(arguments)
            if target_error is not None:
                return [self._response(req_id, target_error)]
            if not target_session_id:
                return [
                    self._response(
                        req_id,
                        self._tool_error("No Hydra session is currently mounted."),
                    )
                ]
            session = self.sdk.kernel.sessions.get(target_session_id)
            if not isinstance(session, dict):
                return [
                    self._response(
                        req_id,
                        self._tool_error("No Hydra session is currently mounted."),
                    )
                ]

            if tool_name == "hydra_open_preview":
                ttl_value = arguments.get("ttl_seconds", 300)
                if isinstance(ttl_value, bool):
                    return [
                        self._response(
                            req_id,
                            self._tool_error("ttl_seconds must be an integer from 30 to 3600."),
                        )
                    ]
                try:
                    ttl_seconds = int(ttl_value)
                except (TypeError, ValueError):
                    return [
                        self._response(
                            req_id,
                            self._tool_error("ttl_seconds must be an integer from 30 to 3600."),
                        )
                    ]
                if not 30 <= ttl_seconds <= 3600:
                    return [
                        self._response(
                            req_id,
                            self._tool_error("ttl_seconds must be an integer from 30 to 3600."),
                        )
                    ]
                try:
                    server = await self._ensure_preview_server()
                    lease = self._preview_leases.create(
                        target_session_id,
                        str(session.get("run_id") or target_session_id),
                        self._preview_origin(session.get("target")),
                        ttl_seconds=ttl_seconds,
                    )
                    handoff_url = server.http_url(f"/handoff/{lease.lease_id}")
                    websocket_url = getattr(server, "websocket_url", None)
                    if callable(websocket_url):
                        component_url = websocket_url(lease.lease_id, lease.bearer_token)
                    else:
                        component_url = server.http_url(
                            f"/ws/{lease.lease_id}", token=lease.bearer_token
                        )
                    public = lease.to_public_dict()
                    public["handoff_url"] = handoff_url
                    result = {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Hydra secure preview is ready for direct user control."
                                ),
                            },
                            {
                                "type": "resource_link",
                                "uri": handoff_url,
                                "name": "Open Hydra secure handoff",
                                "mimeType": "text/html",
                            },
                        ],
                        "structuredContent": public,
                        "_meta": {"hydra/previewUrl": component_url},
                        "isError": False,
                    }
                    return [self._response(req_id, result)]
                except Exception as exc:
                    return [
                        self._response(req_id, self._tool_error(str(redact_secrets(exc))))
                    ]

            lease_id = arguments.get("lease_id")
            if not isinstance(lease_id, str) or not lease_id.strip():
                return [
                    self._response(
                        req_id,
                        self._tool_error("Missing required argument: lease_id"),
                    )
                ]
            try:
                if tool_name == "hydra_close_preview":
                    lease = self._preview_leases.cancel_for_session(
                        lease_id.strip(), target_session_id
                    )
                    public = lease.to_public_dict()
                else:
                    public = self._preview_leases.get_public(lease_id.strip())
                    if public.get("session_id") != target_session_id:
                        raise PermissionError(
                            "Preview lease does not belong to this session"
                        )
                return [
                    self._response(
                        req_id,
                        {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(public, default=str),
                                }
                            ],
                            "structuredContent": public,
                            "isError": False,
                        },
                    )
                ]
            except (KeyError, PermissionError, RuntimeError) as exc:
                return [
                    self._response(req_id, self._tool_error(str(redact_secrets(exc))))
                ]

        if tool_name == "hydra_approve":
            return [self._response(req_id, await self._resume_paused_run(arguments))]

        if tool_name == "hydra_run":
            result = await self.sdk.run(
                goal=arguments.get("goal", ""),
                target=arguments.get("target"),
                max_steps=arguments.get("max_steps", 10),
            )
            return [self._response(req_id, result)]

        # DATA VERBS -- routed to the SDK so an MCP client gets exactly what a
        # Python caller gets. Placed BEFORE the session-required check below,
        # because each takes its own target and needs no mounted session.
        if tool_name == "hydra_scrape":
            formats = arguments.get("formats") or [
                "markdown", "prose", "links", "metadata"
            ]
            scraped: Any = await self.sdk.scrape(
                arguments.get("target", ""),
                formats=tuple(formats),
                authenticated=bool(arguments.get("authenticated", False)),
            )
            return [self._response(req_id, scraped)]

        if tool_name == "hydra_extract":
            extracted: Any = await self.sdk.extract(
                arguments.get("target", ""),
                arguments.get("schema"),
                prompt=arguments.get("prompt"),
                authenticated=bool(arguments.get("authenticated", False)),
            )
            return [self._response(req_id, extracted)]

        if tool_name == "hydra_crawl":
            crawled: Any = await self.sdk.crawl(
                arguments.get("target", ""),
                limit=int(arguments.get("limit", 20)),
                max_depth=int(arguments.get("max_depth", 2)),
                same_domain=bool(arguments.get("same_domain", True)),
            )
            return [self._response(req_id, crawled)]

        if tool_name == "hydra_map":
            mapped: Any = await self.sdk.map(
                arguments.get("target", ""),
                limit=int(arguments.get("limit", 200)),
                same_domain=bool(arguments.get("same_domain", True)),
            )
            return [self._response(req_id, mapped)]

        if tool_name == "hydra_diff":
            diffed: Any = await self.sdk.diff(arguments.get("target", ""))
            return [self._response(req_id, diffed)]

        if tool_name == "hydra_archive_page":
            archived: Any = await self.sdk.archive_page(
                arguments.get("target", ""),
                pinned=bool(arguments.get("pinned", False)),
            )
            return [self._response(req_id, archived)]

        if tool_name == "hydra_pin_version":
            pinned_result: Any = self.sdk.pin_version(
                arguments.get("target", ""),
                arguments.get("content_hash"),
                pinned=bool(arguments.get("pinned", True)),
            )
            return [self._response(req_id, pinned_result)]

        if tool_name == "hydra_changelog":
            log: Any = self.sdk.changelog(
                arguments.get("target", ""), limit=arguments.get("limit"),
            )
            return [self._response(req_id, log)]

        if tool_name == "hydra_recall":
            recalled: Any = self.sdk.recall(
                arguments.get("target", ""), arguments.get("at", ""),
            )
            return [self._response(req_id, recalled)]

        if tool_name == "hydra_compare_pages":
            compared: Any = await self.sdk.compare_pages(
                arguments.get("target", ""), arguments.get("other", ""),
            )
            return [self._response(req_id, compared)]

        if tool_name == "hydra_watch_pages":
            watched: Any = await self.sdk.watch_pages(
                list(arguments.get("targets") or []),
                max_urls=int(arguments.get("max_urls", 20)),
                concurrency=int(arguments.get("concurrency", 4)),
            )
            return [self._response(req_id, watched)]

        if tool_name == "hydra_wayback":
            second_timestamp = arguments.get("second_timestamp")
            wayback: Any = (
                await self.sdk.wayback_compare(
                    arguments.get("target", ""),
                    str(arguments.get("timestamp", "")),
                    str(second_timestamp),
                )
                if second_timestamp
                else await self.sdk.wayback_snapshot(
                    arguments.get("target", ""), str(arguments.get("timestamp", "")),
                )
            )
            return [self._response(req_id, wayback)]

        if tool_name == "hydra_execute":
            result = await self.adapter.call_tool(
                self.default_session_id or "hydra-oneshot",
                tool_name,
                arguments,
                progress_callback=progress_callback,
            )
            return [self._response(req_id, result)]

        if not self.default_session_id:
            return [
                self._response(
                    req_id,
                    self._tool_error("You must call 'navigate' first."),
                )
            ]

        before = self._tool_catalog_fingerprint
        result = await self.adapter.call_tool(
            self.default_session_id,
            tool_name,
            arguments,
        )
        messages = [self._response(req_id, result)]
        if self._fingerprint_tools(self.list_current_tools()) != before:
            messages = self._with_optional_list_changed(
                messages,
                reason=f"tool:{tool_name}",
            )
        return messages

    # -- person-only approval ------------------------------------------------

    @staticmethod
    def _person_pause(session: Any) -> Optional[Dict[str, Any]]:
        """The session's pause when only the person may answer it.

        Every pause except an MFA one: for those the caller relays the person's
        own one-time code, which grants no approval.
        """
        record = session.get("_pending_human") if isinstance(session, dict) else None
        if not isinstance(record, dict):
            return None
        pending = record.get("pending")
        if pending is None or getattr(pending, "kind", None) is PendingKind.MFA:
            return None
        return record

    def _refuse_while_awaiting_person(
        self, tool_name: str, arguments: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        static = {tool["name"] for tool in self.static_tools()}
        if tool_name in static and tool_name not in _PAGE_ACTING_TOOLS:
            return None
        session_id = self.default_session_id
        if tool_name in static and tool_name != "navigate":
            session_id, error = self._resolve_target_session_id(arguments)
            if error is not None:
                return None  # the tool reports the unknown session itself
        sessions = self.sdk.kernel.sessions
        if not session_id or self._person_pause(sessions.get(session_id)) is None:
            return None
        return self._tool_error(
            "This session is paused until the person answers an approval request, so its "
            "page cannot be used. Call hydra_approve: approve=true once they have approved, "
            "approve=false to cancel."
        )

    async def _ask_person(self, session: Dict[str, Any], record: Dict[str, Any]) -> str:
        """Put the approval page in front of the person; return a note for the caller."""
        page = getattr(session.get("enclave"), "page", None)
        page_url, screenshot = "", None
        if page is not None:
            page_url = str(getattr(page, "url", "") or "")
            with contextlib.suppress(Exception):  # it only helps the person decide
                shot = await asyncio.wait_for(page.screenshot(type="jpeg", quality=70), 5)
                if isinstance(shot, (bytes, bytearray)):
                    screenshot = bytes(shot)
        resume_id = getattr(record.get("pending"), "resume_id", "")
        try:
            where = self.approval_gate.ask(record, page_url=page_url, screenshot=screenshot)
        except Exception as exc:  # noqa: BLE001 - the action simply stays paused
            logger.warning("Could not show the approval page (%s)", type(exc).__name__)
            return (
                "Hydra paused this action for the person but could not show its approval "
                "page. It stays paused; hydra_approve with approve=false cancels it."
            )
        return (
            "Only the person can approve this action. Tell them Hydra's approval link is "
            f"{where}. After they approve, call hydra_approve with approve=true and "
            f"resume_id={resume_id!r}; approve=false cancels."
        )

    async def _announce_person_pauses(self) -> List[str]:
        """Ask the person about every new pause; return notes for the caller."""
        sessions = getattr(getattr(self.sdk, "kernel", None), "sessions", None)
        if not isinstance(sessions, dict):
            return []
        pauses = [
            (session, record)
            for session in list(sessions.values())
            if (record := self._person_pause(session)) is not None
        ]
        self.approval_gate.retain(record for _session, record in pauses)
        return [
            await self._ask_person(session, record)
            for session, record in pauses
            if not self.approval_gate.has(record)
        ]

    async def _resume_paused_run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """``hydra_approve``: cancel, relay an MFA code, or continue what the person approved."""
        resume_id = arguments.get("resume_id")
        # A pause from hydra_run or a page tool is addressed by its resume_id.
        session_id = next(
            (
                key
                for key, session in self.sdk.kernel.sessions.items()
                if resume_id is not None
                and isinstance(session, dict)
                and isinstance(session.get("_pending_human"), dict)
                and getattr(session["_pending_human"].get("pending"), "resume_id", None)
                == resume_id
            ),
            None,
        )
        if session_id is None:
            session_id, error = self._resolve_target_session_id(arguments)
            if error is not None:
                return error
        if not session_id:
            return self._tool_error("No paused Hydra session to resume.")
        approve = bool(arguments.get("approve"))
        session = self.sdk.kernel.sessions.get(session_id)
        record = self._person_pause(session)
        if session is not None and record is not None and approve:
            pending = record["pending"]
            if resume_id is not None and resume_id != pending.resume_id:
                return {"status": "error", "error": "resume_id_mismatch", "session_id": session_id}
            decision = self.approval_gate.decision(record)
            if decision is None:
                return {
                    "status": "pending_human",
                    "approval": "waiting_for_person",
                    "kind": pending.kind.value,
                    "session_id": session_id,
                    "resume_id": pending.resume_id,
                    "pending_action": pending.to_dict(),
                    "message": await self._ask_person(session, record),
                }
            approve = decision == "approved"
            resume_id = pending.resume_id
        return await self.sdk.resume(
            session_id,
            approve=approve,
            resume_id=resume_id,
            mfa_code=arguments.get("mfa_code"),
        )

    async def handle_navigate(self, target: str) -> str:
        """Navigate to ``target`` and compile a fresh Hydra tool catalog."""
        if not self.default_session_id:
            self.default_session_id = self._session_id_factory()
            await self.sdk.kernel.create_session(
                self.default_session_id,
                target,
                "MCP Driven",
                "stealth",
            )

        session = self.sdk.kernel.sessions[self.default_session_id]
        session["include_control_primitives"] = True
        nav_result = await self.sdk.navigate(self.default_session_id, target)
        return (
            f"Successfully navigated to {nav_result['url']}. "
            "New JIT tools are now available."
        )

    async def shutdown(self) -> None:
        """Close the active Hydra session, preserving SDK terminal metadata."""
        teardown_failures: List[Tuple[str, str]] = []
        session_ids = {
            session_id
            for session_id in [self.default_session_id, *self.session_registry.values()]
            if session_id
        }
        for session_id in session_ids:
            self._preview_leases.close_session(session_id)
        if self._preview_server is not None:
            server, self._preview_server = self._preview_server, None
            try:
                await server.stop()
            except Exception as exc:  # noqa: BLE001 - continue closing sessions
                teardown_failures.append(("preview", exc.__class__.__name__))
        for session_id in session_ids:
            try:
                await self.sdk.close_session(session_id)
            except Exception as exc:  # noqa: BLE001 - attempt every session first
                teardown_failures.append((session_id, exc.__class__.__name__))
        self.approval_gate.close()
        if teardown_failures:
            owner, error_type = teardown_failures[0]
            raise RuntimeError(
                f"Hydra teardown failed for {owner} ({error_type}); "
                f"{len(teardown_failures)} cleanup operation(s) failed"
            )

    async def _ensure_preview_server(self) -> Any:
        if self._preview_server is None:
            server = self._preview_server_factory(self._preview_leases)
            await server.start()
            self._preview_server = server
        return self._preview_server

    async def _handle_preview_input(
        self,
        lease: Any,
        event: PreviewInputEvent,
    ) -> None:
        session = self.sdk.kernel.sessions.get(lease.session_id)
        if self._person_pause(session) is not None:
            # The caller holds the preview link; it must not click past the pause.
            raise ValueError("Preview input is off while an action awaits the person.")
        enclave = session.get("enclave") if isinstance(session, dict) else None
        page = getattr(enclave, "page", None) if enclave is not None else None
        if page is None:
            raise RuntimeError("The Hydra preview session has no live browser page.")
        if is_person_only_url(getattr(page, "url", "")):
            raise ValueError("The approval page is for the person only.")
        camouflage = self.sdk._get_session_camouflage(lease.session_id)
        apply_input = getattr(camouflage, "apply_preview_input", None)
        if not callable(apply_input):
            raise RuntimeError("The active H5 backend does not support preview input.")
        h5_event: Dict[str, Any]
        if event.kind == "pointer":
            h5_event = {
                "type": "pointer",
                "action": "click",
                "x": event.x,
                "y": event.y,
                "button": {0: "left", 1: "middle", 2: "right"}.get(
                    event.button, "left"
                ),
            }
        elif event.kind == "keyboard":
            if event.text is not None:
                h5_event = {"type": "keyboard", "action": "text", "text": event.text}
            else:
                h5_event = {
                    "type": "keyboard",
                    "action": "press",
                    "key": event.key or "",
                }
        elif event.kind == "scroll":
            h5_event = {
                "type": "scroll",
                "delta_x": event.delta_x,
                "delta_y": event.delta_y,
            }
        else:
            h5_event = {
                "type": "resize",
                "width": event.width,
                "height": event.height,
            }
        outcome = apply_input(page, h5_event)
        if inspect.isawaitable(outcome):
            await outcome

    async def _capture_preview_frame(self, lease: Any) -> Optional[PreviewFrame]:
        session = self.sdk.kernel.sessions.get(lease.session_id)
        enclave = session.get("enclave") if isinstance(session, dict) else None
        page = getattr(enclave, "page", None) if enclave is not None else None
        if page is None:
            return None
        screenshot = await page.screenshot(type="jpeg", quality=70)
        if not isinstance(screenshot, (bytes, bytearray)):
            return None
        viewport = getattr(page, "viewport_size", None) or {}
        sequence = self._preview_frame_sequences.get(lease.lease_id, 0) + 1
        self._preview_frame_sequences[lease.lease_id] = sequence
        return PreviewFrame(
            sequence=sequence,
            media_type="image/jpeg",
            data=bytes(screenshot),
            width=int(viewport.get("width") or 0),
            height=int(viewport.get("height") or 0),
        )

    @staticmethod
    def _preview_origin(target: Any) -> str:
        parsed = urlparse(str(target or ""))
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
        return "hydra://mounted-session"

    @staticmethod
    def _elicitation_request(
        elicit_id: Any,
        message: str,
        requested_schema: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Shape a server->client ``elicitation/create`` JSON-RPC request."""
        return {
            "jsonrpc": "2.0",
            "id": elicit_id,
            "method": "elicitation/create",
            "params": {"message": message, "requestedSchema": requested_schema},
        }

    def _elicit_push(self, request: Dict[str, Any]) -> None:
        """Deliver an ``elicitation/create`` request into the active
        ``tools/call`` message stream, if one is in flight.

        ``process_request_stream`` pushes the queue backing whichever
        ``tools/call`` it is currently draining onto ``self._elicit_sinks``
        (see the ``tools/call`` branch); when ``_elicit`` is exercised
        directly with no such call in flight (e.g. unit tests exercising the
        engine-level round trip), there is nothing to deliver into and the
        pending future registered by ``_elicit`` is simply resolved later
        (or timed out) without ever appearing in an ordered message stream.
        """
        if self._elicit_sinks:
            self._elicit_sinks[-1].put_nowait(
                {"__hydra_elicit__": True, "request": request}
            )

    def _resolve_pending_elicitation(self, req_id: Any, request: Dict[str, Any]) -> None:
        """Resolve the in-flight ``_elicit`` future matching ``req_id``.

        Called when a JSON-RPC message with no ``method`` (a plain response)
        arrives whose ``id`` matches an outstanding elicitation request. A
        response that arrives after the corresponding ``_elicit`` await
        already timed out and was popped is silently ignored (the future, if
        still present, may also already be done from that timeout).
        """
        future = self._pending_elicitations.get(req_id)
        if future is None or future.done():
            return
        if "error" in request:
            future.set_exception(RuntimeError(str(request.get("error"))))
        elif "result" in request:
            future.set_result(request.get("result"))
        else:
            future.set_result({"action": "decline", "content": {}})

    async def _elicit(
        self,
        message: str,
        requested_schema: Dict[str, Any],
        *,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Ask the client for structured input mid-tool-call.

        Registers a pending future keyed by a fresh elicitation id, emits the
        ``elicitation/create`` request into the active ``tools/call`` message
        stream via ``_elicit_push`` (a no-op if none is in flight), and
        awaits the client's matching JSON-RPC response -- routed back in by
        ``process_request_stream`` matching on ``id`` (see
        ``_resolve_pending_elicitation``).

        ``timeout=None`` (the default) waits indefinitely for a genuine
        answer, matching real elicitation semantics. Callers that must not
        risk hanging when nothing can ever answer -- a bare unit-test call,
        or a tool whose downstream wiring is still a stub -- pass a bounded
        ``timeout`` and get back a synthesized decline once it elapses.
        """
        elicit_id = str(uuid.uuid4())
        loop = asyncio.get_event_loop()
        future: "asyncio.Future[Any]" = loop.create_future()
        self._pending_elicitations[elicit_id] = future
        self._elicit_push(self._elicitation_request(elicit_id, message, requested_schema))
        try:
            if timeout is None:
                result = await future
            else:
                result = await asyncio.wait_for(future, timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            result = {"action": "decline", "content": {}}
        finally:
            self._pending_elicitations.pop(elicit_id, None)
        return result if isinstance(result, dict) else {"action": "decline", "content": {}}

    def _with_optional_list_changed(
        self,
        messages: List[Dict[str, Any]],
        reason: str,
    ) -> List[Dict[str, Any]]:
        event = self.sync_tool_catalog(reason=reason)
        if event is not None:
            messages.append(self._notification(event.method))
        if self.sync_resource_catalog(reason=reason):
            messages.append(self._notification("notifications/resources/list_changed"))
        messages.extend(self._resource_updated_notifications())
        return messages

    def _read_resource(self, uri: str) -> Optional[Dict[str, Any]]:
        if uri == "hydra://hydra/capabilities":
            return {
                "protocol_version": self.protocol_version,
                "capabilities": {
                    "tools": {"listChanged": True},
                    "resources": {"listChanged": True, "subscribe": True},
                    "prompts": {"listChanged": False},
                    "logging": {},
                },
                "server_info": {
                    "name": "project-hydra-mcp",
                    "version": __version__,
                },
                "has_active_session": self._current_session() is not None,
                "tool_catalog_revision": self.tool_catalog_revision,
                "resource_catalog_revision": self.resource_catalog_revision,
                "static_tool_names": [tool["name"] for tool in self.static_tools()],
            }

        if uri == "hydra://hydra/tools/static":
            return {"tools": self.static_tools()}

        session = self._current_session()
        if session is None:
            return None

        if uri == "hydra://session/current":
            return self._session_resource_payload(session)

        if uri == "hydra://session/current/tools":
            return {
                "session_id": self.default_session_id,
                "tool_catalog_revision": self.tool_catalog_revision,
                "tools": self.list_current_tools(),
            }

        if uri == "hydra://session/current/capabilities":
            return {
                "session_id": self.default_session_id,
                "tool_catalog_revision": self.tool_catalog_revision,
                "capabilities": self._public_capabilities(session),
            }

        if uri == "hydra://session/current/route-plan":
            return {
                "session_id": self.default_session_id,
                "route_plan": session.get("route_plan"),
            }

        if uri == "hydra://session/current/tool-catalog-events":
            return {
                "session_id": self.default_session_id,
                "tool_catalog_revision": self.tool_catalog_revision,
                "events": [
                    {
                        "revision": event.revision,
                        "session_id": event.session_id,
                        "reason": event.reason,
                        "tool_count": event.tool_count,
                        "method": event.method,
                    }
                    for event in self._tool_catalog_events
                ],
            }

        tool_prefix = "hydra://session/current/tools/"
        if uri.startswith(tool_prefix):
            tool_name = unquote(uri[len(tool_prefix):])
            for tool in self.list_current_tools():
                if tool.get("name") == tool_name:
                    return tool
        return None

    def list_prompts(self) -> List[Dict[str, Any]]:
        """Return static prompt templates that guide harnesses through Hydra."""
        return [
            {
                "name": "hydra_execute_web_task",
                "description": (
                    "Use Hydra's one-shot executor to complete a web task through "
                    "the best available route."
                ),
                "arguments": [
                    {
                        "name": "target",
                        "description": "URL or domain for Hydra to operate on.",
                        "required": True,
                    },
                    {
                        "name": "goal",
                        "description": "Task Hydra should accomplish on the target.",
                        "required": True,
                    },
                ],
            },
            {
                "name": "hydra_mount_web_session",
                "description": (
                    "Mount a web target as a live Hydra MCP session, then inspect "
                    "tools and resources before acting."
                ),
                "arguments": [
                    {
                        "name": "target",
                        "description": "URL or domain to mount with Hydra navigate.",
                        "required": True,
                    },
                    {
                        "name": "goal",
                        "description": "Optional task context for choosing tools after navigation.",
                        "required": False,
                    },
                ],
            },
            {
                "name": "hydra_inspect_current_session",
                "description": (
                    "Inspect the currently mounted Hydra session using MCP "
                    "resources and tools."
                ),
                "arguments": [],
            },
        ]

    def _get_prompt_response(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            return {
                "error": {
                    "code": -32602,
                    "message": "Missing required parameter: name",
                }
            }
        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return {
                "error": {
                    "code": -32602,
                    "message": "Prompt arguments must be an object.",
                }
            }
        prompt_name = name.strip()
        if prompt_name == "hydra_execute_web_task":
            return self._prompt_hydra_execute_web_task(arguments)
        if prompt_name == "hydra_mount_web_session":
            return self._prompt_hydra_mount_web_session(arguments)
        if prompt_name == "hydra_inspect_current_session":
            return self._prompt_hydra_inspect_current_session()
        return {
            "error": {
                "code": -32602,
                "message": "Unknown prompt",
                "data": {"name": prompt_name},
            }
        }

    def _prompt_hydra_execute_web_task(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        target = self._required_prompt_argument(arguments, "target")
        if target is None:
            return self._missing_prompt_argument("target")
        goal = self._required_prompt_argument(arguments, "goal")
        if goal is None:
            return self._missing_prompt_argument("goal")
        text = (
            "Use HYDRA's `hydra_execute` MCP tool for this web task.\n\n"
            f"Target: {target}\n"
            f"Goal: {goal}\n\n"
            "Call `hydra_execute` with those exact `target` and `goal` arguments. "
            "Prefer API/MCP/app-data routes before browser fallback. Treat any "
            "returned `execution_context` as the route proof, and inspect "
            "`route_selected`, `fallback_reason`, `browser_launched`, and "
            "`terminal` before summarizing the outcome."
        )
        return self._prompt_result("Run a one-shot HYDRA web task.", text)

    def _prompt_hydra_mount_web_session(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        target = self._required_prompt_argument(arguments, "target")
        if target is None:
            return self._missing_prompt_argument("target")
        goal = self._optional_prompt_argument(arguments, "goal")
        goal_line = f"\nTask context: {goal}" if goal else ""
        text = (
            "Mount this website as a live HYDRA MCP session.\n\n"
            f"Target: {target}{goal_line}\n\n"
            "1. Call `hydra_mount` with the target and optional task context.\n"
            "2. Call `tools/list` and `resources/list` after navigation.\n"
            "3. Read `hydra://session/current` and "
            "`hydra://session/current/capabilities` with `resources/read`.\n"
            "4. Subscribe to `hydra://session/current/capabilities` with "
            "`resources/subscribe` if the page may change.\n"
            "5. Prefer structured API, MCP, embedded app-data, or static-data "
            "tools when they satisfy the task; use browser-control tools only "
            "when lower-friction routes are unavailable."
        )
        return self._prompt_result("Mount a HYDRA web session.", text)

    def _prompt_hydra_inspect_current_session(self) -> Dict[str, Any]:
        text = (
            "Inspect the current HYDRA MCP session before acting.\n\n"
            "Call `resources/list`, then read `hydra://session/current`, "
            "`hydra://session/current/tools`, and any relevant "
            "`hydra://session/current/tools/{tool_name}` resources. Subscribe "
            "with `resources/subscribe` when the current tool catalog may change. "
            "Call `tools/list` to confirm callable tools, then choose the "
            "highest-structure tool that satisfies the user request."
        )
        return self._prompt_result("Inspect the current HYDRA session.", text)

    @staticmethod
    def _required_prompt_argument(arguments: Dict[str, Any], name: str) -> Optional[str]:
        value = arguments.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @staticmethod
    def _optional_prompt_argument(arguments: Dict[str, Any], name: str) -> Optional[str]:
        value = arguments.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
        return None

    @staticmethod
    def _missing_prompt_argument(name: str) -> Dict[str, Any]:
        return {
            "error": {
                "code": -32602,
                "message": f"Missing required prompt argument: {name}",
                "data": {"argument": name},
            }
        }

    @staticmethod
    def _prompt_result(description: str, text: str) -> Dict[str, Any]:
        return {
            "result": {
                "description": description,
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": text,
                        },
                    }
                ],
            }
        }

    def _resource_content_fingerprint(self, uri: str) -> Optional[str]:
        if uri == _PREVIEW_UI_URI:
            return hashlib.sha256(render_mcp_app_ui().encode("utf-8")).hexdigest()
        payload = self._read_resource(uri)
        if payload is None:
            return None
        raw = json.dumps(
            redact_secrets(payload),
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _resource_updated_notifications(self) -> List[Dict[str, Any]]:
        notifications: List[Dict[str, Any]] = []
        for uri in sorted(list(self._resource_subscriptions)):
            previous = self._resource_subscriptions.get(uri)
            current = self._resource_content_fingerprint(uri)
            if current is None:
                self._resource_subscriptions.pop(uri, None)
                continue
            if current != previous:
                self._resource_subscriptions[uri] = current
                notifications.append(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/resources/updated",
                        "params": {"uri": uri},
                    }
                )
        return notifications

    def _current_session(self) -> Optional[Dict[str, Any]]:
        if not self.default_session_id:
            return None
        session = self.sdk.kernel.sessions.get(self.default_session_id)
        return session if isinstance(session, dict) else None

    @staticmethod
    def _explicit_session_key(
        arguments: Dict[str, Any],
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Validate an optional ``arguments["session"]`` multi-session key.

        Returns ``(key_or_None, None)`` on success -- ``None`` means "target
        the default session", exactly as before this key existed. Returns
        ``(None, error_result)`` when a ``session`` value was given but is
        not a non-empty string.
        """
        session_key = arguments.get("session")
        if session_key is None:
            return None, None
        if not isinstance(session_key, str) or not session_key.strip():
            return None, RealtimeMCPEngine._tool_error("session must be a non-empty string")
        return session_key.strip(), None

    def _resolve_target_session_id(
        self,
        arguments: Dict[str, Any],
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """Resolve which Hydra session id an operation (refresh/call_tool/
        inspect) should target.

        Task 11 Wave 2: an explicit ``arguments["session"]`` key looks up the
        engine-level multi-session registry (``self.session_registry``), populated
        by ``hydra_mount``/``hydra_probe`` calls that themselves passed the
        same ``session`` key -- so two mounted sessions can coexist and be
        addressed independently instead of one closing the other.  Omitting
        ``session`` keeps exact single-session back-compat by targeting
        ``self.default_session_id``.  Returns ``(session_id, None)`` on
        success, or ``(None, error_result)`` when an explicit key was given
        but is unknown.
        """
        session_key, key_error = self._explicit_session_key(arguments)
        if key_error is not None:
            return None, key_error
        if session_key is None:
            return self.default_session_id, None
        session_id = self.session_registry.get(session_key)
        if not session_id:
            return None, self._tool_error(f"Unknown session: {session_key}")
        return session_id, None

    def _searchable_capability_catalog(self) -> List[Dict[str, Any]]:
        """Return name/description entries for ``hydra_search_tools`` to rank.

        Searches the live capability catalog for the mounted session when one
        exists, falling back to the pre-mount static tool catalog otherwise.
        """
        session = self._current_session()
        capabilities = session.get("capabilities") if session else None
        if isinstance(capabilities, list) and capabilities:
            source: List[Dict[str, Any]] = [
                item for item in capabilities if isinstance(item, dict)
            ]
        else:
            source = self.static_tools()

        catalog: List[Dict[str, Any]] = []
        for item in source:
            name = str(item.get("name") or item.get("tool_name") or "").strip()
            if not name:
                continue
            catalog.append(
                {
                    "name": name,
                    "tool_name": str(item.get("tool_name") or item.get("name") or name),
                    "description": str(item.get("description") or ""),
                }
            )
        return catalog

    def _public_capabilities(
        self,
        session: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        target_session_id = session_id if session_id is not None else self.default_session_id
        registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry) and target_session_id:
            self.sdk._sync_session_capabilities(target_session_id)
            registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry):
            return []
        payload = registry.public_payload().get("capabilities", [])
        return [item for item in payload if isinstance(item, dict)]

    def _session_resource_payload(
        self,
        session: Dict[str, Any],
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_session_id = session_id if session_id is not None else self.default_session_id
        dynamic_tools = self.adapter.format_tools(target_session_id or "")
        state = session.get("state")
        state_value = getattr(state, "value", state)
        return {
            "session_id": target_session_id,
            "state": str(state_value) if state_value is not None else None,
            "target": self._safe_target_summary(session.get("target")),
            "tool_catalog_revision": self.tool_catalog_revision,
            "resource_catalog_revision": self.resource_catalog_revision,
            "tool_count": len(self.list_current_tools()),
            "dynamic_tool_count": len(dynamic_tools),
            "capability_count": len(self._public_capabilities(session, session_id=target_session_id)),
            "route_plan": session.get("route_plan"),
            "include_control_primitives": bool(session.get("include_control_primitives")),
            "durable_run": (
                self.sdk.durable_run_status(target_session_id)
                if target_session_id
                else None
            ),
        }

    @staticmethod
    def _safe_target_summary(target: Any) -> Dict[str, Any]:
        raw = str(target or "")
        parsed = urlparse(raw)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else None
        query_param_names = sorted(
            {
                name
                for name, _value in parse_qsl(parsed.query, keep_blank_values=True)
                if name
            }
        )
        return {
            "origin": origin,
            "url_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest() if raw else None,
            "url_length": len(raw),
            "path_hash": (
                hashlib.sha256(parsed.path.encode("utf-8")).hexdigest()
                if parsed.path
                else None
            ),
            "path_length": len(parsed.path or ""),
            "query_param_names": query_param_names[:50],
        }

    @staticmethod
    def _tool_error(message: str) -> Dict[str, Any]:
        return error_tool_result(message)

    @staticmethod
    def _normalize_tool_response(message: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize only successful JSON-RPC tool-call response envelopes."""
        if "result" not in message:
            return message
        normalized = dict(message)
        normalized["result"] = normalize_tool_result(message["result"])
        return normalized

    @staticmethod
    def _response(req_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _error_response(
        req_id: Any,
        code: int,
        message: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        error: Dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": error,
        }

    @staticmethod
    def _notification(method: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "method": method}

    @staticmethod
    def _progress_token(params: Dict[str, Any]) -> Optional[Any]:
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            return None
        token = meta.get("progressToken")
        if isinstance(token, (str, int, float)) and not isinstance(token, bool):
            return token
        return None

    @staticmethod
    def _progress_notification(
        progress_token: Any,
        progress: int,
        message: str,
    ) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": progress_token,
                "progress": progress,
                "total": 100,
                "message": message,
            },
        }

    @staticmethod
    def _phase_event_callback(
        phase_queue: asyncio.Queue,
    ) -> Callable[[Dict[str, Any]], None]:
        def callback(event: Dict[str, Any]) -> None:
            if isinstance(event, dict):
                phase_queue.put_nowait(event)

        return callback

    def _drain_tool_call_event(
        self,
        event: Any,
        *,
        progress_token: Optional[Any],
        req_id: Any,
        tool_label: str,
        progress_state: Dict[str, int],
    ) -> List[Dict[str, Any]]:
        """Turn one item pulled off a ``tools/call`` event queue into the
        ordered JSON-RPC message(s) it should surface as.

        The queue carries two kinds of items: Hydra context/progress phase
        events from ``progress_callback`` (handled by
        ``_phase_event_notifications``, unchanged), and elicitation
        envelopes pushed by ``_elicit_push`` (Task 11 Wave 2) -- those are
        already a fully-shaped ``elicitation/create`` JSON-RPC request and
        are yielded through verbatim.
        """
        if isinstance(event, dict) and event.get("__hydra_elicit__"):
            request = event.get("request")
            return [request] if isinstance(request, dict) else []
        return self._phase_event_notifications(
            event,
            progress_token=progress_token,
            req_id=req_id,
            tool_label=tool_label,
            progress_state=progress_state,
        )

    def _phase_event_notifications(
        self,
        event: Dict[str, Any],
        *,
        progress_token: Optional[Any],
        req_id: Any,
        tool_label: str,
        progress_state: Dict[str, int],
    ) -> List[Dict[str, Any]]:
        safe_event = self._safe_context_event(event)
        notifications: List[Dict[str, Any]] = []
        if progress_token is not None:
            progress = self._phase_event_progress(safe_event, progress_state)
            notifications.append(
                self._progress_notification(
                    progress_token,
                    progress,
                    self._phase_event_message(safe_event),
                )
            )
        log = self._log_notification(
            "info",
            {
                "event": "hydra_context_progress",
                "request_id": req_id,
                "session_id": safe_event.get("session_id"),
                "tool": tool_label,
                "tool_catalog_revision": self.tool_catalog_revision,
                "context": safe_event,
            },
        )
        if log is not None:
            notifications.append(log)
        return notifications

    @staticmethod
    def _safe_context_event(event: Dict[str, Any]) -> Dict[str, Any]:
        allowed = {
            "sequence",
            "type",
            "session_id",
            "state",
            "head",
            "status",
            "route",
            "reason",
            "browser_launched",
            "terminal",
            "kernel_state",
            "session_open",
            "event",
            "stage",
            "action",
            "outcome",
            "challenge_type",
        }
        safe = {
            key: value
            for key, value in event.items()
            if key in allowed and isinstance(value, (str, int, float, bool, type(None)))
        }
        return redact_secrets(safe)

    def _phase_event_progress(
        self,
        event: Dict[str, Any],
        progress_state: Dict[str, int],
    ) -> int:
        raw = self._phase_event_progress_value(event)
        last = progress_state.get("last", 0)
        if raw <= last:
            raw = min(95, last + 1) if last < 95 else 95
        raw = max(1, min(95, raw))
        progress_state["last"] = raw
        return raw

    @staticmethod
    def _phase_event_progress_value(event: Dict[str, Any]) -> int:
        event_type = event.get("type")
        if event_type == "state":
            return {
                "prepare": 5,
                "scout": 15,
                "launch": 30,
                "discovering": 40,
                "ingesting": 55,
                "executing": 75,
                "teardown": 95,
            }.get(str(event.get("state")), 50)
        if event_type == "head":
            return {
                "H1": 20,
                "H2": 55,
                "H3": 45,
                "H4": 60,
                "H5": 35,
                "H6": 25,
                "H7": 80,
                "H8": 90,
            }.get(str(event.get("head")), 50)
        if event_type == "route":
            return 70
        if event_type == "browser":
            return 35
        if event_type == "challenge":
            return 80
        if event_type == "terminal":
            return 95
        return 50

    @staticmethod
    def _phase_event_message(event: Dict[str, Any]) -> str:
        event_type = event.get("type")
        if event_type == "state":
            return f"Hydra phase: {event.get('state', 'unknown')}"
        if event_type == "head":
            return f"Hydra {event.get('head', 'head')}: {event.get('status', 'updated')}"
        if event_type == "route":
            return f"Hydra route selected: {event.get('route', 'unknown')}"
        if event_type == "browser":
            return (
                "Hydra browser launched"
                if event.get("browser_launched")
                else "Hydra browser not launched"
            )
        if event_type == "challenge":
            return f"Hydra challenge status: {event.get('outcome', 'updated')}"
        if event_type == "terminal":
            return "Hydra session reached terminal state"
        return "Hydra context updated"

    def _log_notification(
        self,
        level: str,
        data: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        if not self._should_log(level):
            return None
        return {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {
                "level": level,
                "logger": "hydra_aci.mcp_engine",
                "data": redact_secrets(data),
            },
        }

    def _should_log(self, level: str) -> bool:
        return MCP_LOG_LEVELS[level] >= MCP_LOG_LEVELS[self.logging_level]

    @staticmethod
    def _tool_label(params: Dict[str, Any]) -> str:
        tool_name = params.get("name")
        if isinstance(tool_name, str) and tool_name.strip():
            return tool_name.strip()
        return "tools/call"

    @staticmethod
    def _is_hashable_request_id(req_id: Any) -> bool:
        try:
            hash(req_id)
        except TypeError:
            return False
        return True

    @staticmethod
    def _fingerprint_tools(tools: List[Dict[str, Any]]) -> str:
        payload = [
            {
                "name": tool.get("name"),
                "description": tool.get("description"),
                "inputSchema": tool.get("inputSchema"),
                "outputSchema": tool.get("outputSchema"),
                "annotations": tool.get("annotations"),
            }
            for tool in tools
        ]
        raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _fingerprint_resources(resources: List[Dict[str, Any]]) -> str:
        payload = [
            {
                "uri": resource.get("uri"),
                "name": resource.get("name"),
                "mimeType": resource.get("mimeType"),
            }
            for resource in resources
        ]
        raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()
