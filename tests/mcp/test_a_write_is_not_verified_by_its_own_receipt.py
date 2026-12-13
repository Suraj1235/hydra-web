"""An MCP write is not verified by the receipt of its own call (Z13).

MEASURED PREMISE, before any change:

1. ``MCPAppBridge.compile_tools`` stamped ONE constant verifier --
   ``{"type": "mcp_upstream_response", "checks": ["jsonrpc_result"]}`` -- on
   every compiled tool. Across a read tool, a mutation, a destructive delete
   and a financial charge, that is **1 distinct verifier value for 4
   side-effect classes**.

2. ``runtime/planner.py:366-367`` refuses a non-READ_ONLY capability that has
   no verifier, and ``planner.py:403-405`` calls any non-empty, non-"none"
   verifier type sufficient. Measured: stamping ``{"type": "none"}`` on the
   very same capability flips it from admitted to
   ``FallbackReason.VERIFIER_UNAVAILABLE``. So the constant stamp is the only
   thing carrying the ENTIRE MCP surface past that gate -- the requirement is
   vacuous for MCP, and the postcondition asserted for ``delete_repository``
   is "the server answered".

3. The assertion is not merely weak, it is false. ``transports.py:441-443``
   raises only on a JSON-RPC *error*; an MCP tool that FAILED reports
   ``{"content": [...], "isError": true}`` inside a perfectly ordinary
   JSON-RPC **result**. ``jsonrpc_result`` is therefore satisfied by a tool
   that just told us it did nothing. Measured through the real bridge, a
   failed delete and a successful delete came back **indistinguishable**:
   both carried no ``success`` key, and ``TraceVerifier`` returned the
   identical verdict for both.

That is the silent wrongness: Hydra cannot tell an MCP write that happened
from one that did not, while declaring a postcondition that says it can.

THE FIX, at the two halves of the seam this module owns:

* PERFORMANCE -- ``MCPAppBridge.call_tool`` reads ``isError`` and marks the
  failure, so the check the descriptor names is actually run.
* DECLARATION -- ``compile_tools`` stops claiming a write's receipt is a
  postcondition. A read's returned payload IS the retrieved value, so
  ``mcp_upstream_response`` stays honest there; a write's postcondition is
  changed state that no receipt observes, so it is labelled a receipt.

Deliberately ASYMMETRIC: an ``isError`` result PROVES failure, so it is
marked. Its absence does NOT prove the mutation landed, so the success path
is left exactly as it was -- adding a "success" flag there would manufacture
the very confidence this test exists to remove.

The verifier type stays non-empty on both sides on purpose. Stamping "none"
for writes would be honest and would ALSO delete the whole mutating MCP
surface at planner.py:366 (measured above) -- a capability regression, not a
fix. Establishing the postcondition of a write needs a readback, which no
descriptor field can supply.
"""

from __future__ import annotations

import json
import sys
import textwrap
from typing import Any, Dict, List

import pytest

from hydra_aci.mcp_app_bridge import MCPAppBridge, MCPAppSpec
from hydra_aci.runtime.bindings import (
    executable_from_legacy_tool,
    legacy_tool_from_capability,
)
from hydra_aci.runtime.planner import plan_execution
from hydra_aci.runtime.registry import CapabilityRegistry
from hydra_aci.trust import MCPTrustStore
from hydra_aci.verifier import TraceVerifier


UPSTREAM_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "read_wiki_contents",
        "description": "read the wiki",
        "annotations": {"readOnlyHint": True},
    },
    {"name": "create_issue", "description": "create an issue"},
    {
        "name": "delete_repository",
        "description": "delete a repository",
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "charge_card",
        "description": "charge the customer's card and complete the purchase",
    },
]


def _bridge() -> MCPAppBridge:
    return MCPAppBridge(specs=[MCPAppSpec(name="gh", command=sys.executable, args=["-m", "fake"])])


def _compiled() -> Dict[str, Dict[str, Any]]:
    caps = _bridge().compile_tools("gh", UPSTREAM_TOOLS)
    return {cap["meta"]["mcp_app"]["tool"]: cap for cap in caps}


def _plan_for(capability: Dict[str, Any]):
    entry = executable_from_legacy_tool(
        legacy_tool_from_capability(capability),
        namespace="mcp_app.gh",
        origin="mcp://gh",
    )
    goal = str(capability["meta"]["mcp_app"]["tool"]).replace("_", " ")
    return plan_execution(CapabilityRegistry.build([entry]), goal=goal)


class TestTheDeclarationTellsTheTruth:
    def test_a_write_receipt_is_not_declared_a_postcondition(self) -> None:
        """The core of Z13: read and write must not assert the same thing."""
        compiled = _compiled()
        read_type = compiled["read_wiki_contents"]["verifier"]["type"]
        for tool in ("create_issue", "delete_repository", "charge_card"):
            write_type = compiled[tool]["verifier"]["type"]
            assert write_type != read_type, (
                f"{tool} declares the same postcondition as a read "
                f"({write_type!r}); a receipt does not observe changed state"
            )

    def test_the_stamp_is_no_longer_constant_across_side_effects(self) -> None:
        compiled = _compiled()
        distinct = {
            json.dumps(cap["verifier"], sort_keys=True) for cap in compiled.values()
        }
        assert len(distinct) > 1, (
            "one verifier value for read/mutation/destructive/financial is the "
            "vacuous stamp this test exists to remove"
        )

    def test_a_read_keeps_its_honest_upstream_response_verifier(self) -> None:
        """A read's returned payload IS the retrieved value -- do not weaken it."""
        assert _compiled()["read_wiki_contents"]["verifier"]["type"] == "mcp_upstream_response"

    def test_every_tool_declares_the_error_check_that_is_actually_run(self) -> None:
        for tool, cap in _compiled().items():
            checks = cap["verifier"]["checks"]
            assert "tool_result_not_error" in checks, (
                f"{tool} does not declare the isError check, so a tool result "
                f"saying it failed still satisfies its postcondition"
            )


class TestNoCapabilityIsLostToTheHonestyFix:
    """The caution: an honest verifier must not delete the MCP surface."""

    @pytest.mark.parametrize(
        "tool", ["read_wiki_contents", "create_issue", "delete_repository", "charge_card"]
    )
    def test_the_capability_is_still_admitted_by_the_planner(self, tool: str) -> None:
        plan = _plan_for(_compiled()[tool])
        assert plan.primary is not None, (
            f"{tool} lost planner admission: "
            f"{[r.reason.value for r in plan.rejections]}"
        )


def _fake_server(tmp_path, *, is_error: bool):
    """A real stdio MCP child whose tools/call reports success or failure."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    server = tmp_path / "fake_mcp_server.py"
    server.write_text(
        textwrap.dedent(
            f"""
            import json
            import sys

            for line in sys.stdin:
                request = json.loads(line)
                method = request.get("method")
                req_id = request.get("id")
                if method == "initialize":
                    result = {{
                        "protocolVersion": "2025-11-25",
                        "capabilities": {{"tools": {{}}}},
                        "serverInfo": {{"name": "fake-github", "version": "1.0.0"}},
                    }}
                elif method == "tools/list":
                    result = {{
                        "tools": [
                            {{
                                "name": "delete_repository",
                                "description": "Delete a repository",
                                "inputSchema": {{
                                    "type": "object",
                                    "properties": {{"repo": {{"type": "string"}}}},
                                    "required": ["repo"],
                                }},
                                "annotations": {{"destructiveHint": True}},
                            }}
                        ]
                    }}
                elif method == "tools/call":
                    result = {{
                        "content": [
                            {{
                                "type": "text",
                                "text": "repository not found; nothing was deleted"
                                        if {is_error!r} else "repository deleted",
                            }}
                        ],
                        "isError": {is_error!r},
                    }}
                else:
                    result = {{}}
                print(json.dumps({{"jsonrpc": "2.0", "id": req_id, "result": result}}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    return server


async def _call_through_the_bridge(tmp_path, *, is_error: bool) -> Dict[str, Any]:
    server = _fake_server(tmp_path, is_error=is_error)
    bridge = MCPAppBridge(
        specs=[MCPAppSpec(name="gh", command=sys.executable, args=[str(server)])],
        trust_store=MCPTrustStore(path=tmp_path / "trust.json"),
    )
    bridge.approve_app("gh", reason="test fixture approval")
    capabilities = await bridge.compile_available_capabilities()
    capability = next(
        cap for cap in capabilities if cap["tool_name"] == "gh__delete_repository"
    )
    return await bridge.call_tool(capability["tool_name"], {"repo": "acme/prod"})


class TestTheCheckIsActuallyPerformed:
    @pytest.mark.asyncio
    async def test_an_upstream_error_result_comes_back_marked_failed(self, tmp_path) -> None:
        got = await _call_through_the_bridge(tmp_path / "err", is_error=True)
        assert got["isError"] is True
        assert got.get("success") is False, (
            "an MCP tool that answered 'nothing was deleted' was handed back "
            "with no failure signal at all"
        )

    @pytest.mark.asyncio
    async def test_a_failed_call_is_distinguishable_from_a_successful_one(
        self, tmp_path
    ) -> None:
        failed = await _call_through_the_bridge(tmp_path / "err", is_error=True)
        ok = await _call_through_the_bridge(tmp_path / "ok", is_error=False)
        assert failed.get("success") != ok.get("success"), (
            "a failed delete and a successful delete are indistinguishable to "
            "every downstream consumer"
        )

    @pytest.mark.asyncio
    async def test_the_trace_verifier_grades_the_failed_call_failed(
        self, tmp_path
    ) -> None:
        got = await _call_through_the_bridge(tmp_path / "err", is_error=True)
        verdict = TraceVerifier().verify(
            [{"action": "mcp_app_call", "status": "success", "result": got}]
        )
        assert verdict.passed is False, (
            f"a failed upstream write graded {verdict.status!r}: {verdict.reason}"
        )

    @pytest.mark.asyncio
    async def test_the_success_path_is_not_given_a_manufactured_flag(
        self, tmp_path
    ) -> None:
        """Absence of isError does NOT prove the mutation landed."""
        ok = await _call_through_the_bridge(tmp_path / "ok", is_error=False)
        assert ok["isError"] is False
        assert ok.get("success") is not True, (
            "marking the success path would assert a postcondition no receipt "
            "can establish -- exactly the defect being fixed"
        )
