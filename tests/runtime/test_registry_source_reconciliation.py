"""Regression tests: the CapabilityRegistry (a session's sole resolution and
execution authority) must be populated from a source kept in sync with the
surface the router/policy/discovery is allowed to select from.

Three distinct proximate bugs, one abstract theme -- each surfaced by a live
benchmark run against the self-hosted refapp:

FACE C -- ``compile()`` raised ``RegistryConflict`` and registered ZERO
capabilities whenever a real multi-surface API produced two operations that
share a semantic fingerprint / executable binding (same endpoint rediscovered
via two surfaces, or a query-only variant of a path the fingerprint strips).
The raw-seed path in ``_install_session_registry`` bypassed H4's endpoint
dedup and called ``CapabilityRegistry.build`` un-guarded.

FACE A -- a WARM re-mount rehydrated its registry seed from the redaction-safe
(url-stripped) public capabilities instead of the url-bearing private
``jit_tools`` projection, so ``executable_from_legacy_tool`` rejected every
HTTP tool ("HTTP binding requires an absolute URL template"), the registry
came up empty, and the restored route-plan primary (a valid cold cap id) could
not resolve.

FACE B -- the structured mount path seeds an API-only registry; a DOM/AXTree
tool the policy/route legitimately selects was never compiled into the seed,
so ``call_tool`` raised ``KeyError`` even though the tool would register fine.

All hermetic: no LLM key, no external network, temp archive db.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.heads.head4_schema import SchemaEngine
from hydra_aci.heads.head8_archive import KnowledgeArchive
from hydra_aci.runtime.bindings import (
    executable_from_legacy_tool,
    legacy_tools_from_capabilities,
    rehydrate_warm_seed_tools,
)
from hydra_aci.runtime.registry import CapabilityRegistry, RegistryConflict, to_jit_tools
from hydra_aci.sdk import HydraSDK


@pytest.fixture(autouse=True)
def _isolate_from_leaked_archive_db_env(monkeypatch):
    """A benchmark run earlier in the same xdist worker sets a process-wide
    ``HYDRA_ARCHIVE_DB`` via ``os.environ.setdefault``; ``HydraConfig`` prefers
    it over an explicit ``archive_db_path=``. Clear it so every test here is
    hermetic (monkeypatch restores any prior value at teardown)."""
    monkeypatch.delenv("HYDRA_ARCHIVE_DB", raising=False)


def _api_tool(name: str, url: str, *, description: str = "d") -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": {}},
        "meta": {"action": "api_call", "method": "GET", "url": url},
    }


# ---------------------------------------------------------------------------
# FACE C -- fingerprint/binding collision on the raw seed no longer aborts the
# whole generation.
# ---------------------------------------------------------------------------


def test_two_operations_that_fingerprint_identically_share_one_capability_id():
    """Documents the collapse the registry cannot store twice: two distinct
    tool NAMES over the same endpoint compile to one ``capability_id``, and
    ``CapabilityRegistry.build`` rejects the pair outright."""
    url = "https://restcountries.com/v3.1/name/canada"
    e1 = executable_from_legacy_tool(
        _api_tool("get_canada", url), namespace="ns", origin="https://restcountries.com"
    )
    e2 = executable_from_legacy_tool(
        _api_tool("lookup_canada", url, description="d2"),
        namespace="ns",
        origin="https://restcountries.com",
    )
    assert e1.descriptor.capability_id == e2.descriptor.capability_id
    with pytest.raises(RegistryConflict):
        CapabilityRegistry.build([e1, e2])


def test_sync_collapses_fingerprint_collision_instead_of_raising(monkeypatch):
    """The exact ``compile()`` failure mode: a multi-surface seed with two
    fingerprint-identical operations must NOT raise ``RegistryConflict`` and
    must register the canonical capability (plus a demotion trace event)."""
    sdk = HydraSDK()
    session_id = "face-c"
    url = "https://restcountries.com/v3.1/name/canada"
    session = {
        "session_id": session_id,
        "target": "https://restcountries.com",
        "goal": "list countries",
        "runtime": MagicMock(),
        "head_capabilities": [],
        "_registry_seed_tools": [
            _api_tool("get_canada", url),
            _api_tool("lookup_canada", url, description="d2"),
        ],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)

    # Must not raise (this raised RegistryConflict before the fix).
    sdk._sync_session_capabilities(session_id)

    registry = session["capability_registry"]
    assert isinstance(registry, CapabilityRegistry)
    assert len(registry) >= 1

    canonical_id = executable_from_legacy_tool(
        _api_tool("get_canada", url), namespace="ns", origin="https://restcountries.com"
    ).descriptor.capability_id
    assert registry.get(canonical_id) is not None

    collapse_events = [
        event
        for event in session.get("events", [])
        if event.get("event") == "duplicate_capability_collapsed"
    ]
    assert collapse_events, "expected a duplicate_capability_collapsed trace event"
    assert collapse_events[0]["capability_id"] == canonical_id


def test_genuinely_distinct_endpoints_both_register(monkeypatch):
    """The dedupe must only collapse true collisions -- two DIFFERENT
    endpoints must both survive into the registry."""
    sdk = HydraSDK()
    session_id = "face-c-distinct"
    session = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "browse",
        "runtime": MagicMock(),
        "head_capabilities": [],
        "_registry_seed_tools": [
            _api_tool("list_products", "https://shop.example/api/products"),
            _api_tool("list_orders", "https://shop.example/api/orders"),
        ],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)

    sdk._sync_session_capabilities(session_id)
    registry = session["capability_registry"]
    assert registry.get("list_products") is not None
    assert registry.get("list_orders") is not None
    assert len(registry) == 2


# ---------------------------------------------------------------------------
# FACE A -- warm rehydration rebuilds the same registry the cold path did.
# ---------------------------------------------------------------------------


def _cold_profile_artifacts():
    """Mimic a cold discovery: a url-bearing api tool -> registry, from which
    the two persisted projections are derived (public url-STRIPPED
    ``capabilities`` + private url-BEARING ``jit_tools``)."""
    tool = _api_tool("list_products", "https://shop.example/api/products")
    cold_entry = executable_from_legacy_tool(
        tool, namespace="ns", origin="https://shop.example"
    )
    cold_registry = CapabilityRegistry.build([cold_entry])
    jit_tools = to_jit_tools(cold_registry)  # url-bearing (private)
    capabilities = SchemaEngine().compile_capabilities([tool], namespace="ns")  # url-stripped
    return cold_entry.descriptor.capability_id, capabilities, jit_tools


def test_warm_seed_reconstruction_restores_url_and_cold_capability_id():
    """The persisted capabilities alone cannot rebuild an HTTP binding, but
    the reconciled warm seed does -- and re-compiling it reproduces the EXACT
    cold ``capability_id`` the persisted route-plan primary references."""
    cold_id, capabilities, jit_tools = _cold_profile_artifacts()

    # Negative control: the url-stripped public capabilities reject on rebuild.
    cap_only = legacy_tools_from_capabilities(capabilities)
    assert cap_only and "url" not in cap_only[0]["meta"]
    with pytest.raises(ValueError):
        executable_from_legacy_tool(
            cap_only[0], namespace="ns", origin="https://shop.example"
        )

    # The reconciled warm seed carries url and round-trips to the cold id.
    seed = rehydrate_warm_seed_tools(capabilities, jit_tools)
    assert seed and seed[0]["meta"].get("url") == "https://shop.example/api/products"
    warm_entry = executable_from_legacy_tool(
        seed[0], namespace="ns", origin="https://shop.example"
    )
    assert warm_entry.descriptor.capability_id == cold_id


def test_warm_seed_falls_back_to_capabilities_when_no_jit_tools():
    """Older/minimal profiles saved without jit_tools still rehydrate from the
    capability descriptors (no regression for the archive-only fixtures)."""
    _cold_id, capabilities, _jit = _cold_profile_artifacts()
    seed = rehydrate_warm_seed_tools(capabilities, None)
    assert seed and seed[0]["name"] == "list_products"
    assert rehydrate_warm_seed_tools(None, None) is None
    assert rehydrate_warm_seed_tools([], []) is None


@pytest.mark.asyncio
async def test_check_cache_warm_seed_rebuilds_a_populated_registry(tmp_path, monkeypatch):
    """End-to-end warm path (no browser): persist a cold profile, then
    ``_check_cache`` + ``_sync_session_capabilities`` must yield a POPULATED
    registry that resolves the persisted route-plan primary -- before the fix
    the warm registry was empty and the primary raised KeyError."""
    cold_id, capabilities, jit_tools = _cold_profile_artifacts()
    config = HydraConfig(archive_db_path=tmp_path / f"warm_{uuid.uuid4().hex}.db")
    sdk = HydraSDK(config=config)
    domain = "shop.example"
    sdk.archive.save_profile(
        domain,
        "fp_v1",
        {},
        jit_tools,
        [],
        capabilities=capabilities,
        route_plan={"route": {"capability_id": cold_id}},
    )

    cached_tools = await sdk._check_cache(domain)
    assert cached_tools, "warm cache miss -- rehydration returned nothing"
    api_tools = [t for t in cached_tools if t.get("meta", {}).get("action") == "api_call"]
    assert api_tools and all(t["meta"].get("url") for t in api_tools)

    # head8 archive's own rehydration must agree.
    profile = sdk.archive.get_profile(domain)
    archive_tools = KnowledgeArchive._tools_from_profile(profile)
    assert archive_tools and all(
        t["meta"].get("url")
        for t in archive_tools
        if t.get("meta", {}).get("action") == "api_call"
    )

    # Feed the warm seed through the real registry build.
    session_id = "face-a-warm"
    session = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "list products",
        "runtime": MagicMock(),
        "head_capabilities": [],
        "_registry_seed_tools": cached_tools,
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)
    sdk._sync_session_capabilities(session_id)

    registry = session["capability_registry"]
    assert isinstance(registry, CapabilityRegistry)
    assert len(registry) >= 1
    assert registry.get(cold_id) is not None, "restored route primary is unresolvable"


# ---------------------------------------------------------------------------
# FACE B -- a policy/route-selected DOM tool absent from a structured-only
# registry triggers an AXTree recompile and resolves.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_call_tool_escalates_to_dom_compile_on_registry_miss():
    """Structured mount seeded an API-only registry; the policy selects a DOM
    form field that was never compiled. ``call_tool`` must recompile the live
    AXTree (via ``refresh_schemas``) and resolve, not raise KeyError."""
    sdk = HydraSDK()
    session_id = "face-b"
    api_entry = executable_from_legacy_tool(
        _api_tool("list_products", "https://refapp.local/api/products"),
        namespace="ns",
        origin="https://refapp.local",
    )
    page = MagicMock()
    session = {
        "session_id": session_id,
        "target": "https://refapp.local",
        "goal": "fill the contact form",
        "enclave": MagicMock(page=page),
        "capability_registry": CapabilityRegistry.build([api_entry]),
        "capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session

    dom_tool = {
        "name": "input_name",
        "description": "Type the full name",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}}},
        "meta": {"action": "type", "target_name": "Full Name", "role": "textbox"},
    }

    async def _fake_refresh(sid, api_results=None):
        # Stands in for the browser AXTree compile: seed DOM + API tools and
        # install the reconciled registry, exactly as the real refresh_schemas
        # would after compiling the /contact page.
        dom_entry = executable_from_legacy_tool(
            dom_tool, namespace="ns", origin="https://refapp.local"
        )
        session["capability_registry"] = CapabilityRegistry.build([api_entry, dom_entry])

    sdk.refresh_schemas = _fake_refresh  # type: ignore[assignment]
    sdk.executor.execute = AsyncMock(
        return_value={"success": True, "details": "typed"}
    )

    result = await sdk.call_tool(session_id, "input_name", {"value": "Ada"})
    assert result["tool_name"] == "input_name"
    sdk.executor.execute.assert_awaited_once()
    assert session.get("_dom_registry_escalated") is True


@pytest.mark.asyncio
async def test_browser_trace_binds_target_and_timestamp_to_download_action_index():
    sdk = HydraSDK()
    session_id = "trace-download-binding"
    tool = {
        "name": "click_compress_pdf",
        "description": "Click Compress PDF",
        "parameters": {"type": "object", "properties": {}},
        "meta": {
            "action": "click",
            "target_name": "Compress PDF",
            "role": "button",
        },
    }
    entry = executable_from_legacy_tool(
        tool, namespace="ns", origin="https://www.ilovepdf.com"
    )
    transfer = MagicMock()
    transfer.set_active_trace = MagicMock()
    session = {
        "session_id": session_id,
        "target": "https://www.ilovepdf.com/compress_pdf",
        "goal": "compress the PDF",
        "enclave": MagicMock(page=MagicMock()),
        "capability_registry": CapabilityRegistry.build([entry]),
        "capabilities": [],
        "file_transfer": transfer,
        "_next_trace_index": 4,
    }
    sdk.kernel.sessions[session_id] = session
    sdk.executor.execute = AsyncMock(
        return_value={
            "success": True,
            "post_action_evidence": {
                "visible_text_changed": True,
                "before_text_hash": "a",
                "after_text_hash": "b",
                "before_text_length": 1,
                "after_text_length": 2,
            },
        }
    )

    try:
        result = await sdk.call_tool(session_id, "click_compress_pdf", {})
    finally:
        sdk.kernel.sessions.pop(session_id, None)
        await sdk.stop()

    trace = result["trace"][0]
    assert trace["action"] == "click"
    assert trace["args"] == {"target": "Compress PDF"}
    assert isinstance(trace["timestamp_ns"], int) and trace["timestamp_ns"] > 0
    transfer.set_active_trace.assert_called_once_with(4, trace["timestamp_ns"])


@pytest.mark.asyncio
async def test_call_tool_escalation_retries_bounded_across_repeated_misses():
    """A systemically slow/broken CDP session deserves more than exactly one
    escalation attempt across separate ``call_tool`` misses (the previous
    single-shot ``_dom_registry_escalated`` flag guard gave up forever after
    the first attempt), but the retries must stay bounded rather than firing
    on every single miss forever."""
    sdk = HydraSDK()
    session_id = "face-b-bounded"
    api_entry = executable_from_legacy_tool(
        _api_tool("list_products", "https://refapp.local/api/products"),
        namespace="ns",
        origin="https://refapp.local",
    )
    page = MagicMock()
    session = {
        "session_id": session_id,
        "target": "https://refapp.local",
        "goal": "fill the contact form",
        "enclave": MagicMock(page=page),
        "capability_registry": CapabilityRegistry.build([api_entry]),
        "capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session

    refresh_calls: list[str] = []

    async def _fake_refresh_never_seeds(sid, api_results=None):
        # Simulates a systemically slow/broken CDP session: refresh_schemas
        # completes without raising but never manages to seed the missing
        # DOM tool (e.g. the AXTree read keeps racing the page and keeps
        # compiling to zero controls).
        refresh_calls.append(sid)

    sdk.refresh_schemas = _fake_refresh_never_seeds  # type: ignore[assignment]

    for _ in range(5):
        with pytest.raises(KeyError, match="input_name"):
            await sdk.call_tool(session_id, "input_name", {"value": "Ada"})

    # Bounded at HydraOrchestrator._MAX_DOM_REGISTRY_ESCALATIONS attempts
    # across the 5 separate misses -- more than the old single-shot guard's
    # 1, but not unbounded (not 5).
    max_escalations = sdk.orchestrator._MAX_DOM_REGISTRY_ESCALATIONS
    assert max_escalations > 1
    assert len(refresh_calls) == max_escalations
    assert session["_dom_registry_escalations"] == max_escalations
    assert session["_dom_registry_escalated"] is True


@pytest.mark.asyncio
async def test_call_tool_still_raises_without_a_live_browser_enclave():
    """The escalation must only fire when a live browser is available -- an
    API-only session with no enclave still fails closed on a genuine miss."""
    sdk = HydraSDK()
    session_id = "face-b-noenclave"
    api_entry = executable_from_legacy_tool(
        _api_tool("list_products", "https://refapp.local/api/products"),
        namespace="ns",
        origin="https://refapp.local",
    )
    session = {
        "session_id": session_id,
        "target": "https://refapp.local",
        "goal": "fill the contact form",
        "capability_registry": CapabilityRegistry.build([api_entry]),
        "capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session
    with pytest.raises(KeyError, match="input_name"):
        await sdk.call_tool(session_id, "input_name", {"value": "Ada"})
