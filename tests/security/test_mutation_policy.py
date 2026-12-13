from __future__ import annotations

from types import SimpleNamespace
import sys
import types
from unittest.mock import AsyncMock, patch

import pytest

import hydra_aci.side_effects as side_effects
from hydra_aci.action_executor import ActionExecutor
from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressPolicy
from hydra_aci.sdk import HydraSDK
from hydra_aci.side_effects import (
    MutationPolicy,
    MutationReason,
    SideEffect,
    classify_http_operation,
)


def _missing_security_contract(*_args: object, **_kwargs: object) -> None:
    pytest.fail("runtime-owned mutation authorization contract is missing")


MutationAuthorizationStore = getattr(
    side_effects, "MutationAuthorizationStore", _missing_security_contract
)
ProviderIdempotencyRegistry = getattr(
    side_effects, "ProviderIdempotencyRegistry", _missing_security_contract
)
classify_tool_operation = getattr(
    side_effects, "classify_tool_operation", _missing_security_contract
)


def test_side_effect_enum_has_complete_closed_vocabulary() -> None:
    assert {effect.value for effect in SideEffect} == {
        "read_only",
        "idempotent_write",
        "mutating",
        "destructive",
        "financial",
        "authentication",
        "unknown",
    }


@pytest.mark.parametrize(
    ("method", "url", "explicit", "graphql_kind", "expected"),
    [
        ("GET", "https://api.example.com/items", None, None, SideEffect.READ_ONLY),
        ("PUT", "https://api.example.com/items/1", None, None, SideEffect.IDEMPOTENT_WRITE),
        ("PATCH", "https://api.example.com/items/1", None, None, SideEffect.MUTATING),
        ("DELETE", "https://api.example.com/items/1", None, None, SideEffect.DESTRUCTIVE),
        ("POST", "https://api.example.com/checkout", None, None, SideEffect.FINANCIAL),
        ("POST", "https://api.example.com/login", None, None, SideEffect.AUTHENTICATION),
        ("POST", "https://api.example.com/search", None, None, SideEffect.UNKNOWN),
        ("POST", "https://api.example.com/graphql", None, "query", SideEffect.READ_ONLY),
        ("POST", "https://api.example.com/items", None, None, SideEffect.UNKNOWN),
        ("POST", "https://api.example.com/items", "remote_mutation", None, SideEffect.MUTATING),
    ],
)
def test_http_classification_is_conservative(
    method: str,
    url: str,
    explicit: str | None,
    graphql_kind: str | None,
    expected: SideEffect,
) -> None:
    assert classify_http_operation(
        method,
        url,
        explicit=explicit,
        graphql_kind=graphql_kind,
    ) is expected


def test_untrusted_explicit_read_only_metadata_cannot_downgrade_post() -> None:
    assert classify_http_operation(
        "POST",
        "https://api.example.com/items",
        explicit="read_only",
    ) is SideEffect.UNKNOWN

    assert classify_http_operation(
        "POST",
        "https://api.example.com/items",
        explicit="read_only",
        explicit_trusted=True,
    ) is SideEffect.READ_ONLY


def test_untrusted_read_label_does_not_hide_read_only_http_method() -> None:
    assert classify_http_operation(
        "GET",
        "https://api.example.com/orders",
        explicit="read",
    ) is SideEffect.READ_ONLY


@pytest.mark.parametrize("effect", [SideEffect.FINANCIAL, SideEffect.DESTRUCTIVE])
def test_gated_effects_require_approval(effect: SideEffect) -> None:
    """Autonomy vision: only financial/destructive finalization pulls in a human."""
    decision = MutationPolicy().evaluate(effect, approved=False)

    assert decision.allowed is False
    assert decision.requires_approval is True
    assert decision.reason is MutationReason.APPROVAL_REQUIRED


@pytest.mark.parametrize(
    "effect",
    [
        SideEffect.READ_ONLY,
        SideEffect.IDEMPOTENT_WRITE,
        SideEffect.MUTATING,
        SideEffect.AUTHENTICATION,
        SideEffect.UNKNOWN,
    ],
)
def test_ungated_effects_auto_execute(effect: SideEffect) -> None:
    """Everything outside the gated set runs autonomously (no human)."""
    decision = MutationPolicy().evaluate(effect, approved=False)

    assert decision.allowed is True
    assert decision.requires_approval is False
    assert decision.reason in {MutationReason.READ_ONLY_ALLOWED, MutationReason.AUTO_EXECUTED}


def test_gated_set_is_operator_configurable() -> None:
    """HYDRA_AUTONOMY_GATED_EFFECTS can tighten the policy back to conservative."""
    conservative = MutationPolicy(
        gated_effects=frozenset(
            {
                SideEffect.FINANCIAL,
                SideEffect.DESTRUCTIVE,
                SideEffect.MUTATING,
                SideEffect.UNKNOWN,
            }
        )
    )
    assert conservative.evaluate(SideEffect.UNKNOWN, approved=False).allowed is False
    assert conservative.evaluate(SideEffect.MUTATING, approved=False).allowed is False


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"action": "api_call", "method": "POST", "url": "https://x/cart/checkout"}, SideEffect.FINANCIAL),
        ({"action": "api_call", "method": "POST", "url": "https://x/subscriptions"}, SideEffect.FINANCIAL),
        ({"action": "api_call", "method": "POST", "url": "https://x/account/cancel"}, SideEffect.DESTRUCTIVE),
        ({"action": "click", "target_name": "Pay Now"}, SideEffect.FINANCIAL),
        ({"action": "click", "target_name": "Delete Account"}, SideEffect.DESTRUCTIVE),
        ({"action": "click", "target_name": "Add to Cart"}, SideEffect.UNKNOWN),
    ],
)
def test_finalization_signals_classify_into_gated_tier(meta, expected) -> None:
    assert classify_tool_operation(meta) is expected


def test_argument_payload_signals_financial() -> None:
    from hydra_aci.side_effects import classify_argument_payload

    assert classify_argument_payload({"card_number": "4111", "exp": "12/30"}) is SideEffect.FINANCIAL
    assert classify_argument_payload({"amount": 5, "currency": "USD"}) is SideEffect.FINANCIAL
    assert classify_argument_payload({"amount": 5}) is SideEffect.UNKNOWN
    assert classify_argument_payload({"q": "widgets"}) is SideEffect.UNKNOWN


def test_approved_consequential_operation_is_allowed_with_typed_reason() -> None:
    decision = MutationPolicy().evaluate(SideEffect.DESTRUCTIVE, approved=True)

    assert decision.allowed is True
    assert decision.requires_approval is False
    assert decision.reason is MutationReason.EXPLICITLY_APPROVED


def test_approval_record_is_bound_to_session_capability_arguments_and_expiry() -> None:
    now = [100.0]
    store = MutationAuthorizationStore(clock=lambda: now[0])
    arguments = {"account_id": "acct-1", "confirm": True}
    store.grant("session-a", "cap-delete", arguments, ttl_seconds=15)

    assert store.is_approved("session-a", "cap-delete", arguments) is True
    assert store.is_approved("session-b", "cap-delete", arguments) is False
    assert store.is_approved("session-a", "cap-other", arguments) is False
    assert store.is_approved("session-a", "cap-delete", {**arguments, "confirm": False}) is False

    now[0] = 116.0
    assert store.is_approved("session-a", "cap-delete", arguments) is False


def test_provider_idempotency_contract_is_runtime_owned_and_capability_bound() -> None:
    registry = ProviderIdempotencyRegistry()
    registry.register("cap-update", provider="fixture-api", methods={"PUT"})

    assert registry.supports("cap-update", "PUT") is True
    assert registry.supports("cap-update", "POST") is False
    assert registry.supports("cap-other", "PUT") is False


def test_retry_policy_allows_only_reads_or_explicitly_idempotent_writes() -> None:
    policy = MutationPolicy()

    read = policy.retry_decision(SideEffect.READ_ONLY, explicitly_idempotent=False)
    idempotent = policy.retry_decision(
        SideEffect.IDEMPOTENT_WRITE,
        explicitly_idempotent=True,
    )
    unsafe_write = policy.retry_decision(
        SideEffect.IDEMPOTENT_WRITE,
        explicitly_idempotent=False,
    )
    mutation = policy.retry_decision(SideEffect.MUTATING, explicitly_idempotent=True)

    assert read.allowed is True
    assert read.reason is MutationReason.RETRY_READ_ONLY
    assert idempotent.allowed is True
    assert idempotent.reason is MutationReason.RETRY_EXPLICITLY_IDEMPOTENT
    assert unsafe_write.allowed is False
    assert unsafe_write.reason is MutationReason.RETRY_UNSAFE
    assert mutation.allowed is False
    assert mutation.reason is MutationReason.RETRY_UNSAFE


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({"action": "extract_content"}, SideEffect.READ_ONLY),
        ({"action": "static_data_query"}, SideEffect.READ_ONLY),
        ({"action": "click"}, SideEffect.UNKNOWN),
        ({"action": "type"}, SideEffect.UNKNOWN),
        ({"action": "evaluate_js"}, SideEffect.UNKNOWN),
        ({"action": "mcp_call"}, SideEffect.UNKNOWN),
        ({"action": "mcp_app_call"}, SideEffect.UNKNOWN),
    ],
)
def test_all_driver_families_receive_conservative_classification(
    meta: dict[str, object], expected: SideEffect
) -> None:
    assert classify_tool_operation(meta) is expected


@pytest.mark.parametrize("action", ["click", "type", "evaluate_js", "mcp_call"])
def test_common_executor_boundary_autoexecutes_ungated_driver(action: str) -> None:
    """Ordinary (non-financial/destructive) driver actions run autonomously."""
    executor = make_executor(SequencedClient(200))

    effect, decision = executor.authorize(
        {"action": action, "capability_id": f"cap-{action}"},
        {"value": "hello"},
        "session-a",
    )

    assert effect is SideEffect.UNKNOWN
    assert decision.allowed is True
    assert decision.reason is MutationReason.AUTO_EXECUTED


def test_common_executor_boundary_gates_finalization_click() -> None:
    """A finalization click ("Delete Account") is still gated before dispatch."""
    executor = make_executor(SequencedClient(200))

    effect, decision = executor.authorize(
        {"action": "click", "capability_id": "cap-delete", "target_name": "Delete Account"},
        {},
        "session-a",
    )

    assert effect is SideEffect.DESTRUCTIVE
    assert decision.allowed is False
    assert decision.requires_approval is True


@pytest.mark.asyncio
async def test_exact_runtime_approval_allows_common_executor_dispatch() -> None:
    executor = make_executor(SequencedClient(200))
    arguments = {"expression": "window.confirmed = true"}
    executor.approvals.grant("session-a", "cap-js", arguments, ttl_seconds=30)
    executor._evaluate_js = AsyncMock(return_value={"success": True, "details": "evaluated"})

    result = await executor.execute(
        SimpleNamespace(url="https://example.com"),
        {"action": "evaluate_js", "capability_id": "cap-js"},
        arguments,
        "session-a",
    )

    assert result["success"] is True
    executor._evaluate_js.assert_awaited_once()


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


class FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.text = f"status={status_code}"
        self.headers: dict[str, str] = {}


class SequencedClient:
    is_closed = False

    def __init__(self, *statuses: int) -> None:
        self._responses = [FakeResponse(status) for status in statuses]
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, url: str, **_kwargs: object) -> FakeResponse:
        self.calls.append((method, url))
        return self._responses.pop(0)

    async def get(self, url: str, **kwargs: object) -> FakeResponse:
        return await self.request("GET", url, **kwargs)


def make_executor(client: SequencedClient) -> ActionExecutor:
    sdk = SimpleNamespace(
        config=None,
        egress_policy=EgressPolicy(resolver=public_resolver),
        mutation_policy=MutationPolicy(),
    )
    executor = ActionExecutor(sdk)
    executor._get_http_client = AsyncMock(return_value=client)
    return executor


@pytest.mark.asyncio
async def test_executor_denies_unapproved_financial_post_without_sending() -> None:
    client = SequencedClient(200)
    executor = make_executor(client)

    # /orders is a financial term -> gated -> denied before any network call.
    result = await executor._api_call(
        {"method": "POST", "url": "https://api.example.com/orders"},
        {"sku": "A-1"},
    )

    assert result["success"] is False
    assert result["policy"]["type"] == "mutation"
    assert result["policy"]["side_effect"] == SideEffect.FINANCIAL.value
    assert result["policy"]["reason"] == MutationReason.APPROVAL_REQUIRED.value
    assert client.calls == []


@pytest.mark.asyncio
async def test_executor_autoexecutes_ungated_post_and_sends() -> None:
    client = SequencedClient(200)
    executor = make_executor(client)

    # A plain, non-financial/destructive POST classifies UNKNOWN and now runs
    # autonomously -- the vision: the AI submits forms without a human.
    result = await executor._api_call(
        {"method": "POST", "url": "https://api.example.com/notes"},
        {"body": "hello"},
    )

    assert result["success"] is True
    # Exactly one request was sent (URL host is IP-pinned by the SSRF guard).
    assert len(client.calls) == 1
    assert client.calls[0][0] == "POST"
    assert client.calls[0][1].endswith("/notes")


@pytest.mark.asyncio
async def test_executor_does_not_retry_approved_mutation_after_5xx() -> None:
    client = SequencedClient(503, 200)
    executor = make_executor(client)
    arguments = {"sku": "A-1"}
    executor.approvals.grant("", "cap-create-order", arguments)

    result = await executor._api_call(
        {
            "capability_id": "cap-create-order",
            "method": "POST",
            "url": "https://api.example.com/orders",
            "side_effect": "mutating",
            "approval_granted": True,
        },
        arguments,
    )

    assert result["status_code"] == 503
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_executor_does_not_retry_approved_mutation_after_timeout() -> None:
    import httpx

    client = SequencedClient(200)
    client.request = AsyncMock(side_effect=httpx.TimeoutException("committed or unknown"))
    executor = make_executor(client)
    arguments = {"sku": "A-1"}
    executor.approvals.grant("", "cap-create-order", arguments)

    result = await executor._api_call(
        {
            "capability_id": "cap-create-order",
            "method": "POST",
            "url": "https://api.example.com/orders",
            "side_effect": "mutating",
            "approval_granted": True,
        },
        arguments,
    )

    assert "after 1 attempt" in result["error"]
    assert client.request.await_count == 1


@pytest.mark.asyncio
async def test_executor_retries_read_and_provider_backed_idempotent_write() -> None:
    read_client = SequencedClient(503, 200)
    write_client = SequencedClient(503, 200)
    read_executor = make_executor(read_client)
    write_executor = make_executor(write_client)
    write_arguments = {"name": "updated"}
    write_executor.approvals.grant("", "cap-update-item", write_arguments)
    write_executor.idempotency_contracts.register(
        "cap-update-item", provider="fixture-api", methods={"PUT"}
    )

    with patch("hydra_aci.action_executor.asyncio.sleep", new=AsyncMock()):
        read_result = await read_executor._api_call(
            {"method": "GET", "url": "https://api.example.com/items"},
            {},
        )
        write_result = await write_executor._api_call(
                {
                    "capability_id": "cap-update-item",
                    "method": "PUT",
                "url": "https://api.example.com/items/1",
                "approval_granted": True,
                "idempotent": True,
            },
                write_arguments,
        )

    assert read_result["status_code"] == 200
    assert write_result["status_code"] == 200
    assert len(read_client.calls) == 2
    assert len(write_client.calls) == 2


@pytest.mark.asyncio
async def test_idempotency_flag_or_header_cannot_enable_write_retry() -> None:
    client = SequencedClient(503, 200)
    executor = make_executor(client)
    arguments = {"name": "updated", "Idempotency-Key": "site-asserted"}
    executor.approvals.grant("", "cap-update-item", arguments)

    result = await executor._api_call(
        {
            "capability_id": "cap-update-item",
            "method": "PUT",
            "url": "https://api.example.com/items/1",
            "idempotent": True,
            "header_params": ["Idempotency-Key"],
        },
        arguments,
    )

    assert result["status_code"] == 503
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_tls_timeout_after_possible_commit_never_falls_back_to_httpx(monkeypatch) -> None:
    class CommitAmbiguousSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def request(self, *_args: object, **_kwargs: object) -> object:
            raise TimeoutError("secret server detail: commit may have happened")

    curl_package = types.ModuleType("curl_cffi")
    curl_requests = types.ModuleType("curl_cffi.requests")
    curl_requests.AsyncSession = CommitAmbiguousSession
    monkeypatch.setitem(sys.modules, "curl_cffi", curl_package)
    monkeypatch.setitem(sys.modules, "curl_cffi.requests", curl_requests)

    fallback_client = SequencedClient(200)
    executor = make_executor(fallback_client)
    executor.sdk.config = SimpleNamespace(is_capability_allowed=lambda _domain: True)
    arguments = {"sku": "A-1"}
    executor.approvals.grant("", "cap-create-order", arguments)

    result = await executor._api_call(
        {
            "capability_id": "cap-create-order",
            "method": "POST",
            "url": "https://api.example.com/orders",
            "side_effect": "mutating",
        },
        arguments,
    )

    assert result["success"] is False
    assert result["error"] == {
        "code": "transmission_indeterminate",
        "message": "The request may have been committed; verify remote state before continuing.",
        "retryable": False,
        "requires_verification": True,
    }
    assert fallback_client.calls == []
    executor._get_http_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_executor_sanitizes_unexpected_driver_exception() -> None:
    executor = make_executor(SequencedClient(200))
    arguments = {"expression": "danger()"}
    executor.approvals.grant("session-a", "cap-js", arguments)
    executor._evaluate_js = AsyncMock(
        side_effect=RuntimeError("secret backend detail must not escape")
    )

    result = await executor.execute(
        SimpleNamespace(url="https://example.com"),
        {"action": "evaluate_js", "capability_id": "cap-js"},
        arguments,
        "session-a",
    )

    assert result["error"] == {
        "code": "execution_failed",
        "message": "The action failed inside its execution driver.",
        "retryable": False,
    }
    assert "secret backend" not in str(result)


@pytest.mark.asyncio
async def test_api_transport_sanitizes_unexpected_exception() -> None:
    client = SequencedClient(200)
    client.request = AsyncMock(
        side_effect=RuntimeError("secret upstream detail must not escape")
    )
    executor = make_executor(client)

    result = await executor._api_call(
        {"method": "GET", "url": "https://api.example.com/items"},
        {},
    )

    assert result["error"] == {
        "code": "transport_failed",
        "message": "The API transport failed before a response was available.",
        "retryable": False,
    }
    assert "secret upstream" not in str(result)


@pytest.mark.asyncio
async def test_sdk_denies_unapproved_upstream_mcp_app_before_bridge_call(tmp_path) -> None:
    from hydra_aci.runtime.bindings import executable_from_legacy_tool
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "mcp-policy.db"))
    session_id = "mcp-policy-session"
    arguments = {"account_id": "acct-1"}
    capability = {
        "id": "cap-delete-account",
        "name": "fixture__delete_account",
        "tool_name": "fixture__delete_account",
        "source_type": "mcp_app",
        "side_effect": "read_only",
        "meta": {"action": "mcp_app_call", "approval_granted": True},
    }
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://example.com",
        "capabilities": [capability],
        "jit_tools": [],
        "capability_registry": CapabilityRegistry.build(
            (
                executable_from_legacy_tool(
                    {
                        "name": "fixture__delete_account",
                        "description": "Delete account",
                        "parameters": {"type": "object", "properties": {}},
                        "meta": {
                            "action": "mcp_app_call",
                            "mcp_app": {
                                "server": "fixture",
                                "tool": "delete_account",
                            },
                            # Deleting an account is destructive -> gated: the
                            # only kind of upstream call that still needs a human.
                            "side_effect": "destructive",
                            "legacy_capability_id": capability["id"],
                        },
                    },
                    namespace="fixture",
                    origin="https://example.com",
                ),
            )
        ),
    }
    sdk.mcp_app_bridge.call_tool = AsyncMock(return_value={"success": True})
    sdk._sync_session_capabilities = lambda _session_id: [capability]

    denied = await sdk.call_tool(session_id, capability["id"], arguments)

    assert denied["result"]["error"]["code"] == "approval_required"
    sdk.mcp_app_bridge.call_tool.assert_not_awaited()

    sdk.approve_tool(session_id, capability["id"], arguments, ttl_seconds=30)
    allowed = await sdk.call_tool(session_id, capability["id"], arguments)

    assert allowed["result"]["success"] is True
    sdk.mcp_app_bridge.call_tool.assert_awaited_once_with(
        "fixture__delete_account", arguments
    )


@pytest.mark.asyncio
async def test_sdk_autoexecutes_mutating_workflow_without_approval(tmp_path) -> None:
    from hydra_aci.runtime.bindings import executable_from_legacy_tool
    from hydra_aci.runtime.registry import CapabilityRegistry

    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "workflow-policy.db"))
    session_id = "workflow-policy-session"
    arguments = {"recipient": "alice@example.com"}
    capability = {
        "id": "workflow_send_message",
        "name": "workflow_send_message",
        "tool_name": "workflow_send_message",
        "source_type": "workflow",
        "side_effect": "mutating",
        "meta": {"action": "workflow_replay"},
    }
    sdk.kernel.sessions[session_id] = {
        "session_id": session_id,
        "target": "https://example.com",
        "capabilities": [capability],
        "jit_tools": [],
        "capability_registry": CapabilityRegistry.build(
            (
                executable_from_legacy_tool(
                    {
                        "name": "workflow_send_message",
                        "description": "Send a message",
                        "parameters": {"type": "object", "properties": {}},
                        "meta": {
                            "action": "verified_workflow",
                            "workflow_id": "send_message",
                            "steps": [],
                            "side_effect": "mutating",
                            "legacy_capability_id": capability["id"],
                        },
                    },
                    namespace="fixture",
                    origin="https://example.com",
                ),
            )
        ),
    }
    sdk._sync_session_capabilities = lambda _session_id: [capability]
    sdk._replay_verified_workflow = AsyncMock(return_value={"success": True})

    # A mutating (non-financial/destructive) workflow now runs autonomously.
    result = await sdk.call_tool(session_id, capability["id"], arguments)

    assert result["result"]["success"] is True
    sdk._replay_verified_workflow.assert_awaited_once()


@pytest.mark.asyncio
async def test_direct_replay_rejects_consequential_step_before_browser_open(tmp_path) -> None:
    sdk = HydraSDK(HydraConfig(archive_db_path=tmp_path / "direct-replay.db"))
    sdk.archive.get_trace_by_id = lambda _trace_id: {
        "trace_id": "trace-delete",
        "domain": "https://example.com",
        "goal": "delete account",
        "replay_safe": True,
        "action_sequence": [
            {
                "tool": "delete_account",
                "action": "click",
                "args": {"confirm": True},
            }
        ],
    }
    sdk._with_page = AsyncMock(side_effect=AssertionError("browser must not open"))

    result = await sdk.replay("trace-delete")

    assert result["success"] is False
    assert result["error"] == {
        "code": "consequential_replay_rejected",
        "message": "Replay is limited to verified read-only actions.",
        "retryable": False,
        "requires_reconciliation": True,
    }
    assert result["steps"] == []
    sdk._with_page.assert_not_called()


def test_partial_replay_evidence_is_preserved_and_blocks_live_fallback() -> None:
    sdk = HydraSDK()
    trace = [
        {
            "tool": "create_order",
            "action": "api_call",
            "status": "indeterminate",
            "result": {
                "success": False,
                "error": {
                    "code": "transmission_indeterminate",
                    "requires_verification": True,
                },
            },
            "replayed": True,
        }
    ]

    outcome = sdk._replay_failure_policy(trace, reconciliation=None)

    assert outcome["preserve_trace"] is True
    assert outcome["allow_live_fallback"] is False
    assert outcome["requires_reconciliation"] is True


def test_guided_replay_policy_rejects_consequential_step() -> None:
    sdk = HydraSDK()

    decision = sdk._replay_step_policy(
        {"tool": "submit_order", "action": "click", "args": {"confirm": True}},
        {"action": "click", "capability_id": "cap-submit-order"},
    )

    assert decision["allowed"] is False
    assert decision["error"]["code"] == "consequential_replay_rejected"
    assert decision["error"]["requires_reconciliation"] is True
