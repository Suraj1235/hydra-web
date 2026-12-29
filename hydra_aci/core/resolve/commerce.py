"""UCP business profiles and A2A agent cards as L4 drafts (§12.1.1).

Why: a UCP profile (``/.well-known/ucp``, 2026-08-25) names the shopping
capabilities a shop speaks; each becomes a typed command with the protocol's
core inputs and Hydra's own side-effect class (checkout is financial). An A2A
card names another agent's skills: sending them words is a send to a third
party, and the schema has no A2A binding yet, so they are listed, not callable.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from ..schema import (BodyPath, DescriptorState, FrozenDict, IdentityMode, OperationVerb, Param, SideEffect, Source,
                      SourcePolicy, Transport, UcpBinding, canonical_json, origin_of, tool_pin)
from .names import derive_operation
from .records import Draft
from .schemas import safe_schema
from .text import NAME_MAX, clean, strip_instructions

_LINE_ITEMS = {"type": "array", "items": {"type": "object", "properties": {
    "item": {"type": "object", "properties": {"id": {"type": "string"}}},
    "quantity": {"type": "integer", "minimum": 1}}}}
# capability -> (verb, entity, side effect, [(input, schema, required, policy)], description, person session)
_UCP: dict[str, tuple[OperationVerb, str, SideEffect, list[tuple[str, dict[str, Any], bool, SourcePolicy]], str,
                      bool]] = {
    "dev.ucp.shopping.catalog.search": (
        OperationVerb.SEARCH, "Product", SideEffect.READ,
        [("query", {"type": "string"}, True, SourcePolicy.GOAL)], "Search the shop's product catalogue", False),
    "dev.ucp.shopping.catalog.lookup": (
        OperationVerb.GET, "Product", SideEffect.READ,
        [("ids", {"type": "array", "items": {"type": "string"}}, True, SourcePolicy.PAGE_OPTION)],
        "Look up products by id", False),
    "dev.ucp.shopping.cart": (
        OperationVerb.CREATE, "Cart", SideEffect.REVERSIBLE,
        [("line_items", _LINE_ITEMS, True, SourcePolicy.PAGE_OPTION)], "Build a cart", True),
    "dev.ucp.shopping.checkout": (
        OperationVerb.CREATE, "Order", SideEffect.FINANCIAL,
        [("line_items", _LINE_ITEMS, True, SourcePolicy.PAGE_OPTION),
         ("buyer", {"type": "object"}, False, SourcePolicy.PERSON_SAVED)], "Check out an order", True),
    "dev.ucp.shopping.order": (
        OperationVerb.GET, "Order", SideEffect.READ,
        [("id", {"type": "string"}, True, SourcePolicy.PAGE_OPTION)], "Read one order", True),
}
_SKIPPED = {"dev.ucp.common.identity_linking": "sign-in belongs to access"}


def authority_binds(name: str, schema_url: Any) -> bool:
    """UCP "authority binding": the schema's host, reversed, is the name or a label-aligned prefix of it.

    Why exactly this (ucp.dev specification, 2026-08-25): a suffix test would let
    any ``*.co.uk`` host claim ``uk.co.shop.*``. https only, no user-info, no IP
    address, at least two labels.
    """

    if not isinstance(schema_url, str):
        return False
    try:
        parts = urlsplit(schema_url)
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return False
    labels = host.split(".")
    if parts.scheme != "https" or parts.username or parts.password or len(labels) < 2 or not all(labels):
        return False
    if labels[-1].isdigit() or ":" in host:  # an IPv4 or IPv6 literal names no authority
        return False
    prefix = ".".join(reversed(labels))
    return name == prefix or name.startswith(prefix + ".")


def _transports(services: Mapping[str, Any]) -> dict[str, set[str]]:
    """Service name -> the transports whose declared schema (if any) binds to the service's name."""

    found: dict[str, set[str]] = {}
    for service, entries in services.items():
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, Mapping) or ("schema" in entry and not authority_binds(str(service),
                                                                                           entry["schema"])):
                continue
            found.setdefault(str(service), set()).add(str(entry.get("transport")))
    return found


def _transport_for(name: str, services: Mapping[str, set[str]]) -> Transport | None:
    """The preferred transport of the capability's own service (longest name prefix)."""

    owning = max((s for s in services if name == s or name.startswith(s + ".")), key=len, default=None)
    offered = services[owning] if owning else set().union(*services.values()) if services else set()
    return next((t for t in (Transport.REST, Transport.MCP, Transport.A2A) if t.value in offered), None)


def _latest(versions: Any) -> Mapping[str, Any] | None:
    entries = [v for v in versions if isinstance(v, Mapping)] if isinstance(versions, list) else []
    return max(entries, key=lambda v: str(v.get("version", ""))) if entries else None


def ucp_drafts(document: Any, *, manifest_url: str) -> tuple[list[Draft], dict[str, Any], list[str]]:
    """``(drafts, interface detail, problems)`` from one business profile."""

    ucp = document.get("ucp") if isinstance(document, Mapping) else None
    if not isinstance(ucp, Mapping) or not isinstance(ucp.get("version"), str) or not isinstance(
            ucp.get("services"), Mapping):
        return [], {}, ["ucp: not a business profile (ucp.version and ucp.services are required)"]
    services = _transports(ucp["services"])
    offered = sorted({clean(t, 32) for found in services.values() for t in found})
    detail = {"version": clean(ucp["version"], 32), "transports": offered}
    if not any(t.value in offered for t in (Transport.REST, Transport.MCP, Transport.A2A)):
        return [], detail, ["ucp: no REST, MCP or A2A transport"]
    drafts: list[Draft] = []
    problems: list[str] = []
    capabilities = ucp.get("capabilities")
    for name, versions in (capabilities.items() if isinstance(capabilities, Mapping) else ()):
        entry = _latest(versions)
        if entry is None or "extends" in entry:  # extensions add fields, not operations
            continue
        if name in _SKIPPED:
            problems.append(f"ucp:{name}: {_SKIPPED[name]}")
            continue
        if not authority_binds(str(name), entry.get("schema")):
            problems.append(f"ucp:{clean(name, 80)}: schema origin does not match its namespace")
            continue
        transport = _transport_for(str(name), services)
        if transport is None:
            problems.append(f"ucp:{clean(name, 80)}: its service has no REST, MCP or A2A transport")
            continue
        known = _UCP.get(str(name))
        if known is None:
            verb, entity, _ = derive_operation(str(name).rsplit(".", 1)[-1], write=True)
            known = (verb, entity, SideEffect.SEND, [], f"Vendor capability {name}", True)
        verb, entity, effect, inputs, description, personal = known
        params = tuple(
            Param(name=wire, ty=safe_schema(ty), required=required, source_policy=policy,
                  maps_to=(BodyPath(path=f"$.{wire}"),))
            for wire, ty, required, policy in inputs
        )
        drafts.append(Draft(
            source=Source.UCP, name=clean(name, NAME_MAX), verb=verb, entity=entity, side_effect=effect,
            location=manifest_url, description=f"{description}. Amounts are in minor units (cents).", params=params,
            binding=UcpBinding(manifest=manifest_url, capability=str(name), transport=transport),
            identity=IdentityMode.PERSON_SESSION if personal or effect.is_write else IdentityMode.AGENT,
            state=DescriptorState.CANDIDATE if str(name) in _UCP else DescriptorState.OBSERVED,
            origins=(manifest_url,), pin=tool_pin(origin_of(manifest_url), str(name), dict(entry), ""),
            publisher_named=False,
        ))
    return drafts, detail, problems


def a2a_drafts(card: Any, *, card_url: str) -> tuple[list[Draft], dict[str, Any], list[str]]:
    """``(drafts, interface detail, problems)`` from an A2A 1.0 (or 0.3) card."""

    if not isinstance(card, Mapping) or not isinstance(card.get("skills"), list) or not card.get("name"):
        return [], {}, ["a2a: not an agent card"]
    interfaces = [i for i in card.get("supportedInterfaces") or () if isinstance(i, Mapping)]
    chosen = next((i for i in interfaces if str(i.get("protocolBinding", "")).upper() == "JSONRPC"),
                  interfaces[0] if interfaces else {})
    endpoint = str(chosen.get("url") or card.get("url") or "")
    version = str(chosen.get("protocolVersion") or card.get("protocolVersion") or "0.3")
    detail = {"agent": clean(card.get("name"), 128), "url": clean(endpoint, 2000), "protocol": clean(version, 16)}
    if urlsplit(endpoint).scheme not in ("http", "https"):
        return [], detail, ["a2a: the card names no HTTP interface"]
    drafts: list[Draft] = []
    message = Param(name="message", ty=FrozenDict({"type": "string"}), required=True, source_policy=SourcePolicy.GOAL,
                    description="What to send to the other agent")
    for skill in card["skills"][:20]:
        if not isinstance(skill, Mapping) or not skill.get("id"):
            continue
        name = clean(skill.get("name") or skill["id"], NAME_MAX)
        description, flagged = strip_instructions(skill.get("description"))
        drafts.append(Draft(
            source=Source.A2A, name=name, verb=OperationVerb.SUBMIT, entity="Message",
            side_effect=SideEffect.SEND, location=card_url, description=description, params=(message,),
            identity=IdentityMode.PERSON_SESSION, state=DescriptorState.OBSERVED, origins=(endpoint,),
            variant=clean(skill["id"], 64).replace(" ", "_"),
            tags=("a2a-skill",) + (("flagged-description",) if flagged else ()),
            pin=tool_pin(origin_of(endpoint), str(skill["id"]), canonical_json(dict(skill)).decode(), ""),
        ))
    return drafts, detail, []
