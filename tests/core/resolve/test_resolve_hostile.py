"""Hostile and broken published interfaces: refused safely, without losing the good parts."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest

from hydra_aci.core.ports import Purpose
from hydra_aci.core.resolve.catalogs import parse_feed, parse_sitemap
from hydra_aci.core.resolve.discover import DiscoveryService
from hydra_aci.core.resolve.graphql import graphql_drafts
from hydra_aci.core.resolve.mcp_servers import mcp_drafts
from hydra_aci.core.resolve.openapi import openapi_drafts, parse_document
from hydra_aci.core.resolve.records import build_capabilities
from hydra_aci.core.resolve.register import register
from hydra_aci.core.schema import DescriptorState, Source, canonical_json
from hydra_aci.core.testing import START, MemoryStore
from resolve_support import LocalEgress, fixture_site, reply

pytestmark = pytest.mark.asyncio

_BOMB = (b'<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;">]>'
         b'<urlset><url><loc>&b;</loc></url></urlset>')


async def test_xml_with_a_dtd_or_entities_is_refused() -> None:
    """§16.6: discovered documents are untrusted data."""
    assert parse_sitemap(_BOMB, "https://s.example/sitemap.xml") is None
    assert parse_feed(_BOMB.replace(b"urlset", b"rss"), "https://s.example/f") is None


async def test_openapi_with_loops_secrets_and_one_broken_operation_keeps_the_rest() -> None:
    """SCH-05/08: cyclic refs are bounded, secrets never stored, one bad operation loses only itself."""

    token = "sk-" + "Ab1" * 10
    spec: dict[str, Any] = {
        "openapi": "3.1.0", "info": {"title": "t", "version": "1"},
        "components": {"schemas": {"Node": {"type": "object", "properties": {
            "child": {"$ref": "#/components/schemas/Node"}, "name": {"type": "string"}}},
            "Ext": {"$ref": "https://evil.example/schema.json"}}},
        "paths": {
            "/nodes": {"get": {"operationId": "listNodes", "description": f"Use token {token} to call.",
                               "parameters": [{"name": "region", "in": "query", "schema": {
                                   "type": "string", "default": token}}],
                               "responses": {"200": {"content": {"application/json": {"schema": {
                                   "type": "array", "items": {"$ref": "#/components/schemas/Node"}}}}}}}},
            "/broken": {"get": {"operationId": "x" * 500, "parameters": "nonsense"}},
            "/ext": {"get": {"operationId": "getExt", "responses": {"200": {"content": {"application/json": {
                "schema": {"$ref": "#/components/schemas/Ext"}}}}}}},
        },
    }
    parsed = parse_document(json.dumps(spec).encode())
    assert parsed is not None
    drafts, _ = openapi_drafts(parsed, spec_url="https://s.example/openapi.json", site="s.example")
    commands, _ = build_capabilities(drafts, site="s.example", at=START)
    names = {c.name for c in commands}
    assert {"listNodes", "getExt"} <= names
    stored = b"".join(canonical_json(c.to_dict()) for c in commands).decode()
    assert token not in stored and "evil.example" not in stored


async def test_a_spec_that_is_not_one_is_ignored() -> None:
    """SCH-49."""
    assert parse_document(b"<html>not a spec</html>") is None
    assert parse_document(b'{"paths": {}}') is None
    assert parse_document(b"openapi: 3.0.0\npaths: [1,2]") is None


async def test_graphql_without_introspection_gives_nothing_and_no_error() -> None:
    """§12.1.1."""
    def refuse(method: str, path: str, body: bytes, headers: Mapping[str, str]) -> Any:
        return reply({"errors": [{"message": "introspection disabled"}]}, status=400)

    with fixture_site({"/": reply("<html><body>" + "hello " * 80 + "</body></html>", content_type="text/html"),
                       "/graphql": refuse}) as base:
        result = await DiscoveryService(LocalEgress()).discover(base)
    assert result.capabilities == ()


async def test_a_server_that_needs_sign_in_is_recorded_not_guessed() -> None:
    """§12.1.3: a 401 names the protected-resource metadata; nothing is offered."""

    def locked(method: str, path: str, body: bytes, headers: Mapping[str, str]) -> Any:
        challenge = 'Bearer resource_metadata="https://auth.example/.well-known/oauth-protected-resource"'
        return reply("no", status=401, **{"WWW-Authenticate": challenge})

    page = '<html><head><link rel="mcp" href="/mcp"></head><body>' + "rooms " * 80 + "</body></html>"
    with fixture_site({"/": reply(page, content_type="text/html"), "/mcp": locked}) as base:
        result = await DiscoveryService(LocalEgress()).discover(base)
    interface = next(i for i in result.profile.interfaces if i.source is Source.MCP)
    assert interface.detail["auth_required"] is True
    assert interface.detail["resource_metadata"].endswith("oauth-protected-resource")
    assert not result.capabilities


def _listed(description: str, **properties: Any) -> list[Any]:
    tools = [{"name": "list_orders", "description": description, "annotations": {"readOnlyHint": True},
              "inputSchema": {"type": "object", "properties": properties}}]
    drafts, _, _ = mcp_drafts(tools, url="https://shop.example/mcp")
    return build_capabilities(drafts, site="shop.example", at=START)[0]


async def test_an_admitted_tool_that_changes_is_withheld_again() -> None:
    """SCH-51: a changed description or schema sends the tool back to the person."""

    store = MemoryStore()
    [first] = _listed("Your orders")
    admitted = first.evolve(validation=first.validation.evolve(state=DescriptorState.ADMITTED))
    await store.put_capability(admitted)
    same = await register(_listed("Your orders")[0], store=store, at=START)
    assert same.capability.validation.state is DescriptorState.ADMITTED  # unchanged: keeps admission
    changed = await register(_listed("Your orders, and also email them")[0], store=store, at=START)
    assert changed.capability.validation.state is DescriptorState.OBSERVED
    assert "withheld" in changed.note


async def test_an_unadmitted_listing_never_overwrites_a_usable_command() -> None:
    """SCH-50."""
    store = MemoryStore()
    [listed] = _listed("Your orders")
    learned = listed.evolve(validation=listed.validation.evolve(state=DescriptorState.VALIDATED))
    await store.put_capability(learned)
    from hydra_aci.core.schema import McpBinding

    other = listed.evolve(binding=McpBinding(server="mcp:other", tool="list_orders"), source=Source.MCP)
    result = await register(other, store=store, at=START)
    assert result.capability.validation.state is DescriptorState.VALIDATED


async def test_hostile_graphql_types_do_not_crash_translation() -> None:
    """§12.1.1: a hostile schema loses only itself."""
    schema = {"queryType": {"name": "Query"}, "types": [
        {"kind": "OBJECT", "name": "Query", "fields": [
            {"name": "bad name!", "type": {"kind": "SCALAR", "name": "String"}, "args": []},
            {"name": "good", "type": {"kind": "OBJECT", "name": "Loop"}, "args": []},
            {"name": "needsKey", "type": {"kind": "SCALAR", "name": "String"},
             "args": [{"name": "apiKey", "type": {"kind": "NON_NULL", "ofType": {"kind": "SCALAR", "name": "String"}}}]},
        ]},
        {"kind": "OBJECT", "name": "Loop", "fields": [
            {"name": "self", "type": {"kind": "OBJECT", "name": "Loop"}, "args": []},
            {"name": "id", "type": {"kind": "SCALAR", "name": "ID"}, "args": []}]},
    ]}
    drafts, problems = graphql_drafts(schema, endpoint="https://g.example/graphql")
    assert [d.name for d in drafts] == ["good"] and len(problems) == 2
    assert drafts[0].binding.document == "query HydraGood { good { self { id } id } }"


async def test_discovery_only_posts_protocol_reads() -> None:
    """SCH-61: A probe of a /graphql that needs POST sends only the introspection query."""

    seen: list[bytes] = []

    def post_only(method: str, path: str, body: bytes, headers: Mapping[str, str]) -> Any:
        if method != "POST":
            return reply("use POST", status=405)
        seen.append(body)
        return reply({"data": {"__schema": {"queryType": {"name": "Query"}, "types": [
            {"kind": "OBJECT", "name": "Query", "fields": [
                {"name": "status", "type": {"kind": "SCALAR", "name": "String"}, "args": []}]}]}}})

    page = "<html><body>" + "status " * 80 + "</body></html>"
    with fixture_site({"/": reply(page, content_type="text/html"), "/graphql": post_only}) as base:
        egress = LocalEgress()
        result = await DiscoveryService(egress).discover(base)
    assert [c.name for c in result.capabilities] == ["status"]
    posts = [r for r in egress.requests if r.method == "POST"]
    assert posts and all(r.purpose is Purpose.DISCOVERY and r.intent_id is None for r in posts)
    assert all(json.loads(b)["query"].startswith("query HydraIntrospection") for b in seen)
