"""Small types the executor's parts share, and the ports ``ports.py`` lacks.

Why local protocols: ``ports.py`` has no port for calling an MCP tool, for a
request made from inside the person's signed-in page, for the plan's origin
sets, for a vault token paired with a site, or for counting the executor's few
model calls. Each is declared here so the wiring can supply it; without one the
executor refuses or drops a rung, it never guesses.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..ports import CapturedRequest, ExecutionContext, FetchRequest, FetchResponse, Page
from ..schema import (Capability, Evidence, FailureClass, IdentityMode, Rung, TimedValue, Verdict, WallRecord,
                      constants)

__all__ = ["PAGES_ARG", "CallMeter", "CredentialProvider", "ExecutorOptions", "McpCaller", "McpResult",
           "OriginProvider", "RungResult", "SessionFetcher"]

PAGES_ARG = "@pages"
"""Reserved argument: walk the site's pages. ``"all"`` or a page count.

Why an argument: §14.6.3 walks only when the goal asks for every item or the
plan names a page limit, and the Executor port carries nothing else about the
goal. No parameter may use the name.
"""


@dataclass(frozen=True)
class ExecutorOptions:
    """The bounds the executor applies beyond the schema constants."""

    network_retries: int = 1  # safe reads only; a commit is never re-sent
    rate_wait_attended_s: float = constants.RATE_SILENT_WAIT_ATTENDED_S
    rate_wait_unattended_s: float = constants.RATE_SILENT_WAIT_UNATTENDED_S
    lesson_ttl_days: int = 30
    ucp_agent_profile: str | None = None  # the UCP-Agent header's profile URL
    workflow_depth: int = 3


@dataclass(frozen=True)
class McpResult:
    """One ``tools/call``. ``refused`` means nothing was sent."""

    is_error: bool = False
    structured: Any = None
    text: str = ""
    url: str = ""
    detail: str = ""
    refused: bool = False  # not admitted, changed since admission, or held by the gate
    auth_required: bool = False
    lost: bool = False  # sent, and no usable reply came back
    next_cursor: str | None = None


class McpCaller(Protocol):
    """Call one tool of an admitted MCP server (or of an endpoint a UCP profile names)."""

    async def call(self, server_id: str, tool: str, arguments: Mapping[str, Any], *, intent_id: str | None,
                   identity: IdentityMode, timeout_s: float) -> McpResult: ...

    async def call_endpoint(self, url: str, tool: str, arguments: Mapping[str, Any], *, intent_id: str | None,
                            identity: IdentityMode, timeout_s: float) -> McpResult: ...


@runtime_checkable
class SessionFetcher(Protocol):
    """A request made inside the person's signed-in browser (their cookies)."""

    async def fetch(self, page: Page, request: FetchRequest) -> FetchResponse: ...


class OriginProvider(Protocol):
    """The approved plan's read and write origin sets (§16.7)."""

    def origins(self, task_id: str) -> tuple[frozenset[str], frozenset[str]] | None: ...


class CredentialProvider(Protocol):
    """The vault handle of a token paired for this command's API, if any."""

    def handle_for(self, capability: Capability) -> str | None: ...


class CallMeter(Protocol):
    """Count one model call before it is made; raise to refuse it (§13.6)."""

    def charge(self, context: ExecutionContext, kind: str, *, site: str | None = None) -> None: ...


@dataclass
class RungResult:
    """What one rung of one step did; the executor picks the next move from it."""

    verdict: Verdict
    evidence: list[Evidence] = field(default_factory=list)
    values: dict[str, TimedValue] = field(default_factory=dict)
    rows: list[dict[str, TimedValue]] = field(default_factory=list)
    failure: FailureClass | None = None
    wall: WallRecord | None = None
    detail: str = ""
    requests: list[CapturedRequest] = field(default_factory=list)
    sent: bool = False  # a state change may have reached the site: no retry, no other rung
    refused: bool = False  # the policy or a missing safeguard stopped it (not a step failure)
    acted: bool = False  # something was done (False: a check failed before acting)
    descend: bool = True  # a lower rung may try the step
    drift: bool = False  # record on the command's drift record
    state: str = ""  # the page state a failure was seen in (the re-entry ladder's key)
    field_errors: tuple[Any, ...] = ()  # FieldError of a rejected form
    partial: str = ""  # why a set is incomplete
    notes: list[str] = field(default_factory=list)
    rung: Rung | None = None
    label: str = ""  # "L4 openapi", for details and events
    data: Any = None  # a tool's whole structured result, for a tool program

    @property
    def passed(self) -> bool:
        return self.verdict is Verdict.PASSED
