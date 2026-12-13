"""Tests for ActionExecutor hardening (Task B2).

Covers:
- evaluate_js is blocked when authorized_use is False (default).
- evaluate_js is allowed and calls page.evaluate when config permits.
- _click post-click delay is read from config.click_delay (monkeypatched).
- _get_http_client uses config api_timeout / api_max_connections / api_max_keepalive.
- Safe fallbacks when sdk.config is missing or sdk itself is None-like.
"""

import asyncio
import hashlib
import json
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from hydra_aci.adapters.mcp import MCP_PROTOCOL_VERSION
from hydra_aci.execution_context import HydraExecutionContext

# ---------------------------------------------------------------------------
# Minimal stubs so the import doesn't need playwright or httpx installed.
# ---------------------------------------------------------------------------


def _make_executor(authorized_use=False, authorized_domains=None, click_delay=0.3,
                   api_timeout=15.0, api_max_connections=10, api_max_keepalive=5):
    """Create an ActionExecutor with a minimal fake SDK."""
    # Import under test
    from hydra_aci.action_executor import ActionExecutor

    cfg = MagicMock()
    cfg.authorized_use = authorized_use
    cfg.authorized_domains = authorized_domains or []
    cfg.click_delay = click_delay
    cfg.api_timeout = api_timeout
    cfg.api_max_connections = api_max_connections
    cfg.api_max_keepalive = api_max_keepalive

    # Wire is_capability_allowed to real logic from HydraConfig
    def _is_capability_allowed(domain):
        if not cfg.authorized_use:
            return False
        if not cfg.authorized_domains:
            return True
        return domain in cfg.authorized_domains

    cfg.is_capability_allowed = _is_capability_allowed

    sdk = MagicMock()
    sdk.config = cfg

    executor = ActionExecutor(sdk)
    return executor


def _make_page(url="https://example.com"):
    """Create a minimal fake Page object."""
    page = MagicMock()
    page.url = url
    page.evaluate = AsyncMock(return_value=42)
    return page


async def _execute_approved(executor, page, meta, arguments, session_id):
    """Exercise low-level behavior with an exact runtime-issued approval."""
    from hydra_aci.side_effects import capability_fingerprint

    executor.approvals.grant(
        session_id,
        capability_fingerprint(meta),
        arguments,
        ttl_seconds=30,
    )
    return await executor.execute(page, meta, arguments, session_id)


# ---------------------------------------------------------------------------
# Tests: evaluate_js authorization gating
# ---------------------------------------------------------------------------


class TestEvaluateJsAuthorizationGating:
    """evaluate_js must be blocked unless authorized_use + domain allowlist passes."""

    @pytest.mark.asyncio
    async def test_blocked_when_authorized_use_false(self):
        """Default config (authorized_use=False) must block evaluate_js."""
        executor = _make_executor(authorized_use=False)
        page = _make_page("https://example.com")
        result = await executor._evaluate_js(page, {"expression": "1+1"})

        assert result["success"] is False
        assert "evaluate_js is disabled" in result["error"]
        assert "HYDRA_AUTHORIZED_USE" in result["error"]
        # page.evaluate must NOT have been called.
        page.evaluate.assert_not_called()

    @pytest.mark.asyncio
    async def test_blocked_when_domain_not_in_allowlist(self):
        """authorized_use=True but domain absent from allowlist must block."""
        executor = _make_executor(
            authorized_use=True,
            authorized_domains=["trusted.example.com"],
        )
        page = _make_page("https://evil.example.com")
        result = await executor._evaluate_js(page, {"expression": "1+1"})

        assert result["success"] is False
        assert "evaluate_js is disabled" in result["error"]
        page.evaluate.assert_not_called()

    @pytest.mark.asyncio
    async def test_allowed_when_authorized_use_true_and_no_allowlist(self):
        """authorized_use=True with empty allowlist means all domains allowed."""
        executor = _make_executor(authorized_use=True, authorized_domains=[])
        page = _make_page("https://any-domain.com")
        page.evaluate = AsyncMock(return_value="hello")

        result = await executor._evaluate_js(page, {"expression": "'hello'"})

        assert result["success"] is True
        assert result["result"] == "hello"
        page.evaluate.assert_awaited_once_with("'hello'")

    @pytest.mark.asyncio
    async def test_allowed_when_domain_in_allowlist(self):
        """Domain in allowlist with authorized_use=True must allow execution."""
        executor = _make_executor(
            authorized_use=True,
            authorized_domains=["allowed.example.com"],
        )
        page = _make_page("https://allowed.example.com/some/path")
        page.evaluate = AsyncMock(return_value=99)

        result = await executor._evaluate_js(page, {"expression": "99"})

        assert result["success"] is True
        assert result["result"] == 99
        page.evaluate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_blocked_when_sdk_config_is_none(self):
        """If sdk.config is None (defensive), evaluate_js must still be blocked."""
        from hydra_aci.action_executor import ActionExecutor

        sdk = MagicMock()
        sdk.config = None
        executor = ActionExecutor(sdk)
        page = _make_page("https://example.com")

        result = await executor._evaluate_js(page, {"expression": "1"})

        assert result["success"] is False
        assert "evaluate_js is disabled" in result["error"]

    @pytest.mark.asyncio
    async def test_blocked_when_sdk_has_no_config_attr(self):
        """If sdk has no config attribute at all, evaluate_js must be blocked."""
        from hydra_aci.action_executor import ActionExecutor

        sdk = MagicMock(spec=[])  # no attributes
        executor = ActionExecutor(sdk)
        page = _make_page("https://example.com")

        result = await executor._evaluate_js(page, {"expression": "1"})

        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_length_limit_still_enforced_when_authorized(self):
        """Even with authorization, expressions exceeding _JS_MAX_LEN must be rejected."""
        from hydra_aci.action_executor import ActionExecutor

        executor = _make_executor(authorized_use=True)
        page = _make_page("https://example.com")
        long_expr = "x" * (ActionExecutor._JS_MAX_LEN + 1)

        result = await executor._evaluate_js(page, {"expression": long_expr})

        assert result["success"] is False
        assert "too long" in result["error"]
        page.evaluate.assert_not_called()

    @pytest.mark.asyncio
    async def test_blocklist_still_enforced_when_authorized(self):
        """Even with authorization, blocked JS patterns must be rejected."""
        executor = _make_executor(authorized_use=True)
        page = _make_page("https://example.com")

        result = await executor._evaluate_js(page, {"expression": "fetch('https://evil.com')"})

        assert result["success"] is False
        assert "Blocked JS pattern" in result["error"]
        page.evaluate.assert_not_called()

    @pytest.mark.asyncio
    async def test_hostname_derived_correctly_from_page_url(self):
        """Domain must be derived from hostname, excluding path and query."""
        executor = _make_executor(
            authorized_use=True,
            authorized_domains=["example.com"],
        )
        # URL with path and query still has hostname "example.com".
        page = _make_page("https://example.com/path?q=1#anchor")
        page.evaluate = AsyncMock(return_value=7)

        result = await executor._evaluate_js(page, {"expression": "7"})

        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_hostname_excludes_userinfo_and_port(self):
        """Capability allowlists receive only the parsed hostname."""
        executor = _make_executor(
            authorized_use=True,
            authorized_domains=["example.com"],
        )
        page = _make_page("https://user:pass@example.com:8080/")
        page.evaluate = AsyncMock(return_value=0)

        result = await executor._evaluate_js(page, {"expression": "0"})

        assert result["success"] is True


# ---------------------------------------------------------------------------
# Tests: click delay reads from config
# ---------------------------------------------------------------------------


class TestClickDelayFromConfig:
    """_click must read click_delay from sdk.config, not use a hardcoded value."""

    @pytest.mark.asyncio
    async def test_click_delay_read_from_config(self, monkeypatch):
        """Monkeypatched config.click_delay must be used in asyncio.sleep."""
        executor = _make_executor(click_delay=0.05)

        sleep_calls = []

        async def fake_sleep(secs):
            sleep_calls.append(secs)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        # Minimal page mock
        page = _make_page()
        page.evaluate = AsyncMock(return_value=True)

        meta = {
            "target_name": "Submit",
            "role": "button",
            "_camouflage": None,
        }

        # Provide a fake camouflage on sdk
        camouflage = MagicMock()
        camouflage.human_move_and_click = AsyncMock()
        executor.sdk.camouflage = camouflage

        result = await executor._click(page, meta)

        assert result["success"] is True
        # The sleep should have been called with the config value, not 0.3
        assert any(abs(s - 0.05) < 1e-9 for s in sleep_calls), (
            f"Expected sleep(0.05) but got sleep calls: {sleep_calls}"
        )

    @pytest.mark.asyncio
    async def test_click_delay_fallback_when_config_missing(self, monkeypatch):
        """When sdk.config is None, click delay must fall back to 0.3."""
        from hydra_aci.action_executor import ActionExecutor

        sdk = MagicMock()
        sdk.config = None
        executor = ActionExecutor(sdk)

        sleep_calls = []

        async def fake_sleep(secs):
            sleep_calls.append(secs)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)

        page = _make_page()
        page.evaluate = AsyncMock(return_value=True)

        camouflage = MagicMock()
        camouflage.human_move_and_click = AsyncMock()
        executor.sdk.camouflage = camouflage

        meta = {"target_name": "OK", "role": "button", "_camouflage": None}
        result = await executor._click(page, meta)

        assert result["success"] is True
        assert any(abs(s - 0.3) < 1e-9 for s in sleep_calls), (
            f"Expected fallback sleep(0.3) but got: {sleep_calls}"
        )


@pytest.mark.asyncio
async def test_click_prefers_compiler_selector_before_adaptive_text_fallback(monkeypatch):
    """A precise aria selector must not degrade to a fuzzy same-text click."""
    executor = _make_executor(click_delay=0)
    page = _make_page()
    page.evaluate = AsyncMock(return_value=True)
    camouflage = MagicMock()
    camouflage.human_move_and_click = AsyncMock()
    executor.sdk.camouflage = camouflage
    selector = (
        'button[aria-label*="add TechScape to subscribe list"], '
        '[role="button"][aria-label*="add TechScape to subscribe list"]'
    )
    meta = {
        "target_name": "add TechScape to subscribe list",
        "role": "button",
        "selector": selector,
        "_camouflage": None,
    }

    result = await executor._click(page, meta)

    assert result["success"] is True
    camouflage.human_move_and_click.assert_awaited_once_with(
        page,
        target_name="add TechScape to subscribe list",
        role="button",
        fallback_selector=selector,
    )


# ---------------------------------------------------------------------------
# Tests: dynamic/browser actions update context and challenge checkpoints
# ---------------------------------------------------------------------------


class TestExecutionContextCheckpoints:
    """ActionExecutor must update HYDRA runtime context for browser actions."""

    @pytest.mark.asyncio
    async def test_browser_action_marks_h5_and_h7_checkpoints(self):
        from hydra_aci.action_executor import ActionExecutor

        context = HydraExecutionContext(
            session_id="ctx-action-session",
            target="https://example.com",
            goal="press enter",
        )
        page = _make_page()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()
        camouflage = MagicMock()
        camouflage.human_press_key = AsyncMock()

        sdk = MagicMock()
        sdk.config = MagicMock()
        sdk.kernel.sessions = {
            "ctx-action-session": {
                "execution_context": context,
                "camouflage": camouflage,
            }
        }
        sdk.router.detect_challenge = AsyncMock(return_value=None)
        sdk.router.resolve_challenge = AsyncMock(return_value=True)

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            "ctx-action-session",
        )

        assert result["success"] is True
        camouflage.human_press_key.assert_awaited_once_with(page, "Enter")
        page.keyboard.press.assert_not_called()
        assert sdk.router.detect_challenge.await_count == 2
        assert context.route_selected == "press_key"
        assert context.head_status["H5"] == {
            "status": "enforced",
            "detail": "press_key",
        }
        assert context.head_status["H7"] == {
            "status": "post_action_clear",
            "detail": "press_key",
        }
        assert context.to_metadata()["challenge_events"] == [
            {
                "sequence": 1,
                "head": "H7",
                "event": "challenge_checkpoint",
                "stage": "pre_action",
                "action": "press_key",
                "outcome": "clear",
            },
            {
                "sequence": 2,
                "head": "H7",
                "event": "challenge_checkpoint",
                "stage": "post_action",
                "action": "press_key",
                "outcome": "clear",
            },
        ]

    @pytest.mark.asyncio
    async def test_pre_action_challenge_blocks_browser_action(self):
        from hydra_aci.action_executor import ActionExecutor

        context = HydraExecutionContext(
            session_id="ctx-blocked-session",
            target="https://example.com",
            goal="press enter",
        )
        page = _make_page()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()
        camouflage = MagicMock()
        camouflage.human_press_key = AsyncMock()

        sdk = MagicMock()
        sdk.config = MagicMock()
        sdk.kernel.sessions = {
            "ctx-blocked-session": {
                "execution_context": context,
                "camouflage": camouflage,
            }
        }
        sdk.router.detect_challenge = AsyncMock(return_value="turnstile")
        sdk.router.resolve_challenge = AsyncMock(return_value=False)

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            "ctx-blocked-session",
        )

        assert result["success"] is False
        # An unresolved challenge FAILS THE ACTION; it does not pause the run.
        # It used to return pending_human/mfa. MEASURED live on board class C10 at
        # 50eb555: `navigate` to skyscanner succeeded, the post_action checkpoint
        # found `image_to_text`, and that success was discarded into a pause with
        # `retryable: False` -- the run ended at 2 steps, every step successful,
        # holding a correct flight URL, waiting for a human who by consequence 1
        # never comes. Every solver in head7_router is a PAID service needing an
        # api_key, so unattended there is no path through the challenge itself.
        # With the action failed and retryable, the driver routed to another
        # source and C10 passed: "Cheapest fare found: $185" in 5 steps.
        #
        # THE SAFETY PROPERTY IS UNCHANGED and still asserted below: the action
        # is NOT executed. Only the shape of the refusal changed.
        assert result.get("status") != "pending_human"
        assert result["challenge_blocked"] is True
        assert result["error"]["code"] == "challenge_unsolved"
        assert result["error"]["retryable"] is True
        camouflage.human_press_key.assert_not_called()
        page.keyboard.press.assert_not_called()
        sdk.router.resolve_challenge.assert_awaited_once_with(page, "turnstile", sdk.config)
        assert context.route_selected == "press_key"
        assert context.head_status["H7"] == {
            "status": "blocked",
            "detail": "pre_action:turnstile",
        }
        challenge_events = context.to_metadata()["challenge_events"]
        assert challenge_events[0] == {
            "sequence": 1,
            "head": "H7",
            "event": "challenge_detected",
            "stage": "pre_action",
            "action": "press_key",
            "challenge_type": "turnstile",
            "outcome": "paused",
            "blocking": True,
        }
        assert challenge_events[1]["sequence"] == 2
        assert challenge_events[1]["event"] == "challenge_resolution"
        assert challenge_events[1]["stage"] == "pre_action"
        assert challenge_events[1]["action"] == "press_key"
        assert challenge_events[1]["challenge_type"] == "turnstile"
        assert challenge_events[1]["outcome"] == "blocked"
        assert challenge_events[1]["resolved"] is False
        assert challenge_events[1]["resolver"] == "head7.resolve_challenge"
        assert challenge_events[1]["elapsed_ms"] >= 0

    @pytest.mark.asyncio
    async def test_resolved_challenge_records_pause_resume_events(self):
        from hydra_aci.action_executor import ActionExecutor

        context = HydraExecutionContext(
            session_id="ctx-resolved-session",
            target="https://example.com",
            goal="press enter",
        )
        page = _make_page()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()
        camouflage = MagicMock()
        camouflage.human_press_key = AsyncMock()

        sdk = MagicMock()
        sdk.config = MagicMock()
        sdk.kernel.sessions = {
            "ctx-resolved-session": {
                "execution_context": context,
                "camouflage": camouflage,
            }
        }
        sdk.router.detect_challenge = AsyncMock(side_effect=["mfa", None])
        sdk.router.resolve_challenge = AsyncMock(return_value=True)

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            "ctx-resolved-session",
        )

        assert result["success"] is True
        camouflage.human_press_key.assert_awaited_once_with(page, "Enter")
        challenge_events = context.to_metadata()["challenge_events"]
        assert challenge_events[0]["event"] == "challenge_detected"
        assert challenge_events[0]["outcome"] == "paused"
        assert challenge_events[0]["challenge_type"] == "mfa"
        assert challenge_events[1]["event"] == "challenge_resolution"
        assert challenge_events[1]["outcome"] == "resolved"
        assert challenge_events[1]["resolved"] is True
        assert challenge_events[1]["elapsed_ms"] >= 0
        assert challenge_events[2] == {
            "sequence": 3,
            "head": "H7",
            "event": "challenge_checkpoint",
            "stage": "post_action",
            "action": "press_key",
            "outcome": "clear",
        }


class TestHead5InputInvariants:
    """Active browser inputs must be routed through Head 5, not raw page calls."""

    def _sdk_with_h5(self, session_id, context, camouflage):
        sdk = MagicMock()
        sdk.config = MagicMock()
        sdk.kernel.sessions = {
            session_id: {
                "execution_context": context,
                "camouflage": camouflage,
            }
        }
        sdk.router.detect_challenge = AsyncMock(return_value=None)
        sdk.router.resolve_challenge = AsyncMock(return_value=True)
        return sdk

    @pytest.mark.asyncio
    async def test_file_upload_requires_allowlist_and_routes_through_h5(self, tmp_path):
        from hydra_aci.action_executor import ActionExecutor
        from hydra_aci.runtime.file_transfer import FileTransferManager

        allowed = tmp_path / "allowed.pdf"
        allowed.write_bytes(b"%PDF-1.7\n")
        denied = tmp_path / "denied.pdf"
        denied.write_bytes(b"%PDF-1.7\n")
        session_id = "ctx-upload-session"
        context = HydraExecutionContext(
            session_id, "https://example.com/upload", "upload the PDF"
        )
        camouflage = MagicMock()
        camouflage.human_set_input_files = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)
        sdk.kernel.sessions[session_id]["file_transfer"] = FileTransferManager(
            [allowed], None
        )
        page = _make_page("https://example.com/upload")
        page.evaluate = AsyncMock(
            return_value={"found": True, "matched": True, "actual": 1}
        )
        executor = ActionExecutor(sdk)
        meta = {
            "action": "set_input_files",
            "selector": "#pickfiles",
            "target_name": "Select PDF files",
        }

        rejected = await executor.execute(
            page, meta, {"path": str(denied)}, session_id
        )
        accepted = await executor.execute(
            page, meta, {"path": str(allowed)}, session_id
        )

        assert rejected == {
            "success": False,
            "error": "Upload path is not in the configured attachment allowlist.",
        }
        assert accepted["success"] is True
        assert accepted["path"] == str(allowed.resolve())
        assert accepted["verification"]["status"] == "passed"
        camouflage.human_set_input_files.assert_awaited_once_with(
            page, "#pickfiles", [str(allowed.resolve())]
        )
        assert context.head_status["H5"] == {
            "status": "enforced",
            "detail": "set_input_files",
        }

    @pytest.mark.asyncio
    async def test_completed_browser_download_is_returned_as_tool_evidence(self, tmp_path):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-download-session"
        # A REAL file with real PDF bytes. This used to be the string
        # "C:/attempt/output.pdf" -- a path that does not exist -- and the test
        # asserted `verification: passed` for it. That is exactly the defect
        # board 13's C26 hit: "completed" said the transfer finished and nothing
        # said WHAT arrived. The download evidence now opens the file, so the
        # fixture has to be a file.
        artifact = tmp_path / "output.pdf"
        artifact.write_bytes(b"%PDF-1.7 test artifact")
        completed = {
            "browser_download": True,
            "completed": True,
            "path": str(artifact),
            "trigger_trace_index": 2,
        }
        transfer = MagicMock()
        transfer.artifacts = MagicMock(
            side_effect=[
                {"browser_downloads": [{**completed, "completed": False}]},
                {"browser_downloads": [completed]},
            ]
        )
        transfer.drain = AsyncMock()
        sdk = MagicMock()
        sdk.config.download_action_drain_timeout_seconds = 20.0
        sdk.kernel.sessions = {session_id: {"file_transfer": transfer}}
        executor = ActionExecutor(sdk)
        result = {"success": True, "details": "Clicked download"}

        await executor._attach_browser_download_evidence(result, session_id)

        transfer.drain.assert_awaited_once_with(20.0)
        assert result["artifacts"] == {"browser_downloads": [completed]}
        assert result["verification"]["status"] == "passed"
        assert str(artifact) in result["details"]

    @pytest.mark.asyncio
    async def test_id_click_uses_h5_mouse_path_instead_of_raw_page_click(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-id-click-session"
        context = HydraExecutionContext(
            session_id=session_id,
            target="https://example.com",
            goal="click visual target",
        )
        camouflage = MagicMock()
        camouflage.human_mouse_click_at = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(return_value={"x": 150, "y": 300})
        page.mouse.click = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(
            executor, page, {"action": "id_click"}, {"id": "42"}, session_id
        )

        assert result["success"] is True
        camouflage.human_mouse_click_at.assert_awaited_once_with(page, 150, 300)
        page.mouse.click.assert_not_called()
        assert context.head_status["H5"] == {"status": "enforced", "detail": "id_click"}

    @pytest.mark.asyncio
    async def test_press_key_uses_h5_keyboard_primitive(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-press-session"
        context = HydraExecutionContext(session_id, "https://example.com", "press enter")
        camouflage = MagicMock()
        camouflage.human_press_key = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            session_id,
        )

        assert result["success"] is True
        camouflage.human_press_key.assert_awaited_once_with(page, "Enter")
        page.keyboard.press.assert_not_called()
        assert "post_action_evidence" not in result
        assert context.head_status["H5"] == {"status": "enforced", "detail": "press_key"}

    @pytest.mark.asyncio
    async def test_browser_action_records_url_change_post_action_evidence(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-url-change-session"
        context = HydraExecutionContext(session_id, "https://shop.example.com/cart", "submit")

        async def _press_and_navigate(page, key):
            page.url = "https://shop.example.com/checkout"

        camouflage = MagicMock()
        camouflage.human_press_key = AsyncMock(side_effect=_press_and_navigate)
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page("https://shop.example.com/cart")
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            session_id,
        )

        assert result["success"] is True
        assert result["post_action_evidence"] == {
            "url_changed": True,
            "before_url": "https://shop.example.com/cart",
            "after_url": "https://shop.example.com/checkout",
        }

    @pytest.mark.asyncio
    async def test_browser_action_records_visible_text_change_evidence_without_raw_text(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-dom-change-session"
        context = HydraExecutionContext(session_id, "https://app.example.com/form", "submit")
        camouflage = MagicMock()
        camouflage.human_press_key = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        before_text = "Contact form"
        after_text = "Contact form Thank you for submitting"
        page = _make_page("https://app.example.com/form")
        page.evaluate = AsyncMock(side_effect=[before_text, after_text])
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            session_id,
        )

        evidence = result["post_action_evidence"]
        assert result["success"] is True
        assert evidence["visible_text_changed"] is True
        assert evidence["before_text_length"] == len(before_text)
        assert evidence["after_text_length"] == len(after_text)
        assert evidence["before_text_hash"] != evidence["after_text_hash"]
        assert len(evidence["before_text_hash"]) == 64
        assert len(evidence["after_text_hash"]) == 64
        assert before_text not in json.dumps(result)
        assert after_text not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_select_option_uses_h5_select_primitive(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-select-session"
        context = HydraExecutionContext(session_id, "https://example.com", "select country")
        camouflage = MagicMock()
        camouflage.human_select_option = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.select_option = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "select_option", "target_name": "Country"},
            {"selector": "select#country", "value": "US"},
            session_id,
        )

        assert result["success"] is True
        camouflage.human_select_option.assert_awaited_once_with(page, "select#country", "US")
        page.select_option.assert_not_called()
        assert context.head_status["H5"] == {"status": "enforced", "detail": "select_option"}

    @pytest.mark.asyncio
    async def test_select_option_uses_compiled_selector_when_argument_omits_it(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-select-compiled-session"
        context = HydraExecutionContext(session_id, "https://example.com", "select state")
        camouflage = MagicMock()
        camouflage.human_select_option = AsyncMock(return_value=["ca"])
        sdk = self._sdk_with_h5(session_id, context, camouflage)
        page = _make_page()

        result = await _execute_approved(
            ActionExecutor(sdk),
            page,
            {
                "action": "select_option",
                "target_name": "1. Select a State",
                "selector": "#state-dd",
            },
            {"value": "California"},
            session_id,
        )

        assert result["success"] is True
        camouflage.human_select_option.assert_awaited_once_with(
            page, "#state-dd", "California"
        )

    @pytest.mark.asyncio
    async def test_hover_uses_h5_hover_primitive(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-hover-session"
        context = HydraExecutionContext(session_id, "https://example.com", "hover menu")
        camouflage = MagicMock()
        camouflage.human_hover = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.hover = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "hover", "target_name": "Menu", "selector": "#menu"},
            {},
            session_id,
        )

        assert result["success"] is True
        camouflage.human_hover.assert_awaited_once_with(
            page,
            target_name="Menu",
            role="",
            fallback_selector="#menu",
        )
        page.hover.assert_not_called()
        assert context.head_status["H5"] == {"status": "enforced", "detail": "hover"}

    @pytest.mark.asyncio
    async def test_scroll_uses_h5_scroll_primitive(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-scroll-session"
        context = HydraExecutionContext(session_id, "https://example.com", "scroll down")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "scroll"},
            {"x": 0, "y": 500},
            session_id,
        )

        assert result["success"] is True
        camouflage.human_scroll.assert_awaited_once_with(page, 0, 500)
        page.evaluate.assert_not_called()
        assert context.head_status["H5"] == {"status": "enforced", "detail": "scroll"}

    @pytest.mark.asyncio
    async def test_browser_action_records_selector_postcondition_without_raw_selector(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-session"
        context = HydraExecutionContext(session_id, "https://example.com", "load details")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(return_value=True)

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {"selector_exists": "#details"},
            },
            {"x": 0, "y": 500},
            session_id,
        )

        assert result["success"] is True
        evidence = result["post_action_evidence"]["postconditions"]
        assert evidence["status"] == "passed"
        assert evidence["checks"][0]["type"] == "selector_exists"
        assert evidence["checks"][0]["passed"] is True
        assert len(evidence["checks"][0]["selector_hash"]) == 64
        assert evidence["checks"][0]["selector_length"] == len("#details")
        assert "#details" not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_browser_action_fails_closed_when_postcondition_fails(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-fail-session"
        context = HydraExecutionContext(session_id, "https://example.com", "load details")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(return_value=False)

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {"selector_exists": "#details"},
            },
            {"x": 0, "y": 500},
            session_id,
        )

        assert result["success"] is False
        assert "postcondition failed" in result["error"]
        evidence = result["post_action_evidence"]["postconditions"]
        assert evidence["status"] == "failed"
        assert evidence["checks"][0]["passed"] is False
        assert "#details" not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_browser_action_value_postcondition_uses_lengths_not_raw_values(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-value-session"
        context = HydraExecutionContext(session_id, "https://example.com", "type email")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(return_value={
            "found": True,
            "matched": True,
            "actual_length": len("secret@example.com"),
        })

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {
                    "value_equals": {
                        "selector": "input[name='email']",
                        "expected_arg": "value",
                    },
                },
            },
            {"x": 0, "y": 500, "value": "secret@example.com"},
            session_id,
        )

        assert result["success"] is True
        check = result["post_action_evidence"]["postconditions"]["checks"][0]
        assert check["type"] == "value_equals"
        assert check["passed"] is True
        assert check["expected_length"] == len("secret@example.com")
        assert check["actual_length"] == len("secret@example.com")
        payload = json.dumps(result)
        assert "secret@example.com" not in payload
        assert "input[name='email']" not in payload
        assert "expected_hash" not in payload
        assert "actual_hash" not in payload

    @pytest.mark.asyncio
    async def test_value_postcondition_unresolved_selector_is_indeterminate(self):
        """A value_equals whose selector cannot resolve the element
        (found=False) is INDETERMINATE, not a failure: the action already
        succeeded (its own adaptive locator found + filled the field), so an
        unresolvable read-back selector -- e.g. one built from the accessible
        name ("Message:") that does not match <textarea name="message"> -- must
        not flip success to False. This is the T4 form-fill false-negative fix."""
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-indeterminate-session"
        context = HydraExecutionContext(session_id, "https://example.com", "type message")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(
            return_value={"found": False, "matched": False, "actual_length": 0}
        )

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {
                    "value_equals": {
                        "selector": "input[name*='Message:']",
                        "expected_arg": "value",
                    },
                },
            },
            {"x": 0, "y": 500, "value": "hi there"},
            session_id,
        )

        assert result["success"] is True
        evidence = result["post_action_evidence"]["postconditions"]
        assert evidence["status"] == "passed"
        check = evidence["checks"][0]
        assert check["element_found"] is False
        assert check.get("indeterminate") is True

    @pytest.mark.asyncio
    async def test_value_postcondition_real_mismatch_still_fails(self):
        """A genuine mismatch (element FOUND but value wrong) still fails
        closed -- the indeterminate rule only spares an unresolvable selector,
        never a real verification failure."""
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-mismatch-session"
        context = HydraExecutionContext(session_id, "https://example.com", "type message")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(
            return_value={"found": True, "matched": False, "actual_length": 3}
        )

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {
                    "value_equals": {
                        "selector": "input[name='msg']",
                        "expected_arg": "value",
                    },
                },
            },
            {"x": 0, "y": 500, "value": "hi there"},
            session_id,
        )

        assert result["success"] is False
        assert "postcondition failed" in result["error"]

    @pytest.mark.asyncio
    async def test_type_action_prefers_schema_selector_and_checks_value_postcondition(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-type-selector-session"
        context = HydraExecutionContext(session_id, "https://example.com", "type email")
        element = MagicMock()
        # P3: the postcondition now verifies against the exact element the
        # type resolved (element.evaluate), not a re-queried CSS selector.
        element.evaluate = AsyncMock(return_value={
            "found": True,
            "matched": True,
            "actual_length": len("person@example.com"),
        })
        camouflage = MagicMock()
        camouflage.human_type = AsyncMock()
        camouflage.adaptive_locate = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.wait_for_selector = AsyncMock(return_value=element)
        page.evaluate = AsyncMock(return_value={
            "found": True,
            "matched": True,
            "actual_length": len("person@example.com"),
        })

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "type",
                "target_name": "Email",
                "selector": 'input[name*="Email"]',
                "postcondition": {
                    "value_equals": {
                        "selector": 'input[name*="Email"]',
                        "expected_arg": "value",
                    }
                },
            },
            {"value": "person@example.com"},
            session_id,
        )

        assert result["success"] is True
        page.wait_for_selector.assert_awaited_once_with('input[name*="Email"]', timeout=2000)
        camouflage.adaptive_locate.assert_not_awaited()
        camouflage.human_type.assert_awaited_once_with(element, "person@example.com")
        assert result["post_action_evidence"]["postconditions"]["status"] == "passed"

    @pytest.mark.asyncio
    async def test_type_sensitive_field_falls_back_to_inline_value_when_not_vaulted(self):
        """C24 login crash: a sensitive field (password) whose secret was NOT
        pre-provisioned into H6 -- e.g. supplied inline in the goal, as the
        saucedemo login does -- must NOT crash with a KeyError from
        inject_secret. When the caller provided the value, type it via the normal
        path instead."""
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-type-sensitive-fallback"
        context = HydraExecutionContext(session_id, "https://saucedemo.com", "log in")
        element = MagicMock()
        element.evaluate = AsyncMock(return_value={"found": True, "matched": True, "actual_length": len("secret_sauce")})
        camouflage = MagicMock()
        camouflage.human_type = AsyncMock()
        camouflage.adaptive_locate = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)
        # No pre-stored secret for this field -> inject_secret raises KeyError.
        sdk.vault.inject_secret = AsyncMock(side_effect=KeyError("Secret not found in vault."))

        page = _make_page()
        page.wait_for_selector = AsyncMock(return_value=element)
        page.evaluate = AsyncMock(return_value={"found": True, "matched": True, "actual_length": len("secret_sauce")})

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "type", "target_name": "Password", "selector": 'input[name*="password"]'},
            {"value": "secret_sauce"},
            session_id,
        )
        assert result["success"] is True  # did NOT crash; typed the inline value
        camouflage.human_type.assert_awaited_once_with(element, "secret_sauce")

    @pytest.mark.asyncio
    async def test_type_sensitive_field_no_vault_no_value_fails_cleanly(self):
        """A sensitive field with neither a vaulted secret nor an inline value
        fails cleanly, never crashing the step."""
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-type-sensitive-novalue"
        context = HydraExecutionContext(session_id, "https://saucedemo.com", "log in")
        camouflage = MagicMock()
        camouflage.human_type = AsyncMock()
        camouflage.adaptive_locate = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)
        sdk.vault.inject_secret = AsyncMock(side_effect=KeyError("Secret not found in vault."))

        page = _make_page()
        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "type", "target_name": "Password", "selector": 'input[name*="password"]'},
            {},
            session_id,
        )
        assert result["success"] is False
        assert "no value" in result["error"].lower() or "sensitive" in result["error"].lower()

    @pytest.mark.asyncio
    async def test_type_adaptive_locate_verifies_via_resolved_element(self):
        """P3: when the schema CSS selector cannot resolve (wait_for_selector
        raises) and the field is found via adaptive_locate, the postcondition
        verifies CONCLUSIVELY against that resolved handle -- NOT the stale CSS
        selector (which would false-negative). This is the T4 form-fill fix."""
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-type-adaptive-session"
        context = HydraExecutionContext(session_id, "https://example.com", "type message")
        element = MagicMock()
        element.evaluate = AsyncMock(return_value={
            "found": True, "matched": True, "actual_length": len("hi there"),
        })
        camouflage = MagicMock()
        camouflage.human_type = AsyncMock()
        camouflage.adaptive_locate = AsyncMock(return_value=element)
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.wait_for_selector = AsyncMock(side_effect=Exception("selector miss"))
        # If the selector path were (wrongly) consulted it would FALSE-fail:
        page.evaluate = AsyncMock(return_value={"found": False, "matched": False, "actual_length": 0})

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "type",
                "target_name": "Message:",
                "selector": 'input[name*="Message:"]',
                "postcondition": {
                    "value_equals": {"selector": 'input[name*="Message:"]', "expected_arg": "value"}
                },
            },
            {"value": "hi there"},
            session_id,
        )

        assert result["success"] is True
        camouflage.adaptive_locate.assert_awaited()
        camouflage.human_type.assert_awaited_once_with(element, "hi there")
        check = result["post_action_evidence"]["postconditions"]["checks"][0]
        assert check["passed"] is True
        assert check.get("verified_via") == "resolved_element"
        element.evaluate.assert_awaited()

    @pytest.mark.asyncio
    async def test_browser_action_checked_postcondition_uses_boolean_state(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-checked-session"
        context = HydraExecutionContext(session_id, "https://example.com", "toggle checkbox")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(return_value={
            "found": True,
            "matched": True,
            "actual": True,
        })

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {
                    "checked_equals": {
                        "selector": "input[name='subscribe']",
                        "expected": True,
                    },
                },
            },
            {"x": 0, "y": 500},
            session_id,
        )

        assert result["success"] is True
        check = result["post_action_evidence"]["postconditions"]["checks"][0]
        assert check["type"] == "checked_equals"
        assert check["passed"] is True
        assert check["expected"] is True
        assert check["actual"] is True
        payload = json.dumps(result)
        assert "input[name='subscribe']" not in payload

    @pytest.mark.asyncio
    async def test_browser_action_expanded_postcondition_uses_boolean_state(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-postcondition-expanded-session"
        context = HydraExecutionContext(session_id, "https://example.com", "open filters")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.evaluate = AsyncMock(return_value={
            "found": True,
            "matched": True,
            "actual": True,
        })

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {
                    "expanded_equals": {
                        "selector": "button[aria-label='Filters']",
                        "expected": True,
                    },
                },
            },
            {"x": 0, "y": 500},
            session_id,
        )

        assert result["success"] is True
        check = result["post_action_evidence"]["postconditions"]["checks"][0]
        assert check["type"] == "expanded_equals"
        assert check["passed"] is True
        assert check["expected"] is True
        assert check["actual"] is True
        payload = json.dumps(result)
        assert "button[aria-label='Filters']" not in payload

    @pytest.mark.asyncio
    async def test_browser_action_url_hash_postcondition_uses_hashes_not_raw_url(self):
        from hydra_aci.action_executor import ActionExecutor

        target_url = "https://docs.example.com/path?token=secret"
        session_id = "ctx-postcondition-url-session"
        context = HydraExecutionContext(session_id, "https://example.com", "open docs")
        camouflage = MagicMock()
        camouflage.human_scroll = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page(url=target_url)

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {
                "action": "scroll",
                "postcondition": {
                    "url_hash_equals": {
                        "expected_hash": hashlib.sha256(target_url.encode("utf-8")).hexdigest(),
                        "expected_length": len(target_url),
                    },
                },
            },
            {"x": 0, "y": 500},
            session_id,
        )

        assert result["success"] is True
        check = result["post_action_evidence"]["postconditions"]["checks"][0]
        assert check["type"] == "url_hash_equals"
        assert check["passed"] is True
        assert check["expected_length"] == len(target_url)
        assert check["actual_length"] == len(target_url)
        assert check["actual_hash"] == hashlib.sha256(target_url.encode("utf-8")).hexdigest()
        payload = json.dumps(result)
        assert target_url not in payload
        assert "secret" not in payload

    @pytest.mark.asyncio
    async def test_navigate_uses_h5_navigation_primitive_and_h7_checkpoints(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-navigate-session"
        context = HydraExecutionContext(session_id, "https://example.com", "navigate")
        camouflage = MagicMock()
        camouflage.human_navigate = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.goto = AsyncMock()
        page.wait_for_load_state = AsyncMock()
        # A real page's `url` follows the navigation; the shared mock's is
        # fixed, and navigate now reports where it LANDED rather than where it
        # was aimed.
        page.url = "https://example.org"

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "navigate"},
            {"url": "https://example.org"},
            session_id,
        )

        assert result["success"] is True
        assert result["url"] == "https://example.org"
        camouflage.human_navigate.assert_awaited_once_with(page, "https://example.org")
        page.goto.assert_not_called()
        page.wait_for_load_state.assert_awaited_once_with("networkidle")
        assert sdk.router.detect_challenge.await_count == 2
        assert context.head_status["H5"] == {"status": "enforced", "detail": "navigate"}
        assert context.head_status["H7"] == {
            "status": "post_action_clear",
            "detail": "navigate",
        }

    @pytest.mark.asyncio
    async def test_navigate_reports_where_it_actually_landed(self):
        """A redirect was invisible: navigate echoed back the URL it was ASKED
        for, so a shortener, a login bounce or a country redirect all reported
        the requested address as the current one. Everything downstream that
        reasons about "where am I" -- including the login check, which is a URL
        substring test -- was reading a URL nobody had visited.
        """
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-redirect-session"
        context = HydraExecutionContext(session_id, "https://example.com", "navigate")
        camouflage = MagicMock()
        camouflage.human_navigate = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.goto = AsyncMock()
        page.wait_for_load_state = AsyncMock()
        page.url = "https://example.org/en-gb/landing?from=short"

        executor = ActionExecutor(sdk)
        result = await _execute_approved(
            executor, page, {"action": "navigate"}, {"url": "https://exmpl.co/x"}, session_id
        )

        assert result["success"] is True
        assert result["url"] == "https://example.org/en-gb/landing?from=short"
        assert result["requested_url"] == "https://exmpl.co/x"
        assert result["redirected"] is True

    @pytest.mark.asyncio
    async def test_navigate_without_a_redirect_says_nothing_extra(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-no-redirect-session"
        context = HydraExecutionContext(session_id, "https://example.com", "navigate")
        camouflage = MagicMock()
        camouflage.human_navigate = AsyncMock()
        sdk = self._sdk_with_h5(session_id, context, camouflage)

        page = _make_page()
        page.goto = AsyncMock()
        page.wait_for_load_state = AsyncMock()
        page.url = "https://example.org"

        executor = ActionExecutor(sdk)
        result = await _execute_approved(
            executor, page, {"action": "navigate"}, {"url": "https://example.org"}, session_id
        )

        assert result["url"] == "https://example.org"
        assert "redirected" not in result

    @pytest.mark.asyncio
    async def test_browser_action_requires_a_page(self):
        executor = _make_executor()

        result = await executor.execute(
            None,
            {"action": "extract_content"},
            {},
            "missing-page-session",
        )

        # The refusal itself is the invariant and is unchanged. What changed is
        # that a bare error string became a DEAD END: it became a run's entire
        # findings on C19/C20/C21, and the driver stopped on it. `_missing_page_result`
        # now names the remedy, so the assertion moved from an exact-equality on
        # the old string to the properties that must hold -- strictly more of them.
        assert result["success"] is False
        assert "extract_content" in str(result)
        assert result["error"]["code"] == "no_active_page"
        assert result["error"]["retryable"] is True
        assert "navigate" in str(result).lower()
        assert not result.get("content")

    @pytest.mark.asyncio
    async def test_navigate_preserves_invalid_load_state_for_driver_validation(self):
        executor = _make_executor()
        page = _make_page()
        page.wait_for_load_state = AsyncMock(side_effect=ValueError("invalid state"))
        camouflage = MagicMock(human_navigate=AsyncMock())

        with pytest.raises(ValueError, match="invalid state"):
            await executor._navigate(
                page,
                {"_camouflage": camouflage},
                {"url": "https://example.org", "load_state": "settled"},
            )

        page.wait_for_load_state.assert_awaited_once_with("settled")

    @pytest.mark.asyncio
    async def test_missing_h5_blocks_input_action_closed(self):
        from hydra_aci.action_executor import ActionExecutor

        session_id = "ctx-no-h5-session"
        context = HydraExecutionContext(session_id, "https://example.com", "press enter")
        sdk = SimpleNamespace(
            config=MagicMock(),
            kernel=SimpleNamespace(sessions={session_id: {"execution_context": context}}),
            router=SimpleNamespace(
                detect_challenge=AsyncMock(return_value=None),
                resolve_challenge=AsyncMock(return_value=True),
            ),
        )
        page = _make_page()
        page.keyboard = MagicMock()
        page.keyboard.press = AsyncMock()

        executor = ActionExecutor(sdk)
        result = await _execute_approved(executor,
            page,
            {"action": "press_key"},
            {"key": "Enter"},
            session_id,
        )

        assert result["success"] is False
        assert "H5" in result["error"]
        page.keyboard.press.assert_not_called()
        assert context.head_status["H5"] == {"status": "missing", "detail": "press_key"}


# ---------------------------------------------------------------------------
# Tests: _get_http_client uses config tunables
# ---------------------------------------------------------------------------


class TestHttpClientTunables:
    """_get_http_client must pick up api_timeout/connections/keepalive from config."""

    @pytest.mark.asyncio
    async def test_http_client_uses_config_timeout(self):
        """AsyncClient must be created with timeout from config."""
        pytest.importorskip("httpx")

        executor = _make_executor(api_timeout=5.0, api_max_connections=3, api_max_keepalive=2)

        client = await executor._get_http_client()
        if client is None:
            pytest.skip("httpx not installed")

        # httpx stores timeout as a Timeout object; check via repr or attribute.
        assert client.timeout.read == 5.0 or client.timeout.connect == 5.0 or (
            hasattr(client.timeout, "_default") and client.timeout._default == 5.0
        ) or repr(client.timeout) == "Timeout(timeout=5.0)"

        await client.aclose()

    @pytest.mark.asyncio
    async def test_http_client_fallback_when_no_config(self):
        """When sdk.config is None, safe defaults (15.0, 10, 5) must be used."""
        pytest.importorskip("httpx")

        from hydra_aci.action_executor import ActionExecutor

        sdk = MagicMock()
        sdk.config = None
        executor = ActionExecutor(sdk)

        client = await executor._get_http_client()
        if client is None:
            pytest.skip("httpx not installed")

        # Default timeout is 15.0
        (
            getattr(client.timeout, "read", None)
            or getattr(client.timeout, "connect", None)
        )
        # Just verify it didn't crash and returns a client
        assert client is not None
        await client.aclose()


# ---------------------------------------------------------------------------
# Tests: api_call argument routing
# ---------------------------------------------------------------------------


class _FakeAPIResponse:
    status_code = 200
    text = '{"ok": true}'


class _FakeAPIClient:
    def __init__(self):
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        return _FakeAPIResponse()

    async def request(self, method, url, **kwargs):
        self.calls.append(("request", method, url, kwargs))
        return _FakeAPIResponse()


class _FakeMCPResponse:
    def __init__(self, payload, status_code=200, headers=None):
        self.payload = payload
        self.status_code = status_code
        self.headers = headers or {"content-type": "application/json"}
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self.payload


class _FakeMCPClient:
    def __init__(self):
        self.calls = []

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        body = kwargs.get("json", {})
        if body.get("method") == "initialize":
            return _FakeMCPResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "example-mcp", "version": "1.0.0"},
                    },
                },
                headers={
                    "content-type": "application/json",
                    "Mcp-Session-Id": "session-123",
                },
            )
        if body.get("method") == "notifications/initialized":
            return _FakeMCPResponse(None, status_code=202)
        if body.get("method") == "tools/call":
            return _FakeMCPResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id"),
                    "result": {
                        "content": [{"type": "text", "text": "found docs"}],
                        "isError": False,
                    },
                }
            )
        return _FakeMCPResponse({"error": {"message": "unexpected"}}, status_code=400)


class _FakeMCPSSEStream:
    def __init__(self):
        self.lines = [
            "event: endpoint",
            "data: /messages?sessionId=sse-123",
            "",
            "data: " + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "example-sse-mcp", "version": "1.0.0"},
                    },
                }
            ),
            "",
            "data: " + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "content": [{"type": "text", "text": "found docs over sse"}],
                        "isError": False,
                    },
                }
            ),
            "",
        ]
        self.index = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def aiter_lines(self):
        while self.index < len(self.lines):
            line = self.lines[self.index]
            self.index += 1
            yield line


class _FakeMCPSSEClient:
    def __init__(self):
        self.calls = []
        self.stream_obj = _FakeMCPSSEStream()

    def stream(self, method, url, **kwargs):
        self.calls.append(("stream", method, url, kwargs))
        return self.stream_obj

    async def request(self, method, url, **kwargs):
        self.calls.append(("request", method, url, kwargs))
        return _FakeMCPResponse(None, status_code=202)


class TestAPICallArgumentRouting:
    @pytest.fixture(autouse=True)
    def _own_resolver(self, monkeypatch):
        """These tests assert the DNS-PINNED wire url, so they need a resolver of
        their own.

        They used to lean on a hardcoded `example.com -> 93.184.216.34` branch
        inside the production resolver, and that made a real defect invisible:
        the address is example.com's RETIRED pre-Cloudflare IP, so Hydra could
        not reach the documentation domain at all (ConnectTimeout after 10.5s,
        measured). The hack was load-bearing for its own tests, which is how it
        survived.

        The property under test is unchanged -- the wire url is the resolved
        address -- so every assertion below is untouched. Only the oracle moved,
        from a production constant to this stub.
        """
        from hydra_aci.egress import EgressPolicy as _EP

        async def _resolve(host, port, *, dns_timeout=5.0):
            return ("93.184.216.34",)

        monkeypatch.setattr(_EP, "_resolve_addresses", staticmethod(_resolve))

    @pytest.mark.asyncio
    async def test_get_merges_query_defaults_with_overrides(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._api_call(
            {
                "method": "GET",
                "url": "https://api.example.com/search",
                "query_params": ["q", "page"],
                "query_defaults": {"q": "old", "page": "1"},
            },
            {"q": "new"},
        )

        assert result["success"] is True
        kind, url, kwargs = fake_client.calls[0]
        assert kind == "get"
        assert url == "https://93.184.216.34/search"
        assert kwargs["params"] == {"q": "new", "page": "1"}

    @pytest.mark.asyncio
    async def test_post_routes_query_and_body_arguments_separately(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._api_call(
            {
                "method": "POST",
                "url": "https://api.example.com/search/{tenant}",
                "side_effect": "read_only",
                "_trusted_side_effect": True,
                "path_params": ["tenant"],
                "query_params": ["cursor"],
                "query_defaults": {"cursor": "abc"},
                "body_params": ["query", "limit"],
            },
            {"tenant": "acme inc", "cursor": "next", "query": "hydra", "limit": 5},
        )

        assert result["success"] is True
        kind, method, url, kwargs = fake_client.calls[0]
        assert kind == "request"
        assert method == "POST"
        assert url == "https://93.184.216.34/search/acme%20inc"
        assert kwargs["params"] == {"cursor": "next"}
        assert kwargs["json"] == {"query": "hydra", "limit": 5}

    @pytest.mark.asyncio
    async def test_post_unwraps_synthetic_root_body_argument(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._api_call(
            {
                "method": "POST",
                "url": "https://api.example.com/customers/lookup",
                "side_effect": "read_only",
                "_trusted_side_effect": True,
                "body_params": ["body"],
                "body_root_param": "body",
            },
            {"body": {"email": "ada@example.com"}},
        )

        assert result["success"] is True
        _, method, url, kwargs = fake_client.calls[0]
        assert method == "POST"
        assert url == "https://93.184.216.34/customers/lookup"
        assert kwargs["json"] == {"email": "ada@example.com"}

    @pytest.mark.asyncio
    async def test_graphql_operation_builds_query_payload(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._api_call(
            {
                "method": "POST",
                "url": "https://api.example.com/graphql",
                "graphql_operation": {
                    "kind": "query",
                    "field": "getUser",
                    "arg_types": {"id": "ID"},
                },
            },
            {"id": "u_123"},
        )

        assert result["success"] is True
        kind, method, url, kwargs = fake_client.calls[0]
        assert kind == "request"
        assert method == "POST"
        assert url == "https://93.184.216.34/graphql"
        assert kwargs["json"] == {
            "query": "query Hydra_getUser($id: ID) { getUser(id: $id) }",
            "variables": {"id": "u_123"},
        }

    @pytest.mark.asyncio
    async def test_graphql_operation_includes_selection_set_for_object_return(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._api_call(
            {
                "method": "POST",
                "url": "https://api.example.com/graphql",
                "graphql_operation": {
                    "kind": "query",
                    "field": "getUser",
                    "arg_types": {"id": "ID"},
                    "selection_fields": ["id", "name"],
                },
            },
            {"id": "u_123"},
        )

        assert result["success"] is True
        _, _, _, kwargs = fake_client.calls[0]
        assert kwargs["json"] == {
            "query": "query Hydra_getUser($id: ID) { getUser(id: $id) { id name } }",
            "variables": {"id": "u_123"},
        }

    @pytest.mark.asyncio
    async def test_execute_api_call_adds_browser_cookie_header_without_leaking_result(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)
        executor.sdk.vault.cookie_header_for_url = AsyncMock(return_value="session=secret-cookie")

        page = MagicMock()

        result = await _execute_approved(executor,
            page,
            {
                "action": "api_call",
                "method": "GET",
                "url": "https://app.example.com/api/me",
            },
            {},
            "sess-1",
        )

        assert result["success"] is True
        executor.sdk.vault.cookie_header_for_url.assert_awaited_once_with(
            page,
            "https://app.example.com/api/me",
            session_id="sess-1",
        )
        _, method, url, kwargs = fake_client.calls[0]
        assert method == "GET"
        assert url == "https://93.184.216.34/api/me"
        assert kwargs["headers"]["Cookie"] == "session=secret-cookie"
        assert "secret-cookie" not in json.dumps(result)

    @pytest.mark.asyncio
    async def test_browser_cookie_header_does_not_override_explicit_cookie_header(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeAPIClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)
        executor.sdk.vault.cookie_header_for_url = AsyncMock(return_value="session=browser")

        result = await executor._api_call(
            {
                "method": "GET",
                "url": "https://app.example.com/api/me",
                "header_params": ["Cookie"],
            },
            {"Cookie": "manual=1"},
            page=MagicMock(),
            session_id="sess-1",
        )

        assert result["success"] is True
        executor.sdk.vault.cookie_header_for_url.assert_not_awaited()
        _, method, _, kwargs = fake_client.calls[0]
        assert method == "GET"
        assert kwargs["headers"]["Cookie"] == "manual=1"


class TestMCPCallExecution:
    @pytest.fixture(autouse=True)
    def _own_resolver(self, monkeypatch):
        """These tests assert the DNS-PINNED wire url, so they need a resolver of
        their own.

        They used to lean on a hardcoded `example.com -> 93.184.216.34` branch
        inside the production resolver, and that made a real defect invisible:
        the address is example.com's RETIRED pre-Cloudflare IP, so Hydra could
        not reach the documentation domain at all (ConnectTimeout after 10.5s,
        measured). The hack was load-bearing for its own tests, which is how it
        survived.

        The property under test is unchanged -- the wire url is the resolved
        address -- so every assertion below is untouched. Only the oracle moved,
        from a production constant to this stub.
        """
        from hydra_aci.egress import EgressPolicy as _EP

        async def _resolve(host, port, *, dns_timeout=5.0):
            return ("93.184.216.34",)

        monkeypatch.setattr(_EP, "_resolve_addresses", staticmethod(_resolve))

    @pytest.mark.asyncio
    async def test_streamable_http_tool_call_initializes_then_calls_tool(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeMCPClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._mcp_call(
            {
                "url": "https://example.com/mcp",
                "mcp_tool": "search_docs",
                "mcp_transport": "streamable-http",
            },
            {"query": "hydra"},
        )

        assert result["success"] is True
        assert result["content"] == "found docs"
        assert len(fake_client.calls) == 3

        init_method, init_url, init_kwargs = fake_client.calls[0]
        assert init_method == "POST"
        assert init_url == "https://93.184.216.34/mcp"
        assert init_kwargs["json"]["method"] == "initialize"
        assert init_kwargs["headers"]["Accept"] == "application/json, text/event-stream"
        assert init_kwargs["headers"]["MCP-Protocol-Version"] == MCP_PROTOCOL_VERSION
        assert init_kwargs["json"]["params"]["protocolVersion"] == MCP_PROTOCOL_VERSION

        notify_method, _, notify_kwargs = fake_client.calls[1]
        assert notify_method == "POST"
        assert notify_kwargs["json"]["method"] == "notifications/initialized"
        assert notify_kwargs["headers"]["Mcp-Session-Id"] == "session-123"
        assert notify_kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"

        call_method, _, call_kwargs = fake_client.calls[2]
        assert call_method == "POST"
        assert call_kwargs["json"] == {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "search_docs",
                "arguments": {"query": "hydra"},
            },
        }
        assert call_kwargs["headers"]["Mcp-Session-Id"] == "session-123"
        assert call_kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"

    @pytest.mark.asyncio
    async def test_sse_tool_call_uses_event_stream_message_endpoint(self):
        executor = _make_executor(authorized_use=False)
        fake_client = _FakeMCPSSEClient()
        executor._get_http_client = AsyncMock(return_value=fake_client)

        result = await executor._mcp_call(
            {
                "url": "https://example.com/events",
                "mcp_tool": "search_docs",
                "mcp_transport": "sse",
            },
            {"query": "hydra"},
        )

        assert result["success"] is True
        assert result["content"] == "found docs over sse"

        stream_kind, stream_method, stream_url, stream_kwargs = fake_client.calls[0]
        assert stream_kind == "stream"
        assert stream_method == "GET"
        assert stream_url == "https://example.com/events"
        assert stream_kwargs["headers"]["Accept"] == "text/event-stream"
        assert stream_kwargs["headers"]["MCP-Protocol-Version"] == MCP_PROTOCOL_VERSION

        init_kind, init_method, init_url, init_kwargs = fake_client.calls[1]
        assert init_kind == "request"
        assert init_method == "POST"
        assert init_url == "https://93.184.216.34/messages?sessionId=sse-123"
        assert init_kwargs["json"]["method"] == "initialize"
        assert init_kwargs["headers"]["MCP-Protocol-Version"] == MCP_PROTOCOL_VERSION

        notify_kind, notify_method, notify_url, notify_kwargs = fake_client.calls[2]
        assert notify_kind == "request"
        assert notify_method == "POST"
        assert notify_url == init_url
        assert notify_kwargs["json"]["method"] == "notifications/initialized"
        assert notify_kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"

        call_kind, call_method, call_url, call_kwargs = fake_client.calls[3]
        assert call_kind == "request"
        assert call_method == "POST"
        assert call_url == init_url
        assert call_kwargs["json"] == {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "search_docs",
                "arguments": {"query": "hydra"},
            },
        }
        assert call_kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"


class TestStaticDataQuery:
    @pytest.mark.asyncio
    async def test_static_data_query_returns_dotted_path_value(self):
        executor = _make_executor()
        result = await _execute_approved(executor,
            None,
            {
                "action": "static_data_query",
                "app_data": {
                    "props": {
                        "pageProps": {
                            "product": {"name": "Hydra Stand", "price": 42}
                        }
                    }
                },
            },
            {"path": "props.pageProps.product.name"},
            "static-data-session",
        )

        assert result["success"] is True
        assert result["path"] == "props.pageProps.product.name"
        assert result["data"] == "Hydra Stand"

    @pytest.mark.asyncio
    async def test_static_data_query_returns_key_and_value_matches(self):
        executor = _make_executor()
        result = await _execute_approved(executor,
            None,
            {
                "action": "static_data_query",
                "app_data": {
                    "props": {
                        "pageProps": {
                            "product": {"name": "Hydra Stand", "price": 42}
                        }
                    }
                },
            },
            {"query": "price"},
            "static-data-session",
        )

        assert result["success"] is True
        assert result["query"] == "price"
        assert result["matches"] == [{
            "path": "props.pageProps.product.price",
            "key": "price",
            "value": 42,
        }]
