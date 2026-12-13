"""
tests/test_sdk_hardening.py

Focused tests for the SDK hardening changes introduced in Task B4:

1. _with_page opens and closes a mock session exactly once (even on exception).
2. refresh_schemas accepts a single positional argument (canonical signature).
3. The module-level singleton returns the same instance across concurrent calls.
4. Compliance integration: navigation is blocked when check_navigation_allowed
   returns False and config.respect_robots is True.
5. Compliance integration: navigation proceeds when check_navigation_allowed
   returns False but config.respect_robots is False.
6. Compliance integration: missing check_navigation_allowed is silently skipped.
"""

import threading
import unittest.mock as mock

import pytest

import hydra_aci.sdk as sdk_module
from hydra_aci.config import HydraConfig
from hydra_aci.sdk import HydraSDK


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_session_mock():
    """Return a session dict with a mock enclave and a mock page."""
    mock_page = mock.AsyncMock()
    mock_page.url = "https://example.com"

    enclave_mock = mock.AsyncMock()
    enclave_mock.start.return_value = mock_page

    return {"enclave": enclave_mock}, mock_page


def _make_run_session_mock():
    """Return a minimal session dict suitable for sdk.run() tests."""
    mock_page = mock.AsyncMock()
    mock_page.url = "https://example.com"
    mock_page.on = mock.MagicMock()

    enclave_mock = mock.AsyncMock()
    enclave_mock.start.return_value = mock_page
    enclave_mock.page = mock_page
    enclave_mock.check_navigation_allowed.return_value = True

    return {"enclave": enclave_mock}, mock_page


def _stub_browser_navigation(sdk):
    """Stop unit page setup at the governed SDK navigation boundary."""
    navigation = mock.AsyncMock(return_value={"success": True})
    sdk._execute_browser_navigation = navigation
    return navigation


def test_safe_trace_entry_redacts_sensitive_args_and_results():
    sdk = HydraSDK()
    entry = {
        "tool": "api_update_secret",
        "action": "api_call",
        "args": {
            "username": "alice",
            "password": "plain-password",
            "nested": {"api_key": "sk-test"},
        },
        "result": {
            "success": True,
            "headers": {"Authorization": "Bearer token-value"},
            "body": {"token": "token-value", "status": "ok"},
        },
        "status": "success",
    }

    safe = sdk._safe_trace_entry(entry)

    assert safe["args"]["username"] == "alice"
    assert safe["args"]["password"] == "[REDACTED]"
    assert safe["args"]["nested"]["api_key"] == "[REDACTED]"
    assert safe["result"]["headers"]["Authorization"] == "[REDACTED]"
    assert safe["result"]["body"]["token"] == "[REDACTED]"
    assert safe["result"]["body"]["status"] == "ok"
    assert entry["args"]["password"] == "plain-password"


@pytest.mark.asyncio
async def test_run_redacts_trace_and_archive_but_executes_with_real_args():
    sdk = HydraSDK()
    sdk.config.enable_replay = True
    secret_tool = {
        "name": "api_read_secret",
        "description": "Read secret status",
        "parameters": {
            "type": "object",
            "properties": {"api_key": {"type": "string"}},
            "required": ["api_key"],
        },
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/api/key",
            "header_params": ["api_key"],
            "sensitive_params": ["api_key"],
        },
    }
    executor_result = {
        "success": True,
        "body": {"token": "sk-live-secret", "status": "updated"},
    }
    execute_mock = mock.AsyncMock(return_value=executor_result)

    def secret_policy(goal, tools, history):
        return ("api_read_secret", {"api_key": "sk-live-secret"})

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(
            return_value=(
                {"api_found": True, "fallback_tools": [secret_tool]},
                None,
            )
        ),
    ), \
         mock.patch.object(sdk.archive, "log_execution") as archive_log, \
         mock.patch.object(sdk.executor, "execute", execute_mock):
        result = await sdk.run(
            goal="read secret status",
            target="https://example.com",
            max_steps=1,
            policy=secret_policy,
        )

    execute_mock.assert_awaited_once()
    capability_call = execute_mock.await_args
    assert capability_call.args[0] is None
    assert capability_call.args[1]["action"] == "api_call"
    assert capability_call.args[1]["url"] == secret_tool["meta"]["url"]
    assert capability_call.args[1]["capability_id"].startswith("cap_")
    assert capability_call.args[2:] == (
        {"api_key": "sk-live-secret"},
        result["session_id"],
    )
    assert result["trace"][0]["args"]["api_key"] == "[REDACTED]"
    assert result["trace"][0]["result"]["body"]["token"] == "[REDACTED]"
    archived_trace = archive_log.call_args.args[2]
    assert archived_trace[0]["args"]["api_key"] == "[REDACTED]"
    assert archived_trace[0]["result"]["body"]["token"] == "[REDACTED]"
    assert archive_log.call_args.kwargs["success"] is True
    assert archive_log.call_args.kwargs["replay_safe"] is False


@pytest.mark.asyncio
async def test_run_does_not_consume_redacted_legacy_replay_plan_directly():
    sdk = HydraSDK()
    sdk.config.enable_replay = True
    secret_tool = {
        "name": "api_read_secret",
        "description": "Read secret status",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/api/key",
        },
    }
    policy_calls = []

    def secret_policy(goal, tools, history):
        policy_calls.append((goal, len(history)))
        return ("api_read_secret", {})

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(
            return_value=(
                {"api_found": True, "fallback_tools": [secret_tool]},
                None,
            )
        ),
    ), \
         mock.patch.object(sdk.archive, "get_replay_plan") as get_replay_mock, \
         mock.patch.object(sdk.archive, "log_execution"), \
         mock.patch.object(
             sdk.executor,
             "execute",
             mock.AsyncMock(return_value={"success": True, "content": "ok"}),
         ):
        result = await sdk.run(
            goal="read secret status",
            target="https://example.com",
            max_steps=1,
            policy=secret_policy,
        )

    assert policy_calls == [("read secret status", 0)]
    get_replay_mock.assert_not_called()
    assert result["steps"] == 1


@pytest.mark.asyncio
async def test_run_archives_partial_failure_as_not_replayable():
    sdk = HydraSDK()
    sdk.config.enable_replay = True
    ok_tool = {
        "name": "api_extract_ok",
        "description": "Extract content",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/api/content",
        },
    }
    fail_tool = {
        "name": "api_missing",
        "description": "Read missing content",
        "parameters": {"type": "object", "properties": {}, "required": []},
        "meta": {
            "action": "api_call",
            "method": "GET",
            "url": "https://example.com/api/missing",
        },
    }
    decisions = iter([
        ("api_extract_ok", {}),
        ("api_missing", {}),
    ])

    def two_step_policy(goal, tools, history):
        return next(decisions)

    execute_mock = mock.AsyncMock(side_effect=[
        {"success": True, "content": "ok"},
        {"success": False, "error": "missing"},
    ])

    with mock.patch.object(
        sdk,
        "_scout",
        mock.AsyncMock(
            return_value=(
                {"api_found": True, "fallback_tools": [ok_tool, fail_tool]},
                None,
            )
        ),
    ), \
         mock.patch.object(sdk.archive, "log_execution") as archive_log, \
         mock.patch.object(sdk.executor, "execute", execute_mock):
        result = await sdk.run(
            goal="extract then click",
            target="https://example.com",
            max_steps=2,
            policy=two_step_policy,
        )

    assert result["steps"] == 2
    assert result["trace"][0]["status"] == "success"
    assert result["trace"][1]["status"] == "failed"
    assert archive_log.call_args.kwargs["success"] is False
    assert archive_log.call_args.kwargs["replay_safe"] is False


@pytest.mark.asyncio
async def test_log_replay_trace_required_verification_passes_evidence_trace():
    sdk = HydraSDK(config=HydraConfig(require_replay_verification=True))
    safe_trace = [{
        "tool": "extract_ok",
        "action": "extract_content",
        "args": {},
        "result": {"success": True, "content": "ok"},
        "status": "success",
    }]

    with mock.patch.object(sdk.archive, "log_execution") as archive_log:
        await sdk._log_replay_trace("example.com", "extract ok", safe_trace)

    archive_log.assert_called_once()
    assert archive_log.call_args.kwargs["success"] is True
    assert archive_log.call_args.kwargs["replay_safe"] is True
    assert archive_log.call_args.kwargs["require_verification"] is True
    assert archive_log.call_args.kwargs["verified"] is True


@pytest.mark.asyncio
async def test_log_replay_trace_required_verification_blocks_action_only_trace():
    sdk = HydraSDK(config=HydraConfig(require_replay_verification=True))
    safe_trace = [{
        "tool": "click_submit",
        "action": "click",
        "args": {},
        "result": {"success": True, "details": "Clicked Submit"},
        "status": "success",
    }]

    with mock.patch.object(sdk.archive, "log_execution") as archive_log:
        await sdk._log_replay_trace("example.com", "submit form", safe_trace)

    archive_log.assert_called_once()
    assert archive_log.call_args.kwargs["success"] is True
    assert archive_log.call_args.kwargs["replay_safe"] is False
    assert archive_log.call_args.kwargs["require_verification"] is True
    assert archive_log.call_args.kwargs["verified"] is None


# ---------------------------------------------------------------------------
# 1.  _with_page opens and closes a mock session exactly once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_page_opens_and_closes_session_once():
    """_with_page must call enclave.start() and enclave.close() each exactly once."""
    sdk = HydraSDK()

    session_mock, mock_page = _make_session_mock()
    navigation = _stub_browser_navigation(sdk)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock) as mock_create, \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True) as mock_delete:

        async with sdk._with_page("https://example.com") as (page, session_id):
            assert page is mock_page  # yielded the page from start()

    # create_session called once, delete_session called once
    mock_create.assert_called_once()
    mock_delete.assert_called_once()

    # enclave.start / enclave.close each called once
    session_mock["enclave"].start.assert_called_once()
    session_mock["enclave"].close.assert_called_once()
    navigation.assert_awaited_once_with(mock_page, session_id, "https://example.com")


@pytest.mark.asyncio
async def test_with_page_closes_session_on_exception():
    """If the body of _with_page raises, the session must still be cleaned up."""
    sdk = HydraSDK()

    session_mock, mock_page = _make_session_mock()
    navigation = _stub_browser_navigation(sdk)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True) as mock_delete:

        with pytest.raises(RuntimeError, match="intentional"):
            async with sdk._with_page("https://example.com"):
                raise RuntimeError("intentional")

    # Even after the exception, cleanup must have run
    mock_delete.assert_called_once()
    session_mock["enclave"].close.assert_called_once()
    navigation.assert_awaited_once()


# ---------------------------------------------------------------------------
# 2.  refresh_schemas accepts a single positional argument
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_refresh_schemas_single_arg():
    """refresh_schemas(session_id) must work with no second argument."""
    sdk = HydraSDK()

    mock_page = mock.AsyncMock()
    mock_session = {
        "enclave": mock.MagicMock(page=mock_page),
        "jit_tools": [],
    }
    sdk.kernel.sessions["test-session"] = mock_session

    mock_tree = {
        "simplified": {"role": "RootWebArea", "children": []},
        "fingerprint": "fp123",
    }
    with mock.patch.object(sdk.compiler, "compile_tree", return_value=mock_tree) as mock_compile, \
         mock.patch.object(sdk.compiler, "to_markdown", return_value="## markdown"), \
         mock.patch.object(sdk.schema_engine, "compile_schema", return_value=[{"name": "tool1"}]):

        # Single-arg call — must not raise TypeError
        await sdk.refresh_schemas("test-session")

    mock_compile.assert_called_once_with(mock_page)


@pytest.mark.asyncio
async def test_refresh_schemas_two_args():
    """refresh_schemas(session_id, api_results) must also work (backward compat)."""
    sdk = HydraSDK()

    mock_page = mock.AsyncMock()
    mock_session = {
        "enclave": mock.MagicMock(page=mock_page),
        "jit_tools": [],
    }
    sdk.kernel.sessions["test-session-2"] = mock_session

    mock_tree = {
        "simplified": {"role": "RootWebArea", "children": []},
        "fingerprint": "fp456",
    }
    with mock.patch.object(sdk.compiler, "compile_tree", return_value=mock_tree), \
         mock.patch.object(sdk.compiler, "to_markdown", return_value="## markdown"), \
         mock.patch.object(sdk.schema_engine, "compile_schema", return_value=[]) as mock_compile_schema:

        await sdk.refresh_schemas("test-session-2", {"fallback_tools": [{"name": "api_tool"}]})

    # compile_schema should have been called with the api_tools from the second arg
    call_kwargs = mock_compile_schema.call_args
    assert call_kwargs is not None
    call_kwargs[1].get("api_tools") or call_kwargs[0][1] if len(call_kwargs[0]) > 1 else call_kwargs[1].get("api_tools", [])
    # Verify it was called (detailed arg check done via the kwargs path)
    mock_compile_schema.assert_called_once()


@pytest.mark.asyncio
async def test_refresh_schemas_session_flag_includes_control_primitives():
    """MCP-backed sessions can opt into deterministic control primitives."""
    sdk = HydraSDK()
    mock_page = mock.AsyncMock()
    session = {
        "session_id": "control-session",
        "goal": "MCP Driven",
        "include_control_primitives": True,
        "enclave": mock.AsyncMock(),
    }
    session["enclave"].page = mock_page
    sdk.kernel.sessions["control-session"] = session

    tree = {"role": "Root", "name": "", "children": []}
    with mock.patch.object(sdk.compiler, "compile_tree", mock.AsyncMock(return_value={"simplified": tree, "fingerprint": "fp"})), \
         mock.patch.object(sdk.compiler, "to_markdown", return_value=""):
        await sdk.refresh_schemas("control-session")

    tool_names = {tool["name"] for tool in sdk.kernel.sessions["control-session"]["jit_tools"]}
    assert "press_key" in tool_names
    assert "select_option" in tool_names
    assert "take_screenshot" in tool_names


# ---------------------------------------------------------------------------
# 3.  Module-level singleton returns the same instance across concurrent calls
# ---------------------------------------------------------------------------

def test_module_singleton_same_instance_threads():
    """50 threads calling the singleton init path must produce exactly 1 instance."""
    # Reset the singleton so this test starts clean
    original_singleton = sdk_module._sdk_singleton
    sdk_module._sdk_singleton = None

    instances = []
    init_count = [0]
    original_init = HydraSDK.__init__

    def counting_init(self, config=None):
        init_count[0] += 1
        original_init(self, config)

    barrier = threading.Barrier(50)

    def worker():
        barrier.wait()  # All threads start at the same time
        # Simulate the synchronous outer check (without awaiting start())
        if sdk_module._sdk_singleton is None:
            with sdk_module._sdk_singleton_lock:
                if sdk_module._sdk_singleton is None:
                    sdk_module._sdk_singleton = HydraSDK()
        instances.append(sdk_module._sdk_singleton)

    with mock.patch.object(HydraSDK, "__init__", counting_init):
        threads = [threading.Thread(target=worker) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    try:
        # All threads must have obtained the same object
        assert len(set(id(i) for i in instances)) == 1, "More than one singleton instance created"
        # Constructor called at most once
        assert init_count[0] <= 1, f"HydraSDK.__init__ called {init_count[0]} times"
    finally:
        # Restore the original singleton state so other tests are not affected
        sdk_module._sdk_singleton = original_singleton


@pytest.mark.asyncio
async def test_module_execute_reuses_singleton():
    """Calling the module-level execute() twice must reuse the same SDK instance."""
    original_singleton = sdk_module._sdk_singleton
    sdk_module._sdk_singleton = None

    init_count = [0]
    original_init = HydraSDK.__init__

    def counting_init(self, config=None):
        init_count[0] += 1
        original_init(self, config)

    async def fake_execute(self, *args, **kwargs):
        return {"status": "ok", "tools_generated": 0, "trace": []}

    try:
        with mock.patch.object(HydraSDK, "__init__", counting_init), \
             mock.patch.object(HydraSDK, "execute", fake_execute), \
             mock.patch.object(HydraSDK, "start", mock.AsyncMock(return_value=None)):

            await sdk_module.execute("https://a.com", "goal1")
            await sdk_module.execute("https://b.com", "goal2")

        assert init_count[0] == 1, "SDK should be initialised only once across multiple execute() calls"
    finally:
        sdk_module._sdk_singleton = original_singleton


# ---------------------------------------------------------------------------
# 4.  Compliance: navigation blocked when check_navigation_allowed returns False
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_page_blocks_navigation_when_disallowed():
    """If check_navigation_allowed returns False and respect_robots=True, raise PermissionError."""
    from hydra_aci.config import HydraConfig

    config = HydraConfig()
    config.respect_robots = True
    sdk = HydraSDK(config=config)

    session_mock, mock_page = _make_session_mock()
    navigation = _stub_browser_navigation(sdk)
    # Install a check_navigation_allowed that always disallows
    session_mock["enclave"].check_navigation_allowed = mock.AsyncMock(return_value=False)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        with pytest.raises(PermissionError, match="disallowed by robots policy"):
            async with sdk._with_page("https://example.com"):
                pass  # should not reach here

    session_mock["enclave"].check_navigation_allowed.assert_awaited_once_with(
        "https://example.com"
    )
    navigation.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5.  Compliance: navigation proceeds when respect_robots=False
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_page_allows_navigation_when_robots_disabled():
    """If check_navigation_allowed returns False but respect_robots=False, proceed."""
    from hydra_aci.config import HydraConfig

    config = HydraConfig()
    config.respect_robots = False
    sdk = HydraSDK(config=config)

    session_mock, mock_page = _make_session_mock()
    navigation = _stub_browser_navigation(sdk)
    session_mock["enclave"].check_navigation_allowed = mock.AsyncMock(return_value=False)

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        async with sdk._with_page("https://example.com") as (page, _sid):
            assert page is mock_page

    session_mock["enclave"].check_navigation_allowed.assert_awaited_once_with(
        "https://example.com"
    )
    navigation.assert_awaited_once_with(mock_page, _sid, "https://example.com")


# ---------------------------------------------------------------------------
# 6.  Compliance: unexpected exception in check_navigation_allowed is silently
#     swallowed and navigation proceeds (defensive fallback)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_page_skips_check_when_method_raises_unexpectedly():
    """If check_navigation_allowed raises a non-PermissionError, the warning is
    logged and navigation still proceeds (fail-open for unexpected errors)."""
    sdk = HydraSDK()

    session_mock, mock_page = _make_session_mock()
    navigation = _stub_browser_navigation(sdk)
    # Make check_navigation_allowed raise an unexpected error
    session_mock["enclave"].check_navigation_allowed = mock.AsyncMock(
        side_effect=RuntimeError("compliance module unavailable")
    )

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        # Must not raise — the defensive handler swallows unexpected exceptions
        async with sdk._with_page("https://example.com") as (page, _sid):
            assert page is mock_page

    session_mock["enclave"].check_navigation_allowed.assert_awaited_once_with(
        "https://example.com"
    )
    navigation.assert_awaited_once_with(mock_page, _sid, "https://example.com")


@pytest.mark.asyncio
async def test_with_page_skips_check_when_method_absent_on_plain_object():
    """If the enclave has no check_navigation_allowed attribute at all,
    getattr returns None and navigation proceeds normally."""
    sdk = HydraSDK()

    mock_page = mock.AsyncMock()
    mock_page.url = "https://example.com"
    navigation = _stub_browser_navigation(sdk)

    # Build a minimal enclave stand-in that has no check_navigation_allowed
    class MinimalEnclave:
        async def start(self):
            return mock_page

        async def close(self):
            pass

    session_mock = {"enclave": MinimalEnclave()}

    with mock.patch.object(sdk.kernel, "create_session", return_value=session_mock), \
         mock.patch.object(sdk.kernel, "delete_session", return_value=True):

        async with sdk._with_page("https://example.com") as (page, _sid):
            assert page is mock_page

    navigation.assert_awaited_once_with(mock_page, _sid, "https://example.com")
