import pytest
import base64
import json
import unittest.mock as mock
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from hydra_aci.sdk import HydraSDK
from hydra_aci.config import HydraConfig
from hydra_aci.execution_context import HydraExecutionContext
from hydra_aci.heads.head6_vault import SecretScopeError
from hydra_aci.kernel import SessionState


def _registry_test_tool(name="read_data", action="extract_content"):
    return {
        "name": name,
        "description": f"Tool {name}",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {"action": action},
    }


def _assert_registry_executor_call(
    execute_mock,
    expected_meta,
    expected_arguments,
    expected_session_id,
):
    """Assert legacy semantics survive registry enrichment at execution."""
    execute_mock.assert_awaited_once()
    page, actual_meta, arguments, session_id = execute_mock.await_args.args
    assert page is None
    assert arguments == expected_arguments
    assert session_id == expected_session_id
    for key, value in expected_meta.items():
        assert actual_meta[key] == value
    assert actual_meta["capability_id"].startswith("cap_")
    assert actual_meta["semantic_fingerprint"].startswith("sha256:")
    assert actual_meta["side_effect"]


def test_registry_refresh_failure_preserves_previous_catalog(monkeypatch):
    from hydra_aci.runtime.bindings import executable_from_legacy_tool
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK()
    session_id = "atomic-refresh-failure"
    old_entry = executable_from_legacy_tool(
        _registry_test_tool("old_tool"),
        namespace="fixture",
        origin="https://example.com",
    )
    old_registry = CapabilityRegistry.build((old_entry,))
    old_capabilities = [{"id": "old-public", "tool_name": "old_tool"}]
    runtime = mock.MagicMock()
    runtime.replace_registry.side_effect = RuntimeError("publication failed")
    session = {
        "session_id": session_id,
        "target": "https://example.com",
        "goal": "read",
        "runtime": runtime,
        "capability_registry": old_registry,
        "capabilities": old_capabilities,
        "jit_tools": [_registry_test_tool("new_tool")],
        "head_capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)

    with pytest.raises(RuntimeError, match="publication failed"):
        sdk._sync_session_capabilities(session_id)

    assert session["capability_registry"] is old_registry
    assert session["capabilities"] is old_capabilities
    assert old_registry.resolve_name("old_tool") is old_entry


def test_registry_sync_excludes_unbound_public_capabilities(monkeypatch):
    sdk = HydraSDK()
    session_id = "reject-unbound"
    session = {
        "session_id": session_id,
        "target": "https://example.com",
        "goal": "read",
        "_registry_seed_tools": [_registry_test_tool("bound")],
        "head_capabilities": [
            {
                "id": "cap_unbound",
                "name": "unbound",
                "tool_name": "unbound",
                "description": "Cannot execute",
                "source_type": "unknown_surface",
                "input_schema": {"type": "object", "properties": {}},
                "side_effect": "read",
                "confidence": 0.5,
                "meta": {"action": "teleport"},
            }
        ],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)

    published = sdk._sync_session_capabilities(session_id)

    assert {item["tool_name"] for item in published} == {"bound"}
    assert session["capability_registry"].get("unbound") is None


def test_registry_sync_publishes_one_typed_execution_plan(monkeypatch):
    from hydra_aci.runtime.route import ExecutionPlan

    sdk = HydraSDK()
    session_id = "typed-plan-sync"
    session = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "search products",
        "_registry_seed_tools": [
            {
                "name": "search_products",
                "description": "Search products",
                "parameters": {"type": "object", "properties": {}},
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://shop.example/api/search",
                },
            }
        ],
        "head_capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session
    monkeypatch.setattr(sdk, "_rotate_drifted_capability_ids", lambda *_: None)
    monkeypatch.setattr(sdk, "_persist_capability_drift_fingerprints", lambda *_: None)

    sdk._sync_session_capabilities(session_id)

    execution_plan = session["execution_plan"]
    assert isinstance(execution_plan, ExecutionPlan)
    assert execution_plan.primary is not None
    assert execution_plan.primary.capability_id == session[
        "capability_registry"
    ].resolve_name("search_products").descriptor.capability_id
    assert session["route_plan"]["route"]["tool_name"] == "search_products"
    assert session["route_plan"]["execution_plan"] == execution_plan.to_dict()


@pytest.mark.asyncio
async def test_sdk_instantiation():
    sdk = HydraSDK()
    assert sdk.scout is not None
    assert sdk.compiler is not None
    assert sdk.sniffer is not None
    assert sdk.schema_engine is not None
    assert sdk.camouflage is not None
    assert sdk.vault is not None
    assert sdk.router is not None
    assert sdk.archive is not None


def test_sdk_passes_config_to_protocol_scout():
    cfg = HydraConfig(
        scout_timeout_seconds=8,
        scout_max_concurrent=4,
        scout_max_retries=2,
    )

    sdk = HydraSDK(config=cfg)

    assert sdk.scout.request_timeout == 8
    assert sdk.scout.max_concurrent == 4
    assert sdk.scout.max_retries == 2


def test_sdk_decodes_hydra_vault_key_env(monkeypatch):
    raw_key = AESGCM.generate_key(bit_length=256)
    monkeypatch.setenv("HYDRA_VAULT_KEY", base64.b64encode(raw_key).decode("ascii"))

    sdk = HydraSDK()

    assert sdk.vault.key == raw_key


def test_sdk_loaded_credentials_are_session_scoped():
    sdk = HydraSDK()

    names = sdk._load_credentials_into_vault(
        "session-1",
        {"access_token": "tok_live"},
    )

    assert sdk.vault.get_secret_metadata("session-1_access_token") == {
        "session": "session-1",
    }
    assert sdk._credential_values_from_vault("session-1", names) == {
        "access_token": "tok_live",
    }
    with pytest.raises(SecretScopeError):
        sdk.vault.get_secret("session-1_access_token", session="session-2")


@pytest.mark.asyncio
async def test_sdk_mount_returns_canonical_capability_catalog():
    sdk = HydraSDK()
    tool = {
        "name": "listProducts",
        "description": "List products",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "source_type": "openapi",
        },
    }

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(
            return_value=({"api_found": True, "fallback_tools": [tool]}, None)
        ),
    ):
        result = await sdk.mount(
            "https://shop.example/products",
            goal="list products",
            probe="off",
        )

    assert result["status"] == "mounted"
    assert result["capabilities"][0]["name"] == "listProducts"
    assert result["capabilities"][0]["source"] == "openapi"
    assert result["route_plan"]["primary"]["capability_name"] == "listProducts"
    registry = sdk.kernel.sessions[result["session_id"]]["capability_registry"]
    assert registry.resolve(result["capabilities"][0]["capability_id"]).descriptor.name == "listProducts"
    await sdk.close_session(result["session_id"])


@pytest.mark.asyncio
async def test_sdk_compile_closes_temporary_mount_session():
    sdk = HydraSDK()
    closed = []

    async def fake_mount(*args, **kwargs):
        return {
            "session_id": "compile-session",
            "capabilities": [],
            "route_plan": {"route": None},
            "tools": [],
            "browser_launched": False,
            "execution_context": {"state": "executing"},
        }

    async def fake_close(session_id):
        closed.append(session_id)
        return {"session_id": session_id, "status": "closed"}

    sdk.orchestrator.mount = fake_mount
    sdk.orchestrator.close = fake_close

    result = await sdk.compile("https://example.com", goal="inspect")

    assert result["status"] == "compiled"
    assert closed == ["compile-session"]


@pytest.mark.asyncio
async def test_sdk_probe_summarizes_direct_tools_before_browser_actions():
    sdk = HydraSDK()
    observed_capability = {
        "id": "cap_observed_invoices",
        "name": "app__xhr_list_invoices",
        "tool_name": "xhr_list_invoices",
        "source_type": "observed_xhr",
        "side_effect": "read",
    }
    browser_capability = {
        "id": "cap_click_invoices",
        "name": "app__click_invoices",
        "tool_name": "click_invoices",
        "source_type": "browser_dom",
        "side_effect": "browser_mutation",
    }

    async def fake_mount(*args, **kwargs):
        return {
            "session_id": "probe-session",
            "target": "https://app.example",
            "status": "mounted",
            "tools": [
                {"name": "xhr_list_invoices"},
                {"name": "click_invoices"},
            ],
            "capabilities": [observed_capability, browser_capability],
            "route_plan": {
                "route": observed_capability,
                "ordered_capabilities": [observed_capability, browser_capability],
                "fallback_reasons": [],
            },
            "resources": ["hydra://sessions/probe-session/capabilities"],
            "browser_launched": True,
            "execution_context": {"route_selected": "browser_control"},
        }

    sdk.mount = fake_mount

    result = await sdk.probe("https://app.example", goal="list invoices")

    assert result["status"] == "probed"
    assert result["direct_capabilities"] == [observed_capability]
    assert result["browser_action_capabilities"] == [browser_capability]
    assert result["probe_summary"] == {
        "direct_capability_count": 1,
        "browser_action_capability_count": 1,
        "structured_source_counts": {"observed_xhr": 1},
        "preferred_route_source_type": "observed_xhr",
        "preferred_route_tool": "xhr_list_invoices",
        "browser_launched": True,
        "fallback_reason": None,
    }


@pytest.mark.asyncio
async def test_sdk_probe_reports_browser_fallback_when_no_direct_tools():
    sdk = HydraSDK()
    browser_capability = {
        "id": "cap_click_submit",
        "name": "form__click_submit",
        "tool_name": "click_submit",
        "source_type": "browser_dom",
        "side_effect": "browser_mutation",
    }

    async def fake_mount(*args, **kwargs):
        return {
            "session_id": "probe-browser-only-session",
            "target": "https://form.example",
            "status": "mounted",
            "tools": [{"name": "click_submit"}],
            "capabilities": [browser_capability],
            "route_plan": {
                "route": browser_capability,
                "ordered_capabilities": [browser_capability],
                "fallback_reasons": [],
            },
            "resources": [],
            "browser_launched": True,
            "execution_context": {"route_selected": "browser_control"},
        }

    sdk.mount = fake_mount

    result = await sdk.probe("https://form.example", goal="submit form")

    assert result["direct_capabilities"] == []
    assert result["browser_action_capabilities"] == [browser_capability]
    assert result["probe_summary"]["fallback_reason"] == "no_direct_capability"
    assert result["probe_summary"]["preferred_route_source_type"] == "browser_dom"


@pytest.mark.asyncio
async def test_sdk_mount_probe_off_does_not_run_probe_orchestrator():
    sdk = HydraSDK()
    async def fake_mount(*args, **kwargs):
        return {
            "session_id": "mount-probe-off-session",
            "status": "mounted",
            "tools": [],
            "capabilities": [],
            "route_plan": {"primary": None},
            "browser_launched": False,
            "execution_context": {"route_selected": "none"},
        }

    sdk.orchestrator.mount = fake_mount

    with mock.patch("hydra_aci.sdk.run_probe_loop") as run_probe_loop_mock:
        result = await sdk.mount("https://shop.example", goal="list products", probe="off")

    run_probe_loop_mock.assert_not_called()
    assert result["status"] == "mounted"


@pytest.mark.asyncio
async def test_legacy_mount_returns_probe_runtime_to_ready(monkeypatch):
    """A completed probe must not strand the public session in INGESTING."""
    from types import SimpleNamespace

    from hydra_aci.runtime.fsm import LifecycleEvent, LifecycleState

    sdk = HydraSDK()
    session_id = "probe-ready-session"

    async def fake_export(target, **_kwargs):
        session = await sdk.kernel.create_session(
            session_id, target, "inspect", "stealth"
        )
        session["capabilities"] = []
        await sdk.kernel.apply_event(session_id, LifecycleEvent.DISCOVER)
        await sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
        return {
            "session_id": session_id,
            "tools": [],
            "browser_launched": True,
        }

    async def fake_probe(_target, _session, _budget):
        await sdk.kernel.apply_event(session_id, LifecycleEvent.PROBE)
        return SimpleNamespace(
            direct_capabilities=[],
            replay_trace_id=None,
            to_dict=lambda: {"stop_reason": "complete"},
        )

    monkeypatch.setattr(sdk, "_export_dynamic_tools_legacy", fake_export)
    monkeypatch.setattr(sdk, "_run_probe_loop_bounded", fake_probe)

    mounted = await sdk._mount_legacy(
        "https://app.example", goal="inspect", probe="always"
    )

    assert mounted["status"] == "mounted"
    runtime = sdk.kernel.sessions[session_id]["runtime"]
    assert runtime.snapshot().state is LifecycleState.READY
    assert sdk.kernel.sessions[session_id]["state"] == SessionState.DISCOVERING


@pytest.mark.asyncio
async def test_sdk_probe_returns_probe_result_from_orchestrator():
    from hydra_aci.probe import ProbeBudget, probe_site

    sdk = HydraSDK()
    direct_capability = {
        "id": "cap_observed_products",
        "name": "shop__xhr_products",
        "tool_name": "xhr_products",
        "source_type": "observed_xhr",
        "side_effect": "read",
        "confidence": 0.9,
        "meta": {"identity": {"kind": "observed_xhr", "id": "products"}},
    }
    session_id = "probe-result-session"
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://shop.example/products",
        "goal": "list products",
        "capabilities": [direct_capability],
        "route_plan": {"route": direct_capability},
        "axtree": {},
        "fingerprint_hash": "fp-probe-result",
        "jit_tools": [],
        "sniffer": mock.MagicMock(get_endpoints=mock.Mock(return_value=[])),
    }

    async def fake_mount(*args, **kwargs):
        return {
            "session_id": session_id,
            "target": "https://shop.example/products",
            "status": "mounted",
            "tools": [],
            "capabilities": [direct_capability],
            "route_plan": {"route": direct_capability},
            "resources": [],
            "browser_launched": True,
            "execution_context": {"route_selected": "browser_control"},
        }

    sdk.mount = fake_mount

    expected_probe = probe_site(
        "https://shop.example/products",
        sdk.kernel.sessions[session_id],
        ProbeBudget(seconds=30, max_actions=20, max_requests=200),
    )
    with mock.patch("hydra_aci.sdk.run_probe_loop", return_value=expected_probe):
        result = await sdk.probe("https://shop.example/products", goal="list products")

    assert result["probe_result"]["stop_reason"] == "structured_match"
    assert result["probe_result"]["replay_trace_id"].startswith("probe_")
    assert result["replay_trace_id"] == result["probe_result"]["replay_trace_id"]
    assert sdk.kernel.sessions[session_id]["probe_result"]["stop_reason"] == "structured_match"


@pytest.mark.asyncio
async def test_sdk_call_tool_resolves_canonical_capability_id(monkeypatch):
    sdk = HydraSDK()
    session_id = "call-session"
    capability_id = "cap_123"
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "list products",
        "_registry_seed_tools": [
            {
                "name": "listProducts",
                "description": "List products",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "api_call", "method": "GET", "url": "https://shop.example/api/products"},
            }
        ],
        "capabilities": [{"id": capability_id, "name": "shop__listProducts", "tool_name": "listProducts"}],
        "capability_index": {capability_id: "listProducts"},
    }
    sdk.executor.execute = mock.AsyncMock(
        return_value={"success": True, "details": "ok"}
    )

    result = await sdk.call_tool(session_id, capability_id, {"limit": 5})

    sdk.executor.execute.assert_awaited_once()
    assert sdk.executor.execute.await_args.args[1]["action"] == "api_call"
    assert result["tool_name"] == "listProducts"
    assert result["requested_tool"] == capability_id


@pytest.mark.asyncio
async def test_call_tool_resolves_stale_capability_id_via_h8_id_map(tmp_path, monkeypatch):
    """H8 §7-C Task 5: a caller holding an id from a previous mount that has
    since drifted/rotated should still resolve to the capability now known
    under the new id, via ``archive.current_capability_id``, instead of
    failing with a not-found error.
    """
    from hydra_aci.heads.head8_archive import KnowledgeArchive
    sdk = HydraSDK(config=HydraConfig())
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "stale-id-memory.db"))
    session_id = "stale-id-session"
    old_id = "cap_old_list"
    new_id = "cap_new_list"
    sdk.archive.map_capability_id("shop.example", old_id, new_id, reason="drift")

    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "list products",
        "_registry_seed_tools": [
            {
                "name": "listProducts",
                "description": "List products",
                "parameters": {"type": "object", "properties": {}, "required": []},
                "meta": {"action": "api_call", "method": "GET", "url": "https://shop.example/api/products"},
            }
        ],
        "capabilities": [{"id": new_id, "name": "shop__listProducts", "tool_name": "listProducts"}],
        "capability_index": {new_id: "listProducts"},
    }
    sdk.executor.execute = mock.AsyncMock(
        return_value={"success": True, "details": "ok"}
    )

    result = await sdk.call_tool(session_id, old_id, {"limit": 5})

    sdk.executor.execute.assert_awaited_once()
    assert result["tool_name"] == "listProducts"
    assert result["requested_tool"] == old_id
    assert result["result"]["success"] is True


@pytest.mark.asyncio
async def test_export_dynamic_tools_cache_hit_restores_archived_capability_memory():
    sdk = HydraSDK()
    cached_tools = [
        {
            "name": "cached_list_products",
            "description": "List cached products",
            "parameters": {"type": "object", "properties": {}, "required": []},
            "meta": {"action": "api_call", "method": "GET", "url": "https://shop.example/api/products"},
        }
    ]
    archived_capabilities = [
        {
            "id": "archived_capability_id",
            "name": "shop__list_products",
            "tool_name": "cached_list_products",
            "source_type": "api",
            "confidence": 0.96,
        }
    ]
    archived_route_plan = {
        "route": archived_capabilities[0],
        "ordered_capabilities": archived_capabilities,
        "fallback_reasons": ["restored from H8 memory"],
    }
    cached_profile = {
        "fingerprint_hash": "fp-cache",
        "axtree": {"role": "RootWebArea"},
        "jit_tools": cached_tools,
        "discovered_apis": [],
        "capabilities": archived_capabilities,
        "route_plan": archived_route_plan,
    }

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(return_value=({"api_found": False}, cached_profile)),
    ), \
         mock.patch.object(sdk.archive, "check_drift", return_value=False), \
         mock.patch("uuid.uuid4", return_value="dynamic-cache-memory-session"):

        result = await sdk.export_dynamic_tools("https://shop.example/products", goal="list products")

    session = sdk.kernel.sessions[result["session_id"]]
    assert result["capabilities"][0]["name"] == "cached_list_products"
    assert result["route_plan"]["primary"]["capability_name"] == "cached_list_products"
    assert result["catalog_id"].startswith("catalog_")
    registry = session["capability_registry"]
    assert registry.resolve(result["capabilities"][0]["capability_id"]).descriptor.name == "cached_list_products"


@pytest.mark.asyncio
async def test_export_dynamic_tools_cache_hit_restores_archived_probe_memory():
    sdk = HydraSDK()
    cached_tools = [{"name": "xhr_orders", "description": "List orders", "meta": {"action": "api_call"}}]
    direct_capability = {
        "id": "cap_xhr_orders",
        "name": "shop__xhr_orders",
        "tool_name": "xhr_orders",
        "source_type": "observed_xhr",
        "side_effect": "read",
    }
    browser_capability = {
        "id": "cap_click_orders",
        "name": "shop__click_orders",
        "tool_name": "click_orders",
        "source_type": "browser_dom",
        "side_effect": "browser_mutation",
    }
    probe_memory = {
        "direct_capabilities": [direct_capability],
        "browser_action_capabilities": [browser_capability],
        "probe_summary": {
            "direct_capability_count": 1,
            "browser_action_capability_count": 1,
            "structured_source_counts": {"observed_xhr": 1},
            "preferred_route_source_type": "observed_xhr",
            "preferred_route_tool": "xhr_orders",
            "browser_launched": False,
            "fallback_reason": None,
        },
    }
    cached_profile = {
        "fingerprint_hash": "fp-cache",
        "axtree": {"role": "RootWebArea"},
        "jit_tools": cached_tools,
        "discovered_apis": [],
        "capabilities": [direct_capability, browser_capability],
        "route_plan": {"route": direct_capability},
        "probe_memory": probe_memory,
    }

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(return_value=({"api_found": False}, cached_profile)),
    ), \
         mock.patch.object(sdk.archive, "check_drift", return_value=False), \
         mock.patch("uuid.uuid4", return_value="dynamic-probe-memory-session"):

        result = await sdk.export_dynamic_tools("https://shop.example/orders", goal="list orders")

    session = sdk.kernel.sessions[result["session_id"]]
    assert session["probe_memory"] == probe_memory
    assert session["direct_capabilities"] == [direct_capability]
    assert session["browser_action_capabilities"] == [browser_capability]
    assert session["probe_summary"] == probe_memory["probe_summary"]


@pytest.mark.asyncio
async def test_sdk_probe_persists_probe_memory_to_h8():
    sdk = HydraSDK()
    direct_capability = {
        "id": "cap_xhr_invoices",
        "name": "app__xhr_invoices",
        "tool_name": "xhr_invoices",
        "source_type": "observed_xhr",
        "side_effect": "read",
    }
    browser_capability = {
        "id": "cap_click_invoice_tab",
        "name": "app__click_invoice_tab",
        "tool_name": "click_invoice_tab",
        "source_type": "browser_dom",
        "side_effect": "browser_mutation",
    }
    session_id = "probe-persist-session"
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://app.example/invoices",
        "goal": "list invoices",
        "axtree": {"role": "RootWebArea"},
        "fingerprint_hash": "fp-probe",
        "jit_tools": [{"name": "xhr_invoices", "description": "List invoices"}],
        "sniffer": mock.MagicMock(get_endpoints=mock.Mock(return_value=[{"url": "/api/invoices"}])),
    }

    async def fake_mount(*args, **kwargs):
        return {
            "session_id": session_id,
            "target": "https://app.example/invoices",
            "status": "mounted",
            "tools": sdk.kernel.sessions[session_id]["jit_tools"],
            "capabilities": [direct_capability, browser_capability],
            "route_plan": {"route": direct_capability},
            "resources": [],
            "browser_launched": True,
            "execution_context": {"route_selected": "browser_control"},
        }

    sdk.mount = fake_mount

    with mock.patch.object(sdk.archive, "save_profile") as save_profile:
        result = await sdk.probe("https://app.example/invoices", goal="list invoices")

    session = sdk.kernel.sessions[session_id]
    save_kwargs = save_profile.call_args.kwargs
    assert result["probe_summary"]["preferred_route_source_type"] == "observed_xhr"
    assert session["probe_memory"]["probe_summary"] == result["probe_summary"]
    assert save_kwargs["domain"] == "app.example"
    assert save_kwargs["probe_memory"] == session["probe_memory"]
    assert save_kwargs["capabilities"] == [direct_capability, browser_capability]
    assert save_kwargs["route_plan"] == {"route": direct_capability}


def test_sdk_memory_facade_exports_imports_and_forgets_domain(tmp_path):
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    sdk = HydraSDK(config=HydraConfig())
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "sdk-memory.db"))
    sdk.archive.save_auth_pattern("shop.example", "login", {"fields": [{"role": "textbox"}]})

    bundle = sdk.memory.export("shop.example")

    assert bundle["domain"] == "shop.example"
    assert bundle["auth_patterns"][0]["pattern_name"] == "login"

    sdk.memory.forget("shop.example")
    assert sdk.memory.stats("shop.example") == {
        "domains": 0,
        "auth_patterns": 0,
        "verified_workflows": 0,
        "crawl_maps": 0,
        "drift_fingerprints": 0,
        "id_maps": 0,
    }

    sdk.memory.import_(bundle)
    assert sdk.memory.stats("shop.example")["auth_patterns"] == 1

    with pytest.raises(ValueError):
        sdk.memory.import_(
            {
                "domain": "shop.example",
                "auth_patterns": [
                    {
                        "pattern_name": "bad",
                        "pattern": {"api_key": "HYDRA_CANARY_SECRET"},
                    }
                ],
            }
        )


@pytest.mark.asyncio
async def test_mount_cache_hit_hydrates_h8_web_memory_into_session(tmp_path):
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    sdk = HydraSDK(config=HydraConfig())
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "mount-memory.db"))
    capability = {
        "id": "cap_shop_list",
        "name": "shop__list",
        "tool_name": "list_products",
        "source_type": "openapi",
        "side_effect": "read",
        "input_schema": {"type": "object", "properties": {}},
    }
    sdk.archive.save_profile(
        "shop.example",
        "fp",
        {"role": "RootWebArea"},
        [{"name": "list_products", "description": "List products"}],
        [],
        capabilities=[capability],
        route_plan={"route": capability},
    )
    sdk.archive.save_auth_pattern("shop.example", "login", {"fields": [{"role": "textbox"}]})
    sdk.archive.save_verified_workflow("shop.example", "wf_list", {"steps": [{"capability_id": "cap_shop_list"}]})
    sdk.archive.save_crawl_map("shop.example", {"nodes": [{"url_hash": "home"}], "edges": []})
    sdk.archive.save_drift_fingerprint(
        "shop.example",
        "cap_shop_list",
        sdk._capability_drift_fingerprint(capability),
    )
    sdk.archive.map_capability_id("shop.example", "cap_shop_old", "cap_shop_list", reason="refresh")

    result = await sdk.mount("https://shop.example/products", goal="list products", probe="off")

    session = sdk.kernel.sessions[result["session_id"]]
    assert result["browser_launched"] is False
    assert result["h8_memory_summary"] == {
        "domains": 1,
        "auth_patterns": 1,
        "verified_workflows": 1,
        "crawl_maps": 1,
        "drift_fingerprints": 1,
        "id_maps": 1,
    }
    assert session["h8_memory"]["auth_patterns"][0]["pattern_name"] == "login"
    assert session["h8_memory"]["verified_workflows"][0]["workflow_id"] == "wf_list"
    assert session["h8_memory"]["crawl_map"]["nodes"] == [{"url_hash": "home"}]
    assert session["h8_memory"]["id_maps"][0]["current_id"] == "cap_shop_list"


@pytest.mark.asyncio
async def test_maybe_replay_auth_pattern_noop_without_credentials(monkeypatch):
    sdk = HydraSDK()
    replay_spy = mock.AsyncMock()
    monkeypatch.setattr("hydra_aci.sdk.replay_auth_pattern", replay_spy)
    session = {"h8_memory": {"auth_patterns": [{"pattern_name": "login", "pattern": {}}]}}

    result = await sdk._maybe_replay_auth_pattern(session, "shop.example", {})

    assert result is None
    replay_spy.assert_not_awaited()
    assert "compiled_form" not in session


@pytest.mark.asyncio
async def test_maybe_replay_auth_pattern_noop_without_stored_patterns(monkeypatch):
    sdk = HydraSDK()
    replay_spy = mock.AsyncMock()
    monkeypatch.setattr("hydra_aci.sdk.replay_auth_pattern", replay_spy)
    session = {"h8_memory": {"auth_patterns": []}}

    result = await sdk._maybe_replay_auth_pattern(session, "shop.example", {"password": "hunter2"})

    assert result is None
    replay_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_maybe_replay_auth_pattern_invokes_replay_when_gated_open(monkeypatch):
    sdk = HydraSDK()
    fake_result = {
        "attempted": True,
        "success": True,
        "pattern_name": "login",
        "fields_filled": ["password"],
    }
    replay_spy = mock.AsyncMock(return_value=fake_result)
    monkeypatch.setattr("hydra_aci.sdk.replay_auth_pattern", replay_spy)
    monkeypatch.setattr(
        HydraSDK,
        "_compiled_form_from_session",
        lambda self, session: {
            "fields": [{"name": "Password", "role": "textbox", "field_type": "password"}],
            "button": {},
        },
    )
    session = {
        "session_id": "sess-1",
        "h8_memory": {"auth_patterns": [{"pattern_name": "login", "pattern": {}}]},
    }

    result = await sdk._maybe_replay_auth_pattern(session, "shop.example", {"password": "hunter2"})

    replay_spy.assert_awaited_once()
    assert result == fake_result
    assert session["auth_replay_result"] == fake_result
    assert session["compiled_form"]["fields"][0]["name"] == "Password"


@pytest.mark.asyncio
async def test_maybe_replay_auth_pattern_records_event_on_failure(monkeypatch):
    sdk = HydraSDK()

    def _boom(self, session):
        raise RuntimeError("boom")

    monkeypatch.setattr(HydraSDK, "_compiled_form_from_session", _boom)
    session = {
        "session_id": "sess-1",
        "h8_memory": {"auth_patterns": [{"pattern_name": "login", "pattern": {}}]},
        "events": [],
    }

    result = await sdk._maybe_replay_auth_pattern(session, "shop.example", {"password": "hunter2"})

    assert result is None
    assert session["events"][-1] == {
        "source": "H8",
        "event": "auth_replay_failed",
        "reason": "RuntimeError",
    }


def test_sync_session_capabilities_persists_h8_drift_fingerprints(tmp_path):
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    sdk = HydraSDK(config=HydraConfig())
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "sync-memory.db"))
    session_id = "fingerprint-session"
    capability = {
        "id": "cap_api_list",
        "name": "api__list",
        "tool_name": "list_products",
        "source_type": "openapi",
        "side_effect": "read",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "output_schema": {"type": "array"},
        "verifier": {"type": "json_schema"},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://api.example/products",
            "identity": {"kind": "openapi", "path_hash": "p1"},
        },
    }
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://api.example/products",
        "goal": "list products",
        "head_capabilities": [capability],
        "jit_tools": [],
    }

    sdk._sync_session_capabilities(session_id)

    fingerprints = sdk.archive.get_drift_fingerprints("api.example")
    assert fingerprints[0]["capability_id"] == "cap_api_list"
    assert fingerprints[0]["fingerprint"]["schema_hash"]
    assert fingerprints[0]["fingerprint"]["identity_hash"]


def test_h8_drift_fingerprint_detects_dom_path_change(tmp_path):
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    domain = "shop.example"
    capability_id = "cap_shop_link"

    def make_link_capability(tree_path: str) -> dict:
        return {
            "id": capability_id,
            "name": "shop__navigate_details",
            "tool_name": "navigate_details",
            "source_type": "html_link",
            "side_effect": "read",
            "input_schema": {"type": "object", "properties": {}, "required": []},
            "output_schema": None,
            "verifier": {"type": "none", "checks": []},
            "meta": {
                "identity": {
                    "kind": "html_link",
                    "role": "link",
                    "name_hash": "namehash123",
                    "name_length": 7,
                    "url_hash": "urlhash456",
                    "url_length": 20,
                    "path": "/details",
                    "tree_path": tree_path,
                }
            },
        }

    cap_a = make_link_capability("0.1")
    cap_b = make_link_capability("0.3")

    fp_a = HydraSDK._capability_drift_fingerprint(cap_a)
    fp_b = HydraSDK._capability_drift_fingerprint(cap_b)

    assert fp_a["dom_path_hash"] != fp_b["dom_path_hash"]
    assert fp_a["schema_hash"] == fp_b["schema_hash"]

    archive = KnowledgeArchive(db_path=str(tmp_path / "dom-path-drift.db"))
    archive.save_drift_fingerprint(domain, capability_id, fp_a)

    assert archive.detect_capability_drift(domain, capability_id, fp_b) is True


def test_sync_session_capabilities_rotates_id_and_maps_old_to_new_on_drift(tmp_path):
    """H8 §7-C Task 5: a true in-place drift (same declared id, changed
    underlying schema/identity) must mint a fresh stable id and register the
    old->new mapping in H8, so a caller holding the stale id can still
    resolve later via ``archive.current_capability_id``.
    """
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    sdk = HydraSDK(config=HydraConfig())
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "rotate-memory.db"))
    session_id = "rotate-session"
    domain = "api.example"

    def make_capability(path_hash: str, prop_type: str) -> dict:
        return {
            "id": "X",
            "name": "api__list",
            "namespace": "api.example",
            "tool_name": "list_products",
            "source_type": "openapi",
            "side_effect": "read",
            "input_schema": {"type": "object", "properties": {"q": {"type": prop_type}}},
            "output_schema": {"type": "array"},
            "verifier": {"type": "json_schema"},
            "meta": {
                "action": "api_call",
                "method": "GET",
                "url": "https://api.example/products",
                "identity": {"kind": "openapi", "path_hash": path_hash},
            },
        }

    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://api.example/products",
        "goal": "list products",
        "head_capabilities": [make_capability("p1", "string")],
        "jit_tools": [],
    }
    sdk._sync_session_capabilities(session_id)

    # Baseline established on the first sync; nothing has drifted yet.
    assert sdk.archive.current_capability_id(domain, "X") == "X"

    sdk.kernel.sessions[session_id]["head_capabilities"] = [make_capability("p2", "integer")]
    sdk._sync_session_capabilities(session_id)

    new_id = sdk.archive.current_capability_id(domain, "X")
    assert new_id != "X"

    id_maps = sdk.archive.export_memory(domain)["id_maps"]
    matching = [row for row in id_maps if row["old_id"] == "X"]
    assert matching, "expected an h8_id_maps row mapping old id 'X'"
    assert matching[0]["current_id"] == new_id
    assert "drift" in matching[0]["reason"].lower()


@pytest.mark.asyncio
async def test_export_dynamic_tools_rejects_cache_when_h8_capability_fingerprint_drifted(tmp_path):
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    sdk = HydraSDK(config=HydraConfig())
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "drift-memory.db"))
    cached_capability = {
        "id": "cap_api_list",
        "name": "shop__list",
        "tool_name": "list_products",
        "source_type": "openapi",
        "side_effect": "read",
        "input_schema": {"type": "object", "properties": {"old": {"type": "string"}}},
        "meta": {"identity": {"path_hash": "old"}},
    }
    sdk.archive.save_profile(
        "shop.example",
        "fp-old",
        {"role": "RootWebArea"},
        [{"name": "list_products", "description": "Cached list"}],
        [],
        capabilities=[cached_capability],
        route_plan={"route": cached_capability},
    )
    sdk.archive.save_drift_fingerprint(
        "shop.example",
        "cap_api_list",
        {
            "schema_hash": "known-newer-shape",
            "output_schema_hash": "known",
            "source_type": "openapi",
            "side_effect": "read",
            "verifier_hash": "known",
            "identity_hash": "known",
        },
    )

    fresh_capability = {
        "id": "cap_api_list_fresh",
        "name": "shop__list_fresh",
        "tool_name": "list_products_fresh",
        "source_type": "openapi",
        "side_effect": "read",
        "input_schema": {"type": "object", "properties": {"new": {"type": "string"}}},
    }

    async def fake_launch(session_id, target, goal, mode, *args, **kwargs):
        session = await sdk.kernel.create_session(session_id, target, goal, mode)
        context = kwargs.get("context")
        if context is not None:
            context.mark_browser_launched(True)
        session["enclave"] = mock.AsyncMock()
        session["sniffer"] = mock.MagicMock(get_endpoints=mock.Mock(return_value=[]))
        session["fingerprint_hash"] = "fp-fresh"
        session["axtree"] = {"role": "RootWebArea"}
        session["execution_context"] = context
        return session, mock.AsyncMock()

    async def fake_compile(session_id, domain, api_results):
        session = sdk.kernel.sessions[session_id]
        session["jit_tools"] = [{"name": "list_products_fresh", "description": "Fresh list"}]
        session["capabilities"] = [fresh_capability]
        session["route_plan"] = {"route": fresh_capability}

    with mock.patch.object(sdk, "_launch", mock.AsyncMock(side_effect=fake_launch)) as launch, \
         mock.patch.object(sdk, "_compile", mock.AsyncMock(side_effect=fake_compile)):
        result = await sdk.export_dynamic_tools("https://shop.example/products", goal="list products")

    assert launch.await_count == 1
    assert result["browser_launched"] is True
    assert result["tools"][0]["name"] == "list_products_fresh"
    assert sdk.archive.get_drift_fingerprints("shop.example")[0]["stale"] is True


@pytest.mark.asyncio
async def test_refresh_schemas_stores_head_emitted_capability_catalog():
    sdk = HydraSDK()
    session_id = "refresh-capability-session"
    page = mock.AsyncMock()
    tree = {
        "role": "RootWebArea",
        "name": "Shop",
        "children": [{"role": "button", "name": "Buy"}],
    }
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://shop.example/products?token=secret",
        "goal": "buy product",
        "enclave": mock.Mock(page=page),
    }

    with mock.patch.object(
        sdk.compiler,
        "compile_tree",
        mock.AsyncMock(return_value={"simplified": tree, "fingerprint": "fp-refresh"}),
    ), \
         mock.patch.object(sdk.compiler, "to_markdown", return_value="# Shop"):

        await sdk.refresh_schemas(
            session_id,
            {
                "fallback_tools": [
                    {
                        "name": "api_list_products",
                        "description": "List products",
                        "parameters": {"type": "object", "properties": {}, "required": []},
                        "meta": {
                            "action": "api_call",
                            "method": "GET",
                            "url": "https://shop.example/api/products",
                        },
                    }
                ]
            },
        )

    session = sdk.kernel.sessions[session_id]
    assert session["capabilities"]
    assert session["route_plan"]["route"]["tool_name"] == "api_list_products"
    assert session["capability_index"][session["capabilities"][0]["id"]]
    assert "token=secret" not in json.dumps(session["capabilities"], default=str)


def test_sync_session_capabilities_merges_head_native_catalog_without_duplication():
    sdk = HydraSDK()
    session_id = "merge-capability-session"
    native_openapi = {
        "id": "cap_h1",
        "name": "shop__listProducts",
        "namespace": "shop.example",
        "description": "List products from H1",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "source_type": "openapi",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.99,
        "verifier": {"type": "none", "checks": []},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": "listProducts",
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "identity": {"kind": "openapi", "endpoint_hash": "same"},
        },
    }
    duplicate_from_h4 = {
        **native_openapi,
        "id": "cap_h4_duplicate",
        "description": "List products from H4",
        "confidence": 0.5,
    }
    browser_fallback = {
        "id": "cap_browser",
        "name": "shop__clickProducts",
        "namespace": "shop.example",
        "description": "Click products",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "source_type": "browser_dom",
        "auth_required": False,
        "side_effect": "browser_mutation",
        "confidence": 0.5,
        "verifier": {"type": "none", "checks": []},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": "clickProducts",
        "meta": {
            "action": "click",
            "role": "button",
            "target_name": "Products",
            "identity": {"kind": "button", "name_hash": "products"},
        },
    }
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "list products",
        "jit_tools": [],
        "head_capabilities": [native_openapi],
    }

    with mock.patch.object(
        sdk.schema_engine,
        "compile_capabilities",
        return_value=[duplicate_from_h4, browser_fallback],
    ):
        capabilities = sdk._sync_session_capabilities(session_id)

    assert [cap["id"] for cap in capabilities] == ["cap_h1", "cap_browser"]
    assert sdk.kernel.sessions[session_id]["route_plan"]["route"]["id"] == "cap_h1"
    assert sdk.kernel.sessions[session_id]["capability_index"]["cap_h1"] == "listProducts"


@pytest.mark.asyncio
async def test_h8_verified_workflow_replays_by_stable_id_across_drift(tmp_path, monkeypatch):
    import hydra_aci.adapters.mcp as mcp_module
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    sdk = HydraSDK()
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "workflow-replay.db"))
    domain = "shop.example"
    sdk.archive.save_verified_workflow(
        domain,
        "wf_search",
        {
            "steps": [{"capability_id": "cap_v1", "args_schema_hash": "s1"}],
            "preconditions": ["logged_in"],
            "postconditions": ["results_visible"],
            "verified": True,
        },
    )
    sdk.archive.map_capability_id(domain, "cap_v1", "cap_v2", reason="drift")

    session_id = "workflow-replay-session"
    session = {
        "session_id": session_id,
        "target": f"https://{domain}",
        "goal": "search products",
        "jit_tools": [],
        "head_capabilities": [
            {
                "id": "cap_v2",
                "name": "shop_example__search_v2",
                "namespace": domain,
                "description": "Search v2",
                "input_schema": {"type": "object", "properties": {}, "required": []},
                "output_schema": None,
                "source_type": "api",
                "auth_required": False,
                "side_effect": "read",
                "confidence": 0.9,
                "verifier": {"type": "none", "checks": []},
                "fallback_chain": [],
                "redaction_policy": {},
                "tool_name": "search_v2",
                "meta": {
                    "action": "api_call",
                    "method": "GET",
                    "url": "https://shop.example/api/search",
                },
            }
        ],
        "capabilities": [],
    }
    sdk.kernel.sessions[session_id] = session
    sdk._hydrate_session_h8_memory(session, domain)
    sdk._sync_session_capabilities(session_id)

    calls = []

    class FakeMCPAdapter:
        def __init__(self, sdk_instance):
            self.sdk = sdk_instance

        async def call_tool(self, session_id_arg, tool, arguments):
            calls.append((session_id_arg, tool, arguments))
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    monkeypatch.setattr(mcp_module, "MCPAdapter", FakeMCPAdapter)

    sdk.approve_tool(session_id, "workflow_wf_search", {})
    result = await sdk.call_tool(session_id, "workflow_wf_search", {})

    assert calls == [(session_id, "search_v2", {})]
    assert result["result"]["steps"][0]["capability_id"] == "cap_v2"
    assert result["result"]["success"] is True


@pytest.mark.asyncio
async def test_replay_verified_workflow_redaction(tmp_path, monkeypatch):
    """Mandatory canary-secret redaction test for verified-workflow replay."""
    import hydra_aci.adapters.mcp as mcp_module
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    canary = "HYDRA_CANARY_SECRET_wf9f2"
    sdk = HydraSDK()
    sdk.archive = KnowledgeArchive(db_path=str(tmp_path / "workflow-redaction.db"))
    domain = "shop.example"
    sdk.archive.save_verified_workflow(
        domain,
        "wf_login",
        {
            "steps": [{"capability_id": "cap_login", "args_schema_hash": "s1"}],
            "preconditions": [],
            "postconditions": ["logged_in"],
            "verified": True,
        },
    )

    session_id = "workflow-redaction-session"
    session = {
        "session_id": session_id,
        "target": f"https://{domain}",
        "goal": "log in",
        "jit_tools": [],
        "head_capabilities": [
            {
                "id": "cap_login",
                "name": "shop_example__login",
                "namespace": domain,
                "description": "Log in",
                "input_schema": {"type": "object", "properties": {}, "required": []},
                "output_schema": None,
                "source_type": "html_form",
                "auth_required": False,
                "side_effect": "browser_mutation",
                "confidence": 0.7,
                "verifier": {"type": "postcondition", "checks": ["logged_in"]},
                "fallback_chain": [],
                "redaction_policy": {},
                "tool_name": "login",
                "meta": {
                    "action": "click",
                    "role": "button",
                    "target_name": "Log in",
                    "postcondition": {"type": "logged_in"},
                },
            }
        ],
        "capabilities": [],
        "events": [],
    }
    sdk.kernel.sessions[session_id] = session
    sdk._hydrate_session_h8_memory(session, domain)
    sdk._sync_session_capabilities(session_id)

    calls = []

    class FakeMCPAdapter:
        def __init__(self, sdk_instance):
            self.sdk = sdk_instance

        async def call_tool(self, session_id_arg, tool, arguments):
            calls.append((session_id_arg, tool, arguments))
            return {"content": [{"type": "text", "text": "Success: logged in"}], "isError": False}

    monkeypatch.setattr(mcp_module, "MCPAdapter", FakeMCPAdapter)

    sdk.approve_tool(
        session_id, "workflow_wf_login", {"password": canary}
    )
    result = await sdk.call_tool(session_id, "workflow_wf_login", {"password": canary})

    # Confirms the workflow-replay path (not the plain JIT-tool fallback) ran:
    # dispatch resolved the step's capability id ("cap_login") to its tool name.
    assert calls == [(session_id, "login", {"password": canary})]

    haystack = json.dumps(result, default=str)
    haystack += json.dumps(session.get("events", []), default=str)

    assert canary not in haystack


@pytest.mark.asyncio
async def test_refresh_schemas_collects_h1_and_h2_native_capability_catalogs():
    sdk = HydraSDK()
    session_id = "refresh-native-head-catalog-session"
    page = mock.AsyncMock()
    h1_capability = {
        "id": "cap_h1_openapi",
        "name": "shop__listProducts",
        "namespace": "shop.example",
        "description": "List products",
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "source_type": "openapi",
        "auth_required": False,
        "side_effect": "read",
        "confidence": 0.9,
        "verifier": {"type": "none", "checks": []},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": "listProducts",
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://shop.example/api/products",
            "identity": {"kind": "openapi", "endpoint_hash": "products"},
        },
    }
    h2_capability = {
        "id": "cap_h2_form",
        "name": "shop__submit_form_search",
        "namespace": "shop.example",
        "description": "Search form",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "source_type": "html_form",
        "auth_required": False,
        "side_effect": "browser_mutation",
        "confidence": 0.6,
        "verifier": {"type": "none", "checks": []},
        "fallback_chain": [],
        "redaction_policy": {},
        "tool_name": "submit_form_search",
        "meta": {
            "action": "click",
            "role": "button",
            "target_name": "Search",
            "identity": {"kind": "html_form", "fields": ["query"]},
        },
    }
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://shop.example",
        "goal": "search products",
        "enclave": mock.Mock(page=page),
    }

    with mock.patch.object(
        sdk.compiler,
        "compile_tree",
        mock.AsyncMock(
            return_value={
                "simplified": {"role": "RootWebArea", "children": []},
                "fingerprint": "fp-native",
            }
        ),
    ), \
         mock.patch.object(sdk.compiler, "to_markdown", return_value="# Shop"), \
         mock.patch.object(sdk.scout, "compile_capabilities", return_value=[h1_capability]), \
         mock.patch.object(sdk.compiler, "compile_capabilities", return_value=[h2_capability]), \
         mock.patch.object(sdk.schema_engine, "compile_schema", return_value=[]):

        await sdk.refresh_schemas(
            session_id,
            {"api_type": "openapi", "fallback_tools": []},
        )

    session = sdk.kernel.sessions[session_id]
    assert [cap["id"] for cap in session["head_capabilities"]] == [
        "cap_h1_openapi",
        "cap_h2_form",
    ]
    assert {cap["id"] for cap in session["capabilities"]} >= {"cap_h1_openapi", "cap_h2_form"}


@pytest.mark.asyncio
async def test_compile_stage_includes_sniffer_tools_in_capability_catalog():
    sdk = HydraSDK()
    session_id = "compile-sniffer-capability-session"
    page = mock.AsyncMock()
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://app.example/dashboard",
        "goal": "list invoices",
        "enclave": mock.Mock(page=page),
        "sniffer": mock.Mock(
            to_api_tools=mock.Mock(
                return_value=[
                    {
                        "name": "xhr_list_invoices",
                        "description": "List invoices observed from XHR",
                        "parameters": {"type": "object", "properties": {}, "required": []},
                        "meta": {
                            "action": "api_call",
                            "method": "GET",
                            "url": "https://app.example/api/invoices",
                            "source_type": "observed_xhr",
                            "source_head": "H3",
                        },
                    }
                ]
            )
        ),
    }

    with mock.patch.object(
        sdk.compiler,
        "compile_tree",
        mock.AsyncMock(
            return_value={
                "simplified": {"role": "RootWebArea", "name": "App", "children": []},
                "fingerprint": "fp-sniffer",
            }
        ),
    ), \
         mock.patch.object(sdk.compiler, "to_markdown", return_value="# App"), \
         mock.patch.object(sdk.archive.vector_store, "index_tools"):

        await sdk._compile(session_id, "app.example", {"api_found": False, "fallback_tools": []})

    session = sdk.kernel.sessions[session_id]
    assert any(cap["tool_name"] == "xhr_list_invoices" for cap in session["capabilities"])
    xhr_capability = next(cap for cap in session["capabilities"] if cap["tool_name"] == "xhr_list_invoices")
    assert xhr_capability["source_type"] == "observed_xhr"
    assert session["route_plan"]["route"]["tool_name"] == "xhr_list_invoices"


@pytest.mark.asyncio
async def test_sdk_mock_execute():
    sdk = HydraSDK()
    
    # Mocking external calls (Protocol Scout, Playwright Enclave start, etc.)
    with mock.patch.object(sdk.scout, "scout", return_value={"api_found": False}), \
         mock.patch("playwright.async_api.async_playwright") as mock_pw:
        
        # Configure playwright mock page & context
        mock_page = mock.AsyncMock()
        mock_page.url = "https://example.com"
        mock_page.content.return_value = "<html><body><button>Click me</button></body></html>"
        mock_page.accessibility.snapshot.return_value = {
            "role": "RootWebArea",
            "name": "Example Page",
            "children": [{"role": "button", "name": "Click me"}]
        }
        
        mock_context = mock.AsyncMock()
        mock_context.new_page.return_value = mock_page
        
        mock_browser = mock.AsyncMock()
        mock_browser.new_context.return_value = mock_context
        
        mock_pw.start = mock.AsyncMock()
        mock_pw.return_value.start.return_value = mock_browser
        
        session_mock = {
            "session_id": "mock-session-id",
            "enclave": mock.AsyncMock(),
            "_registry_seed_tools": [{"name": "click_click_me", "meta": {"action": "click", "target_name": "Click me"}}],
            "axtree": {},
            "fingerprint_hash": "mock_hash"
        }
        session_mock["enclave"].start.return_value = mock_page

        async def mock_governed_action(page, tool_meta, arguments, session_id):
            context = sdk.kernel.sessions[session_id]["execution_context"]
            context.mark_head("H5", "enforced", detail=tool_meta["action"])
            return {"success": True}
        
        # Patch the start method of Enclave directly for reliability
        with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
             mock.patch.object(sdk.kernel, "transition_state"), \
             mock.patch.object(sdk.archive, "get_profile", return_value=None), \
             mock.patch.object(sdk.archive, "search_tools", return_value=[{"name": "click_click_me", "meta": {"action": "click", "target_name": "Click me"}}]), \
             mock.patch.object(sdk.archive, "save_profile") as mock_save, \
             mock.patch.object(sdk.archive, "log_execution") as mock_log, \
             mock.patch.object(
                 sdk,
                 "_execute_browser_navigation",
                 mock.AsyncMock(return_value={"success": True, "url": "https://example.com"}),
             ) as navigation_mock, \
             mock.patch.object(
                 sdk.executor,
                 "execute",
                 mock.AsyncMock(side_effect=mock_governed_action),
             ) as execute_mock:
            
            # Populate the dict directly so kernel has access to it
            sdk.kernel.sessions["mock-session-id"] = session_mock
            
            # Mock refresh_schemas to directly load tools in session mock
            async def mock_refresh(session_id, api_results=None):
                # Put the mock tools in the session's registry seed
                sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
                    {"name": "click_click_me", "description": "Clicks click me button", "meta": {"action": "click", "target_name": "Click me"}}
                ]
            sdk.refresh_schemas = mock_refresh
            
            # Run the sdk execution with custom mocked session ID
            # Let's patch uuid.uuid4 to return a fixed mock session ID
            with mock.patch("uuid.uuid4", return_value="mock-session-id"):
                res = await sdk.execute(
                    target="example.com",
                    goal="click button labeled 'Click me'"
                )
            
            assert res["status"] == "completed"
            assert res["tools_generated"] == 1
            assert len(res["trace"]) == 1
            assert res["trace"][0]["tool"] == "click_click_me"
            assert res["execution_context"]["route_selected"] == "browser_control"
            assert res["execution_context"]["browser_launched"] is True
            assert res["execution_context"]["terminal"] is True
            assert res["execution_context"]["kernel_state"] == "teardown"
            assert res["execution_context"]["session_open"] is False
            assert res["execution_context"]["head_checkpoints"]["H5"] == {
                "status": "enforced",
                "detail": "click",
            }
            
            mock_save.assert_called_once()
            mock_log.assert_called_once()
            navigation_mock.assert_awaited_once()
            assert navigation_mock.await_args.args[1:] == (
                "mock-session-id",
                "https://example.com",
            )
            execute_mock.assert_awaited_once()
            assert execute_mock.await_args.args[1]["action"] == "click"


def test_api_first_binds_enum_value_from_goal_text():
    tool = {
        "name": "api_list_products",
        "description": "List products by status",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["active", "inactive", "archived"],
                },
            },
            "required": ["status"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/products",
            "query_params": ["status"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "list active products") == {
        "status": "active"
    }


def test_api_first_binds_schema_default_when_goal_has_no_required_value():
    tool = {
        "name": "api_list_products",
        "description": "List products",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "default": 25,
                },
            },
            "required": ["limit"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/products",
            "query_params": ["limit"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "list products") == {
        "limit": 25
    }


def test_api_first_goal_value_overrides_schema_default():
    tool = {
        "name": "api_list_products",
        "description": "List products",
        "parameters": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "default": 25,
                },
            },
            "required": ["limit"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/products",
            "query_params": ["limit"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "list products limit 10") == {
        "limit": 10
    }


def test_api_first_does_not_bind_schema_example_as_real_value():
    tool = {
        "name": "api_list_products",
        "description": "List products",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "example": "shoes",
                },
            },
            "required": ["category"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/products",
            "query_params": ["category"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "list products") is None


def test_api_first_binds_authorization_header_from_bearer_token_goal():
    tool = {
        "name": "api_list_private_docs",
        "description": "List private docs",
        "parameters": {
            "type": "object",
            "properties": {
                "Authorization": {"type": "string"},
            },
            "required": ["Authorization"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/private/docs",
            "header_params": ["Authorization"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'list private docs with bearer token "tok-123"',
    ) == {"Authorization": "Bearer tok-123"}


def test_api_first_binds_generated_bearer_authorization_with_other_required_fields():
    tool = {
        "name": "api_search_private_docs",
        "description": "Search private docs",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "Authorization": {
                    "type": "string",
                    "x-hydra-sensitive": True,
                    "x-hydra-auth-scheme": "bearer",
                },
            },
            "required": ["query", "Authorization"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/private/docs",
            "query_params": ["query"],
            "header_params": ["Authorization"],
            "sensitive_params": ["Authorization"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'search private docs query "hydra" with bearer token "tok-123"',
    ) == {"query": "hydra", "Authorization": "Bearer tok-123"}


def test_api_first_binds_generated_basic_authorization_from_named_credentials():
    tool = {
        "name": "api_get_current_user",
        "description": "Get current user",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "Authorization": {
                    "type": "string",
                    "x-hydra-sensitive": True,
                    "x-hydra-auth-scheme": "basic",
                },
            },
            "required": ["query", "Authorization"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/me",
            "query_params": ["query"],
            "header_params": ["Authorization"],
            "sensitive_params": ["Authorization"],
        },
    }

    encoded = base64.b64encode(b"ada:lovelace").decode("ascii")
    assert HydraSDK._bind_api_first_arguments(
        tool,
        'get current user query "profile" with basic username "ada" password "lovelace"',
    ) == {"query": "profile", "Authorization": f"Basic {encoded}"}


def test_api_first_binds_generated_basic_authorization_from_full_header():
    tool = {
        "name": "api_get_current_user",
        "description": "Get current user",
        "parameters": {
            "type": "object",
            "properties": {
                "Authorization": {
                    "type": "string",
                    "x-hydra-sensitive": True,
                    "x-hydra-auth-scheme": "basic",
                },
            },
            "required": ["Authorization"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/me",
            "header_params": ["Authorization"],
            "sensitive_params": ["Authorization"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'get current user with basic auth "Basic YWRhOmxvdmVsYWNl"',
    ) == {"Authorization": "Basic YWRhOmxvdmVsYWNl"}


def test_api_first_binds_api_key_header_from_goal():
    tool = {
        "name": "api_list_private_docs",
        "description": "List private docs",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "X-API-Key": {
                    "type": "string",
                    "x-hydra-sensitive": True,
                },
            },
            "required": ["query", "X-API-Key"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/private/docs",
            "query_params": ["query"],
            "header_params": ["X-API-Key"],
            "sensitive_params": ["X-API-Key"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'search private docs query "hydra" with api key "sk-test-123"',
    ) == {"query": "hydra", "X-API-Key": "sk-test-123"}


def test_api_first_binds_nested_json_body_from_named_goal_values():
    tool = {
        "name": "api_create_customer",
        "description": "Create customer",
        "parameters": {
            "type": "object",
            "properties": {
                "customer": {
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["email", "name"],
                }
            },
            "required": ["customer"],
        },
        "meta": {
            "action": "api_call",
            "method": "POST",
            "url": "https://example.com/customers",
            "body_params": ["customer"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'create customer email "ada@example.com" name "Ada Lovelace"',
    ) == {"customer": {"email": "ada@example.com", "name": "Ada Lovelace"}}


def test_api_first_binds_numeric_path_and_query_fields_by_name():
    tool = {
        "name": "api_get_order_page",
        "description": "Get order page",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "integer"},
                "page": {"type": "integer"},
            },
            "required": ["order_id", "page"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/orders/{order_id}",
            "path_params": ["order_id"],
            "query_params": ["page"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "get order 123 page 2") == {
        "order_id": 123,
        "page": 2,
    }


def test_api_first_does_not_reuse_unnamed_numeric_value_for_multiple_required_fields():
    tool = {
        "name": "api_get_order_page",
        "description": "Get order page",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "integer"},
                "page": {"type": "integer"},
            },
            "required": ["order_id", "page"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/orders/{order_id}",
            "path_params": ["order_id"],
            "query_params": ["page"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "get order 123") is None


def test_api_first_does_not_bind_id_like_string_from_plain_action_word():
    tool = {
        "name": "api_get_order",
        "description": "Get order by order_id",
        "parameters": {
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
            },
            "required": ["order_id"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/orders/{order_id}",
            "path_params": ["order_id"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "get order details") is None


def test_api_first_binds_string_array_values_from_quoted_goal():
    tool = {
        "name": "api_search_by_tags",
        "description": "Search by tags",
        "parameters": {
            "type": "object",
            "properties": {
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["tags"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/search",
            "query_params": ["tags"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'find docs tagged "hydra" "api-first"',
    ) == {"tags": ["hydra", "api-first"]}


def test_api_first_binds_numeric_array_values_from_goal():
    tool = {
        "name": "api_get_orders",
        "description": "Get orders by ids",
        "parameters": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                },
            },
            "required": ["ids"],
        },
        "meta": {
            "action": "api_call",
            "method": "POST",
            "url": "https://example.com/orders/batch",
            "body_params": ["ids"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(tool, "get ids 101 202 303") == {
        "ids": [101, 202, 303]
    }


def test_api_first_binds_allof_object_body_from_goal():
    tool = {
        "name": "api_create_customer",
        "description": "Create customer",
        "parameters": {
            "type": "object",
            "properties": {
                "customer": {
                    "allOf": [
                        {
                            "type": "object",
                            "properties": {"email": {"type": "string"}},
                            "required": ["email"],
                        },
                        {
                            "type": "object",
                            "properties": {
                                "tier": {
                                    "type": "string",
                                    "enum": ["free", "pro"],
                                },
                            },
                            "required": ["tier"],
                        },
                    ]
                },
            },
            "required": ["customer"],
        },
        "meta": {
            "action": "api_call",
            "method": "POST",
            "url": "https://example.com/customers",
            "body_params": ["customer"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'create customer email "ada@example.com" pro tier',
    ) == {"customer": {"email": "ada@example.com", "tier": "pro"}}


def test_api_first_binds_oneof_object_body_using_bindable_branch():
    tool = {
        "name": "api_lookup_customer",
        "description": "Lookup customer",
        "parameters": {
            "type": "object",
            "properties": {
                "lookup": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"order_id": {"type": "integer"}},
                            "required": ["order_id"],
                        },
                        {
                            "type": "object",
                            "properties": {"email": {"type": "string"}},
                            "required": ["email"],
                        },
                    ]
                },
            },
            "required": ["lookup"],
        },
        "meta": {
            "action": "api_call",
            "method": "POST",
            "url": "https://example.com/customers/lookup",
            "body_params": ["lookup"],
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'lookup customer email "ada@example.com"',
    ) == {"lookup": {"email": "ada@example.com"}}


def test_api_first_binds_root_oneof_body_using_bindable_branch():
    tool = {
        "name": "api_lookup_customer",
        "description": "Lookup customer",
        "parameters": {
            "type": "object",
            "properties": {
                "body": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"order_id": {"type": "integer"}},
                            "required": ["order_id"],
                        },
                        {
                            "type": "object",
                            "properties": {"email": {"type": "string"}},
                            "required": ["email"],
                        },
                    ]
                },
            },
            "required": ["body"],
        },
        "meta": {
            "action": "api_call",
            "method": "POST",
            "url": "https://example.com/customers/lookup",
            "body_params": ["body"],
            "body_root_param": "body",
        },
    }

    assert HydraSDK._bind_api_first_arguments(
        tool,
        'lookup customer email "ada@example.com"',
    ) == {"body": {"email": "ada@example.com"}}


@pytest.mark.asyncio
async def test_execute_passes_credentials_to_api_first_before_browser_launch():
    sdk = HydraSDK()
    private_tool = {
        "name": "api_search_private_docs",
        "description": "Search private docs",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "Authorization": {
                    "type": "string",
                    "x-hydra-sensitive": True,
                    "x-hydra-auth-scheme": "bearer",
                },
            },
            "required": ["query", "Authorization"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/private/docs",
            "query_params": ["query"],
            "header_params": ["Authorization"],
            "sensitive_params": ["Authorization"],
        },
    }
    execute_mock = mock.AsyncMock(return_value={"success": True, "content": "docs"})

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(return_value=({"api_found": True, "fallback_tools": [private_tool]}, None)),
    ), \
         mock.patch.object(sdk.schema_engine, "compile_schema", return_value=[private_tool]), \
         mock.patch.object(sdk.archive.vector_store, "index_tools"), \
         mock.patch.object(sdk.archive, "log_execution"), \
         mock.patch.object(sdk.executor, "execute", execute_mock), \
         mock.patch.object(sdk, "_launch", mock.AsyncMock()) as launch_mock, \
         mock.patch("uuid.uuid4", return_value="api-first-execute-credentials-session"):

        result = await sdk.execute(
            "https://example.com",
            'search private docs query "hydra"',
            credentials={"access_token": "tok-secret"},
        )

    assert result["api_first"] is True
    assert result["browser_launched"] is False
    assert result["trace"][0]["args"]["Authorization"] == "[REDACTED]"
    _assert_registry_executor_call(
        execute_mock,
        private_tool["meta"],
        {"query": "hydra", "Authorization": "Bearer tok-secret"},
        "api-first-execute-credentials-session",
    )
    launch_mock.assert_not_awaited()
    assert "tok-secret" not in json.dumps(result, default=str)


def test_safe_trace_redacts_declared_sensitive_args():
    sdk = HydraSDK()

    trace = sdk._safe_trace([
        {
            "tool": "api_get_current_user",
            "action": "api_call",
            "args": {
                "session": "secret-cookie-value",
                "tenant": "acme",
            },
            "sensitive_args": ["session"],
            "result": {"success": True},
            "status": "success",
        }
    ])

    assert trace[0]["args"] == {
        "session": "[REDACTED]",
        "tenant": "acme",
    }
    assert "sensitive_args" not in trace[0]


@pytest.mark.asyncio
async def test_compile_cache_hit_returns_terminal_context_without_browser():
    sdk = HydraSDK()
    cached_tools = [{"name": "cached_extract", "description": "cached", "meta": {"action": "extract"}}]

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(return_value=({"api_found": False}, {"jit_tools": cached_tools, "fingerprint_hash": "fp"})),
    ), \
         mock.patch.object(sdk.archive, "check_drift", return_value=False), \
         mock.patch.object(sdk, "_launch", mock.AsyncMock()) as launch_mock, \
         mock.patch("uuid.uuid4", return_value="cache-context-session"):

        result = await sdk.compile("https://example.com", "extract cached page")

    assert result["status"] == "compiled"
    assert result["execution_context"]["route_selected"] == "cache_hit"
    assert result["execution_context"]["fallback_reason"] == "cached profile reused without live drift check"
    assert result["execution_context"]["browser_launched"] is False
    assert result["execution_context"]["terminal"] is True
    assert result["execution_context"]["kernel_state"] == "teardown"
    assert result["execution_context"]["session_open"] is False
    assert result["execution_context"]["head_checkpoints"]["H8"] == {
        "status": "cache_hit",
        "detail": "drift_unchecked",
    }
    launch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_export_dynamic_tools_cache_hit_returns_execution_context_without_browser():
    sdk = HydraSDK()
    cached_tools = [{"name": "cached_tool", "description": "cached", "meta": {"action": "extract"}}]

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(return_value=({"api_found": False}, {"jit_tools": cached_tools, "fingerprint_hash": "fp"})),
    ), \
         mock.patch.object(sdk.archive, "check_drift", return_value=False), \
         mock.patch("uuid.uuid4", return_value="dynamic-cache-session"):

        result = await sdk.export_dynamic_tools("https://example.com", goal="explore cached")

    assert result["session_id"] == "dynamic-cache-session"
    assert result["execution_context"]["route_selected"] == "cache_hit"
    assert result["execution_context"]["fallback_reason"] == "cached profile reused without live drift check"
    assert result["execution_context"]["browser_launched"] is False
    assert result["execution_context"]["head_checkpoints"]["H8"] == {
        "status": "cache_hit",
        "detail": "drift_unchecked",
    }


@pytest.mark.asyncio
async def test_export_dynamic_tools_and_navigate_share_execution_context():
    sdk = HydraSDK()
    page = mock.AsyncMock()
    page.url = "https://example.com"
    session_mock = {
        "session_id": "dynamic-browser-session",
        "target": "https://example.com",
        "goal": "explore",
        "mode": "stealth",
        "state": SessionState.INIT,
        "history": [],
        "enclave": mock.AsyncMock(),
    }
    session_mock["enclave"].page = page
    session_mock["enclave"].start.return_value = page

    async def compile_tools(session_id, domain, api_results):
        sdk.kernel.sessions[session_id]["jit_tools"] = [
            {"name": f"tool_for_{domain}", "description": "tool", "meta": {"action": "extract"}}
        ]

    async def mock_governed_navigation(page, session_id, full_url, load_state="networkidle"):
        context = sdk.kernel.sessions[session_id]["execution_context"]
        context.mark_head("H5", "enforced", detail="navigate")
        return {"success": True, "url": full_url}

    with mock.patch.object(sdk.kernel, "create_session", mock.AsyncMock(return_value=session_mock)), \
         mock.patch.object(sdk, "_scout", mock.AsyncMock(return_value=({"api_found": False, "fallback_tools": []}, None))), \
         mock.patch.object(sdk, "_compile", mock.AsyncMock(side_effect=compile_tools)), \
         mock.patch.object(sdk.scout, "scout", mock.AsyncMock(return_value={"api_found": False, "fallback_tools": []})), \
         mock.patch.object(sdk, "_execute_browser_navigation", mock.AsyncMock(side_effect=mock_governed_navigation)) as navigation_mock, \
         mock.patch("uuid.uuid4", return_value="dynamic-browser-session"):

        sdk.kernel.sessions["dynamic-browser-session"] = session_mock
        export_result = await sdk.export_dynamic_tools("https://example.com", goal="explore")
        navigate_result = await sdk.navigate("dynamic-browser-session", "example.org")

    assert export_result["execution_context"]["route_selected"] == "browser_control"
    assert export_result["execution_context"]["browser_launched"] is True
    assert export_result["execution_context"]["head_checkpoints"]["H5"] == {
        "status": "enforced",
        "detail": "navigate",
    }
    assert session_mock["execution_context"].session_id == "dynamic-browser-session"
    assert navigate_result["execution_context"]["route_selected"] == "browser_control"
    assert navigate_result["execution_context"]["state"] == "ready"
    assert navigate_result["execution_context"]["route_history"][-1]["reason"] == "navigate"
    assert navigation_mock.await_count == 2
    assert [call.args[1:] for call in navigation_mock.await_args_list] == [
        ("dynamic-browser-session", "https://example.com"),
        ("dynamic-browser-session", "https://example.org"),
    ]


@pytest.mark.asyncio
async def test_close_session_marks_exported_context_terminal_before_delete():
    sdk = HydraSDK()
    session_id = "dynamic-browser-session"
    context = HydraExecutionContext(
        session_id=session_id,
        target="https://example.com",
        goal="explore",
    )
    context.select_route("browser_control", reason="dynamic tools export")
    context.mark_browser_launched(True)
    context.transition("executing")
    session = {
        "session_id": session_id,
        "target": "https://example.com",
        "goal": "explore",
        "mode": "stealth",
        "state": SessionState.EXECUTING,
        "history": [],
        "enclave": mock.AsyncMock(),
        "execution_context": context,
        "jit_tools": [],
    }
    transfer = mock.Mock()
    transfer.aclose = mock.AsyncMock()
    transfer.artifacts = mock.Mock(
        return_value={"browser_downloads": [{"path": "download.pdf"}]}
    )
    session["file_transfer"] = transfer
    sdk.kernel.sessions[session_id] = session

    result = await sdk.close_session(session_id)

    assert result["session_id"] == session_id
    assert result["status"] == "closed"
    assert result["execution_context"]["terminal"] is True
    assert result["execution_context"]["kernel_state"] == "teardown"
    assert result["execution_context"]["state"] == "teardown"
    assert result["execution_context"]["session_open"] is False
    assert result["artifacts"] == {
        "browser_downloads": [{"path": "download.pdf"}]
    }
    assert session_id not in sdk.kernel.sessions
    transfer.aclose.assert_awaited_once()
    session["enclave"].close.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_session_missing_returns_not_found_without_terminal_metadata():
    sdk = HydraSDK()

    result = await sdk.close_session("missing-session")

    assert result == {
        "session_id": "missing-session",
        "status": "not_found",
        "execution_context": None,
    }


@pytest.mark.asyncio
async def test_navigate_dispatches_browser_navigation_through_action_executor():
    sdk = HydraSDK()
    page = mock.AsyncMock()
    page.url = "https://example.com"
    session_id = "governed-navigate-session"
    context = HydraExecutionContext(
        session_id=session_id,
        target="https://example.com",
        goal="explore",
    )
    session = {
        "session_id": session_id,
        "target": "https://example.com",
        "goal": "explore",
        "mode": "stealth",
        "state": SessionState.EXECUTING,
        "history": [],
        "enclave": mock.AsyncMock(),
        "execution_context": context,
        "camouflage": mock.MagicMock(),
        "_registry_seed_tools": [],
    }
    session["enclave"].page = page
    sdk.kernel.sessions[session_id] = session

    async def compile_tools(compiled_session_id, domain, api_results):
        sdk.kernel.sessions[compiled_session_id]["_registry_seed_tools"] = [
            {
                "name": f"tool_for_{domain}",
                "description": "tool",
                "meta": {"action": "extract_content"},
            }
        ]

    with mock.patch.object(
        sdk.executor,
        "execute",
        mock.AsyncMock(return_value={"success": True, "url": "https://example.org"}),
    ) as execute_mock, \
         mock.patch.object(sdk.scout, "scout", mock.AsyncMock(return_value={"api_found": False, "fallback_tools": []})), \
         mock.patch.object(sdk, "_compile", mock.AsyncMock(side_effect=compile_tools)):
        result = await sdk.navigate(session_id, "example.org")

    execute_mock.assert_awaited_once_with(
        page,
        {"action": "navigate", "_preserve_context_route": True},
        {"url": "https://example.org", "load_state": "networkidle"},
        session_id,
    )
    page.goto.assert_not_called()
    page.wait_for_load_state.assert_not_called()
    assert result["status"] == "navigated"
    assert result["tools_generated"] == 1
    assert result["execution_context"]["route_selected"] == "browser_control"
    assert result["execution_context"]["route_history"][-1]["reason"] == "navigate"


@pytest.mark.asyncio
async def test_export_to_langchain():
    sdk = HydraSDK()
    
    # Mock langchain_core.documents.Document
    class MockDocument:
        def __init__(self, page_content, metadata):
            self.page_content = page_content
            self.metadata = metadata
            
    # Mock sys.modules to inject our MockDocument
    import sys
    from types import ModuleType
    
    mock_langchain_core = ModuleType("langchain_core")
    mock_langchain_core_documents = ModuleType("langchain_core.documents")
    mock_langchain_core_documents.Document = MockDocument
    sys.modules["langchain_core"] = mock_langchain_core
    sys.modules["langchain_core.documents"] = mock_langchain_core_documents

    with mock.patch("playwright.async_api.async_playwright"):
        mock_page = mock.AsyncMock()
        mock_page.url = "https://example.com"
        mock_page.evaluate.return_value = "Cleaned page content"
        mock_page.title.return_value = "Example Title"
        
        session_mock = {
            "session_id": "mock-export-session",
            "enclave": mock.AsyncMock()
        }
        session_mock["enclave"].start.return_value = mock_page
        
        with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
             mock.patch.object(
                 sdk,
                 "_execute_browser_navigation",
                 mock.AsyncMock(return_value={"success": True, "url": "https://example.com"}),
             ) as navigation_mock:
            with mock.patch("uuid.uuid4", return_value="mock-export-session"):
                doc = await sdk.export_to_langchain("https://example.com")
                
                assert doc.page_content == "Cleaned page content"
                assert doc.metadata["title"] == "Example Title"
                assert doc.metadata["source"] == "https://example.com"
                assert doc.metadata["hydra_session"] == "mock-export-session"

                navigation_mock.assert_awaited_once()
                assert navigation_mock.await_args.args[1:] == (
                    "mock-export-session",
                    "https://example.com",
                )
                
    # Clean up mock modules
    del sys.modules["langchain_core"]
    del sys.modules["langchain_core.documents"]

@pytest.mark.asyncio
async def test_export_to_pydantic():
    sdk = HydraSDK()
    
    # Mock pydantic.BaseModel
    class MockBaseModel:
        model_fields = {"product_name": None, "price": None}
        
        def __init__(self, **kwargs):
            self.product_name = kwargs.get("product_name")
            self.price = kwargs.get("price")
            
    import sys
    from types import ModuleType
    
    mock_pydantic = ModuleType("pydantic")
    mock_pydantic.BaseModel = MockBaseModel
    sys.modules["pydantic"] = mock_pydantic

    with mock.patch("playwright.async_api.async_playwright"):
        mock_page = mock.AsyncMock()
        mock_page.url = "https://example.com"
        # The shape `ActionExecutor.page_text` reads. This test used to mock the
        # old matcher's dict and assert it passed straight through into the model
        # -- i.e. it pinned "whatever the extractor picked IS the field", the
        # contract the item-53 council ruled against. Fields are now resolved
        # from the page's own text by `_fields_from_text`, the same owner the
        # document rung uses, so the page must actually STATE them.
        mock_page.evaluate.return_value = {
            "text": "Product detail\nProduct name: Widget\nPrice: $10\n",
            "truncations": [],
        }
        
        session_mock = {
            "session_id": "mock-pydantic-session",
            "enclave": mock.AsyncMock()
        }
        session_mock["enclave"].start.return_value = mock_page
        
        with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
             mock.patch.object(
                 sdk,
                 "_execute_browser_navigation",
                 mock.AsyncMock(return_value={"success": True, "url": "https://example.com"}),
             ) as navigation_mock:
            with mock.patch("uuid.uuid4", return_value="mock-pydantic-session"):
                class Product(MockBaseModel):
                    pass
                    
                obj = await sdk.export_to_pydantic("https://example.com", Product)
                
                assert obj.product_name == "Widget"
                assert obj.price == "$10"
                # Verbatim from the page, never assembled.
                assert obj.product_name in mock_page.evaluate.return_value["text"]
                assert obj.price in mock_page.evaluate.return_value["text"]
                navigation_mock.assert_awaited_once()
                assert navigation_mock.await_args.args[1:] == (
                    "mock-pydantic-session",
                    "https://example.com",
                )
                
    # Clean up mock modules
    del sys.modules["pydantic"]


@pytest.mark.asyncio
async def test_execute_attaches_trace_verification_verdict():
    sdk = HydraSDK()
    
    # Mocking external calls
    with mock.patch.object(sdk.scout, "scout", return_value={"api_found": False}), \
         mock.patch("playwright.async_api.async_playwright"):
        
        mock_page = mock.AsyncMock()
        mock_page.url = "https://example.com"
        mock_page.content.return_value = "<html><body><button>Click me</button></body></html>"
        mock_page.accessibility.snapshot.return_value = {
            "role": "RootWebArea",
            "name": "Example Page",
            "children": [{"role": "button", "name": "Click me"}]
        }
        
        session_mock = {
            "session_id": "mock-verify-session",
            "enclave": mock.AsyncMock(),
            "_registry_seed_tools": [
                {
                    "name": "extract_page_content",
                    "description": "Extract page content",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                    "meta": {"action": "extract_content"},
                }
            ],
            "axtree": {},
            "fingerprint_hash": "mock_hash"
        }
        session_mock["enclave"].start.return_value = mock_page
        
        with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
             mock.patch.object(sdk.kernel, "transition_state"), \
             mock.patch.object(sdk.archive, "get_profile", return_value=None), \
             mock.patch.object(sdk.archive, "search_tools", return_value=[{"name": "click_click_me", "meta": {"action": "click", "target_name": "Click me"}}]), \
             mock.patch.object(sdk.archive, "save_profile"), \
             mock.patch.object(sdk.archive, "log_execution"), \
             mock.patch.object(
                 sdk,
                 "_execute_browser_navigation",
                 mock.AsyncMock(return_value={"success": True, "url": "https://example.com"}),
             ) as navigation_mock, \
             mock.patch.object(
                 sdk.executor,
                 "execute",
                 mock.AsyncMock(
                     return_value={
                         "success": True,
                         "content": "Hydra can read this page.",
                     }
                 ),
             ):
            
            sdk.kernel.sessions["mock-verify-session"] = session_mock
            
            async def mock_refresh(session_id, api_results=None):
                sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
                    {
                        "name": "extract_page_content",
                        "description": "Extract page content",
                        "parameters": {"type": "object", "properties": {}, "required": []},
                        "meta": {"action": "extract_content"},
                    }
                ]
            sdk.refresh_schemas = mock_refresh

            with mock.patch("uuid.uuid4", return_value="mock-verify-session"):
                res = await sdk.execute(
                    target="example.com",
                    goal="extract page content",
                )
            
            assert "verification" in res
            assert res["verification"]["status"] == "passed"
            assert res["verification"]["passed"] is True
            assert res["verification"]["evidence"] == ["extract_content.content"]
            navigation_mock.assert_awaited_once()
            assert navigation_mock.await_args.args[1:] == (
                "mock-verify-session",
                "https://example.com",
            )


@pytest.mark.asyncio
async def test_execute_logs_verification_failure_as_event():
    sdk = HydraSDK()
    
    # Mocking external calls
    with mock.patch.object(sdk.scout, "scout", return_value={"api_found": False}), \
         mock.patch("playwright.async_api.async_playwright"):
        
        mock_page = mock.AsyncMock()
        mock_page.url = "https://example.com"
        mock_page.content.return_value = "<html><body><button>Click me</button></body></html>"
        mock_page.accessibility.snapshot.return_value = {
            "role": "RootWebArea",
            "name": "Example Page",
            "children": [{"role": "button", "name": "Click me"}]
        }
        
        session_mock = {
            "session_id": "mock-verify-failed-session",
            "enclave": mock.AsyncMock(),
            "_registry_seed_tools": [{"name": "click_click_me", "meta": {"action": "click", "target_name": "Click me"}}],
            "axtree": {},
            "fingerprint_hash": "mock_hash",
            "events": []
        }
        session_mock["enclave"].start.return_value = mock_page
        
        with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
             mock.patch.object(sdk.kernel, "transition_state"), \
             mock.patch.object(sdk.archive, "get_profile", return_value=None), \
             mock.patch.object(sdk.archive, "search_tools", return_value=[{"name": "click_click_me", "meta": {"action": "click", "target_name": "Click me"}}]), \
             mock.patch.object(sdk.archive, "save_profile"), \
             mock.patch.object(sdk.archive, "log_execution"), \
             mock.patch.object(
                 sdk,
                 "_execute_browser_navigation",
                 mock.AsyncMock(return_value={"success": True, "url": "https://example.com"}),
             ) as navigation_mock, \
             mock.patch.object(
                 sdk.executor,
                 "execute",
                 mock.AsyncMock(
                     return_value={
                         "success": False,
                         "status": "failed",
                         "error": "click target not found",
                     }
                 ),
             ):

            sdk.kernel.sessions["mock-verify-failed-session"] = session_mock
            
            async def mock_refresh(session_id, api_results=None):
                sdk.kernel.sessions[session_id]["_registry_seed_tools"] = [
                    {"name": "click_click_me", "description": "Clicks click me button", "meta": {"action": "click", "target_name": "Click me"}}
                ]
            sdk.refresh_schemas = mock_refresh

            with mock.patch("uuid.uuid4", return_value="mock-verify-failed-session"):
                res = await sdk.execute(
                    target="example.com",
                    goal="click button labeled 'Click me'"
                )
            
            assert "verification" in res
            assert res["verification"]["status"] == "failed"
            assert res["verification"]["passed"] is False
            
            # Verify event was logged
            events = session_mock.get("events", [])
            assert any(
                e.get("source") == "verifier" and e.get("event") == "verification_failed"
                for e in events
            )
            navigation_mock.assert_awaited_once()
            assert navigation_mock.await_args.args[1:] == (
                "mock-verify-failed-session",
                "https://example.com",
            )
