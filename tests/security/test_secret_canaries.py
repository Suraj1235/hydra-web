"""Adversarial secret-canary tests for every public diagnostic surface."""

from __future__ import annotations

import io
import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote, quote_plus

import pytest

from hydra_aci.audit.redaction import redact_sensitive, safe_json_dumps
from hydra_aci.action_executor import ActionExecutor
from hydra_aci.egress import EgressPolicy
from hydra_aci.mcp_app_bridge import MCPAppSpec
from hydra_aci.structured_logging import StructuredJsonFormatter, log_structured, redact_secrets


CANARY = "HYDRA-CANARY-x7K9_secret/value+with spaces"


@pytest.mark.parametrize(
    "surface",
    [
        {"password": CANARY, "message": f"request failed with {CANARY}"},
        f"Authorization: Bearer {CANARY}",
        f"https://user:{CANARY}@example.test/path?token={quote_plus(CANARY)}&ok=1",
        ["server", "--api-key", CANARY, f"--token={CANARY}"],
        {"headers": {"X-Api-Key": CANARY}, "stderr": f"token={CANARY}"},
        {"body": json.dumps({"client_secret": CANARY, "nested": {"value": CANARY}})},
        RuntimeError(f"upstream stderr: api_key={CANARY}"),
    ],
)
def test_safe_serializer_removes_raw_and_url_encoded_secret_canaries(surface):
    wire = safe_json_dumps(surface, secret_values={CANARY})

    assert CANARY not in wire
    assert quote(CANARY, safe="") not in wire
    assert quote_plus(CANARY) not in wire
    assert "[REDACTED]" in wire


def test_sensitive_key_values_are_redacted_everywhere_else_in_same_payload():
    payload = {
        "access_token": CANARY,
        "message": f"server rejected {CANARY}",
        "url": f"https://example.test/?session={quote_plus(CANARY)}",
        "diagnostic": {"event": f"retrying {CANARY}"},
    }

    wire = json.dumps(redact_sensitive(payload))

    assert CANARY not in wire
    assert quote_plus(CANARY) not in wire


def test_mcp_safe_dict_redacts_credentials_embedded_in_args_and_env():
    spec = MCPAppSpec(
        name="fixture",
        command=sys.executable,
        args=["server.py", "--header", f"Authorization: Bearer {CANARY}", f"--token={CANARY}"],
        env={"APP_TOKEN": CANARY, "PUBLIC_URL": f"https://example.test/?api_key={CANARY}"},
        source=f"C:/repo/config-{CANARY}.json",
    )

    wire = json.dumps(spec.to_safe_dict())

    assert CANARY not in wire
    assert "[REDACTED]" in wire


def test_command_arg_secret_is_inferred_without_a_duplicate_env_binding():
    spec = MCPAppSpec(
        name="fixture",
        command=sys.executable,
        args=["server.py", "--api-key", CANARY, "--mode", "readonly"],
        env={"PUBLIC_URL": f"https://example.test/?token={CANARY}"},
    )

    safe_env_wire = json.dumps(spec.safe_env())
    safe_spec_wire = json.dumps(spec.to_safe_dict())

    assert CANARY not in safe_env_wire
    assert CANARY not in safe_spec_wire
    assert "readonly" in safe_spec_wire


def test_redact_secrets_handles_embedded_strings_and_exceptions():
    payload = {
        "secret": CANARY,
        "message": f"failed for {CANARY}",
        "exception": RuntimeError(f"stderr Authorization=Bearer {CANARY}"),
    }

    wire = json.dumps(redact_secrets(payload), default=str)

    assert CANARY not in wire
    assert "[REDACTED]" in wire


def test_structured_formatter_redacts_message_exception_and_event_metadata():
    logger = logging.getLogger("test.secret.canary")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.INFO)
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(StructuredJsonFormatter())
    logger.addHandler(handler)

    try:
        raise RuntimeError(f"upstream stderr token={CANARY}")
    except RuntimeError:
        log_structured(
            logger,
            "error",
            f"request failed for {CANARY}",
            token=CANARY,
            event=f"diagnostic contains {CANARY}",
            exc_info=sys.exc_info(),
        )

    wire = output.getvalue()
    assert CANARY not in wire
    assert "[REDACTED]" in wire


def test_redaction_preserves_benign_token_count_and_short_known_values():
    payload = {
        "token_count": 42,
        "tokenizer": "cl100k_base",
        "status": "ok",
        "message": "bookkeeper finished",
    }

    result = redact_sensitive(payload, secret_values={"ok", "a"})

    assert result == payload


class _RemoteMCPResponse:
    def __init__(self, payload, *, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {"content-type": "application/json"}
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload


class _ArgumentEchoMCPClient:
    is_closed = False

    async def request(self, _method, _url, **kwargs):
        body = kwargs["json"]
        if body.get("method") == "initialize":
            return _RemoteMCPResponse(
                {
                    "jsonrpc": "2.0",
                    "id": body["id"],
                    "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
                }
            )
        if body.get("method") == "notifications/initialized":
            return _RemoteMCPResponse(None, status_code=202)
        secret = body["params"]["arguments"]["password"]
        return _RemoteMCPResponse(
            {
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "content": [{"type": "text", "text": "echo " + secret}],
                    "isError": False,
                },
            }
        )


async def _public_resolver(_host, _port):
    return ["93.184.216.34"]


def _remote_mcp_executor(client):
    sdk = SimpleNamespace(
        config=None,
        egress_policy=EgressPolicy(resolver=_public_resolver),
    )
    executor = ActionExecutor(sdk)
    executor._get_http_client = AsyncMock(return_value=client)
    return executor


@pytest.mark.asyncio
async def test_remote_mcp_output_redacts_sensitive_tool_argument_value():
    executor = _remote_mcp_executor(_ArgumentEchoMCPClient())

    result = await executor._mcp_call(
        {"url": "https://example.com/mcp", "mcp_tool": "echo"},
        {"password": CANARY},
    )

    wire = json.dumps(result)
    assert CANARY not in wire
    assert "[REDACTED]" in wire


@pytest.mark.asyncio
async def test_remote_mcp_transport_error_does_not_surface_exception_text():
    client = SimpleNamespace(
        is_closed=False,
        request=AsyncMock(side_effect=RuntimeError("transport exposed " + CANARY)),
    )
    executor = _remote_mcp_executor(client)

    result = await executor._mcp_call(
        {"url": "https://example.com/mcp", "mcp_tool": "echo"},
        {"password": CANARY},
    )

    assert CANARY not in json.dumps(result)
    assert result["error"]["code"] == "mcp_transport_failed"
