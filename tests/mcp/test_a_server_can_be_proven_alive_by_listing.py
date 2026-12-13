"""A server with no zero-argument tool is proven alive by LISTING, not by guessing.

BINDING COUNCIL RULING (O4): probe strictness is *zero-required-args only*
-- "inventing an argument makes verification a side effect" -- **plus a
`resources/list` / `prompts/list` fallback**. Both halves are the ruling. The
restriction alone would simply lose servers.

MEASURED against DeepWiki's REAL catalog (https://mcp.deepwiki.com/mcp):

    ask_question         required=['repoName', 'question']
    read_wiki_contents   required=['repoName']
    read_wiki_structure  required=['repoName']

Every tool demands an argument, so the compliant probe correctly calls NOTHING.
Before the restriction it called
`ask_question(repoName='modelcontextprotocol/servers', question='model context
protocol')` -- values it invented. Without the listing fallback a real, healthy,
publicly reachable server would be recorded as unprovable.

`resources/list` and `prompts/list` take no arguments, are read-only by
definition, and are part of the same MCP protocol the client already speaks --
so they prove the server is alive and answering without the probe choosing any
input at all. That is exactly the property the ruling was protecting.
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from hydra_aci.mcp_client.transports import StdioTransport, StreamableHttpTransport


class _FakeRequest:
    """Records the JSON-RPC methods a transport asks for."""

    def __init__(self, payloads: Dict[str, Any]) -> None:
        self.payloads = payloads
        self.calls: List[str] = []

    async def __call__(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(method)
        return self.payloads.get(method, {})


def _wire(transport_cls, payloads):
    transport = transport_cls.__new__(transport_cls)
    fake = _FakeRequest(payloads)
    transport._request = fake  # type: ignore[attr-defined]
    transport._require_started = lambda: None  # type: ignore[attr-defined]
    return transport, fake


@pytest.mark.asyncio
@pytest.mark.parametrize("transport_cls", [StdioTransport, StreamableHttpTransport])
class TestTheClientCanList:
    async def test_it_lists_resources(self, transport_cls) -> None:
        transport, fake = _wire(
            transport_cls, {"resources/list": {"resources": [{"uri": "file:///a"}]}}
        )
        got = await transport.list_resources()
        assert got == [{"uri": "file:///a"}]
        assert fake.calls == ["resources/list"]

    async def test_it_lists_prompts(self, transport_cls) -> None:
        transport, fake = _wire(
            transport_cls, {"prompts/list": {"prompts": [{"name": "summarize"}]}}
        )
        got = await transport.list_prompts()
        assert got == [{"name": "summarize"}]
        assert fake.calls == ["prompts/list"]

    async def test_a_server_with_none_answers_empty(self, transport_cls) -> None:
        transport, _fake = _wire(transport_cls, {})
        assert await transport.list_resources() == []
        assert await transport.list_prompts() == []

    async def test_a_malformed_payload_does_not_crash(self, transport_cls) -> None:
        transport, _fake = _wire(
            transport_cls, {"resources/list": {"resources": ["nonsense", None]}}
        )
        assert await transport.list_resources() == []

    async def test_listing_sends_no_arguments(self, transport_cls) -> None:
        """The whole point: the probe chooses no input at all."""
        seen: Dict[str, Any] = {}

        async def _request(method: str, params: Dict[str, Any]) -> Dict[str, Any]:
            seen[method] = params
            return {}

        transport = transport_cls.__new__(transport_cls)
        transport._request = _request  # type: ignore[attr-defined]
        transport._require_started = lambda: None  # type: ignore[attr-defined]
        await transport.list_resources()
        await transport.list_prompts()
        assert seen == {"resources/list": {}, "prompts/list": {}}
