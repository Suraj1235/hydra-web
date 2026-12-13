"""O4-D6: the upstream-MCP admission bound must be live on the MOUNT path.

Three claims, each of which failed before this module landed:

1. ``HydraOrchestrator._attempt_structured_mount`` (the browserless mount) must
   thread its ``effective_goal`` into ``_attach_mcp_app_capabilities``.  It
   passed no goal, so ``_filter_mcp_capabilities_by_goal`` returned EVERY
   compiled upstream capability and every configured server's whole tool
   catalog was wired into the session's tool menu.
2. ``HydraOrchestrator.refresh`` must thread ``session["goal"]`` the same way.
3. "No goal" must not mean "no limit": on the two paths that legitimately admit
   an unfiltered catalog (no goal at all, or a goal whose vocabulary matches
   nothing) admission is bounded by a per-server cap, and the bounding is
   RECORDED on the session rather than applied silently.
"""

from __future__ import annotations

import pytest

from hydra_aci.mcp_app_bridge import (
    MAX_MCP_CAPABILITIES_PER_APP,
    MCPImportReport,
    _filter_mcp_capabilities_by_goal,
)
from hydra_aci.sdk import HydraSDK


# ── fixtures ─────────────────────────────────────────────────────────────────


def _capability(*, app: str, tool: str, description: str) -> dict:
    return {
        "id": f"cap:{app}:{tool}",
        "name": f"{app}__{tool}",
        "tool_name": f"{app}__{tool}",
        "namespace": f"mcp_app.{app}",
        "description": description,
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "source_type": "mcp_app",
        "side_effect": "read",
        "confidence": 0.94,
        "meta": {
            "source_type": "mcp_app",
            "action": "mcp_app_call",
            "mcp_app": {"server": app, "tool": tool},
        },
    }


def _big_catalog() -> list[dict]:
    """Two weather tools plus twenty irrelevant ones across two other servers."""

    capabilities = [
        _capability(app="weather", tool="forecast", description="Get the weather forecast for a city"),
        _capability(app="weather", tool="alerts", description="Get severe weather alerts for a region"),
    ]
    for index in range(10):
        capabilities.append(
            _capability(
                app="github",
                tool=f"repo_op{index}",
                description=f"GitHub repository operation number {index}",
            )
        )
    for index in range(10):
        capabilities.append(
            _capability(
                app="jira",
                tool=f"ticket_op{index}",
                description=f"Jira ticket administration action number {index}",
            )
        )
    return capabilities


class _StubBridge:
    """Only the surface ``_attach_mcp_app_capabilities`` touches."""

    def __init__(self, capabilities: list[dict]) -> None:
        self.specs = {"weather": object(), "github": object(), "jira": object()}
        self._capabilities = capabilities

    async def compile_available_capabilities_report(self) -> MCPImportReport:
        return MCPImportReport(capabilities=list(self._capabilities), failures=[])


_PAGE_TOOLS = [
    {
        "name": f"page_control_{index}",
        "description": f"The page's own control number {index}",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "http_request",
            "method": "GET",
            "url": f"https://example.com/p{index}",
        },
        "confidence": 0.9,
        "side_effect": "read",
    }
    for index in range(4)
]

_GOAL = "what is the weather forecast in Boston tomorrow"


def _spy_on_attach(sdk: HydraSDK, seen: list) -> None:
    original = sdk._attach_mcp_app_capabilities

    async def _spy(session_id, goal=None):
        seen.append(goal)
        return await original(session_id, goal)

    sdk._attach_mcp_app_capabilities = _spy  # type: ignore[method-assign]


# ── 1. the browserless structured mount ──────────────────────────────────────


@pytest.mark.asyncio
async def test_structured_mount_threads_its_goal_into_mcp_admission():
    sdk = HydraSDK()
    sdk.mcp_app_bridge = _StubBridge(_big_catalog())
    seen: list = []
    _spy_on_attach(sdk, seen)

    await sdk.orchestrator._attempt_structured_mount(
        target="https://example.com",
        effective_goal=_GOAL,
        domain="example.com",
        cached_profile=None,
        structured_tools=list(_PAGE_TOOLS),
        mode="autonomous",
        credentials=None,
        cdp_url=None,
        browserbase_api_key=None,
        browserbase_project_id=None,
        progress_callback=None,
    )

    assert seen == [_GOAL], (
        "the browserless mount must hand its goal to the MCP admission owner; "
        f"it passed {seen!r}"
    )


# ── 2. refresh ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_refresh_threads_the_session_goal_into_mcp_admission():
    sdk = HydraSDK()
    sdk.mcp_app_bridge = _StubBridge(_big_catalog())
    session_id = "refresh-session"
    await sdk.kernel.create_session(session_id, "https://example.com", _GOAL, "autonomous")
    session = sdk.kernel.sessions[session_id]
    session["_registry_seed_tools"] = list(_PAGE_TOOLS)

    seen: list = []
    _spy_on_attach(sdk, seen)

    async def _no_api(_target):
        return {"api_found": False}

    sdk.scout.scout = _no_api  # type: ignore[method-assign]
    sdk.orchestrator._structured_tools = (  # type: ignore[method-assign]
        lambda *args, **kwargs: list(_PAGE_TOOLS)
    )

    async def _navigate(_session_id, _target):
        return {"status": "navigated"}

    sdk.orchestrator.navigate = _navigate  # type: ignore[method-assign]

    await sdk.orchestrator.refresh(session_id)

    assert seen == [_GOAL], (
        "refresh() must hand the session's goal to the MCP admission owner; "
        f"it passed {seen!r}"
    )
    summary = session["mcp_app_summary"]
    assert summary["imported_capabilities"] == 22
    assert summary["attached_capabilities"] == 2
    names = {cap["tool_name"] for cap in session["head_capabilities"]}
    assert names == {"weather__forecast", "weather__alerts"}


# ── 3. no goal must not mean no limit ────────────────────────────────────────


@pytest.mark.asyncio
async def test_goalless_admission_is_bounded_per_server_and_recorded():
    sdk = HydraSDK()
    sdk.mcp_app_bridge = _StubBridge(_big_catalog())
    sdk.kernel.sessions["bounded"] = {"head_capabilities": [], "events": []}

    attached = await sdk._attach_mcp_app_capabilities("bounded")

    session = sdk.kernel.sessions["bounded"]
    admitted = session["head_capabilities"]
    assert attached is True
    per_server: dict[str, int] = {}
    for capability in admitted:
        per_server[capability["namespace"]] = per_server.get(capability["namespace"], 0) + 1
    assert set(per_server) == {"mcp_app.weather", "mcp_app.github", "mcp_app.jira"}, (
        "the cap is per SERVER: every configured server must still be reachable"
    )
    assert max(per_server.values()) <= MAX_MCP_CAPABILITIES_PER_APP
    assert len(admitted) < 22, "a goalless mount must not admit every catalog entry"
    assert session["mcp_app_summary"]["attached_capabilities"] == len(admitted)

    bound_events = [
        event
        for event in session["events"]
        if event.get("event") == "capability_admission_bounded"
    ]
    assert bound_events, "bounding must be recorded on the session, never silent"
    assert bound_events[0]["dropped"] == 22 - len(admitted)


def test_unmatched_goal_falls_back_to_a_BOUNDED_catalog_not_everything():
    capabilities = _big_catalog()

    admitted = _filter_mcp_capabilities_by_goal(
        capabilities, "book a dentist appointment for tuesday"
    )

    assert len(admitted) < len(capabilities)
    per_server: dict[str, int] = {}
    for capability in admitted:
        per_server[capability["namespace"]] = per_server.get(capability["namespace"], 0) + 1
    assert max(per_server.values()) <= MAX_MCP_CAPABILITIES_PER_APP
    assert set(per_server) == {"mcp_app.weather", "mcp_app.github", "mcp_app.jira"}


def test_a_matching_goal_still_wins_over_the_cap_ordering():
    """The cap must never displace a capability the goal actually asked for."""

    admitted = _filter_mcp_capabilities_by_goal(_big_catalog(), _GOAL)

    assert [capability["tool_name"] for capability in admitted] == [
        "weather__forecast",
        "weather__alerts",
    ]
