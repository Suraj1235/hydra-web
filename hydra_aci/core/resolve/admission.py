"""Admitting a discovered MCP server (§12.1.3): the person decides once, the tools are pinned.

Why here: discovery only lists a server's tools (``observed``, usable for
nothing). Admission records the server and each tool's pin, so a tool that later
changes is withheld until the person sees it again, and makes the tools usable:
all of them, or only the reads. Writes keep their pauses either way.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from ..ports import Clock, CommandStore, ServerStore
from ..schema import AdmittedServer, Capability, DescriptorState, InterfaceRecord, McpBinding, Source, Trust


@dataclass(frozen=True)
class Offer:
    """One unadmitted server and the tools it offers."""

    server: str
    url: str
    name: str
    pins: dict[str, str]
    tools: tuple[Capability, ...]

    def question(self, *, read_only: bool) -> str:
        reads = [c.name for c in self.tools if not c.side_effect.is_write]
        writes = [f"{c.name} ({c.side_effect.value})" for c in self.tools if c.side_effect.is_write]
        lines = [f"{self.name or 'This server'} at {self.url} offers {len(self.tools)} tools."]
        if reads:
            lines.append("Reads: " + ", ".join(reads) + ".")
        if writes:
            lines.append("Writes, each still asked for when used: " + ", ".join(writes) + ".")
        lines.append("Admit its reads only?" if read_only else "Admit it for this task?")
        return " ".join(lines)[:2000]


async def offers(store: ServerStore, interfaces: Sequence[InterfaceRecord],
                 capabilities: Sequence[Capability]) -> list[Offer]:
    """Servers found but not admitted, with the commands discovery made from their tools."""

    found = []
    admitted = {s.id for s in await store.list_servers() if not s.revoked}
    for interface in interfaces:
        server, pins = interface.detail.get("server"), interface.detail.get("pins")
        if interface.source is not Source.MCP or not server or server in admitted or not pins:
            continue
        tools = tuple(c for c in capabilities if isinstance(c.binding, McpBinding) and c.binding.server == server
                      and c.binding.tool in pins and "shadows-admitted-tool" not in c.intent_tags
                      and "flagged-description" not in c.intent_tags)
        if tools:
            found.append(Offer(str(server), interface.location, str(interface.detail.get("name", ""))[:200],
                               {str(k): str(v) for k, v in dict(pins).items()}, tools))
    return found


async def admit(store: CommandStore, servers: ServerStore, offer: Offer, *, owner: str, read_only: bool,
                at: datetime) -> list[Capability]:
    """Pin the server and make its tools usable; returns the now-usable commands."""

    usable = [c for c in offer.tools if not (read_only and c.side_effect.is_write)]
    await servers.put_server(AdmittedServer(
        id=offer.server, artifact=offer.url, transport="streamable-http", owner=owner, tools=offer.pins,
        read_only=read_only, admitted_at=at))
    admitted = []
    for capability in usable:
        updated = capability.evolve(
            trust=Trust.ADMITTED, intent_tags=tuple(t for t in capability.intent_tags if t != "unadmitted"),
            validation=capability.validation.evolve(state=DescriptorState.ADMITTED))
        await store.put_capability(updated)
        admitted.append(updated)
    return admitted


class ServerAdmissions:
    """:class:`hydra_aci.core.spine.interfaces.Admissions` over the store."""

    def __init__(self, store: CommandStore, servers: ServerStore, *, clock: Clock) -> None:
        self.store = store
        self.servers = servers
        self.clock = clock

    async def offers(self, interfaces: Sequence[InterfaceRecord],
                     capabilities: Sequence[Capability]) -> list[Offer]:
        return await offers(self.servers, interfaces, capabilities)

    async def admit(self, offer: Offer, *, owner: str, read_only: bool) -> list[Capability]:
        return await admit(self.store, self.servers, offer, owner=owner, read_only=read_only, at=self.clock.now())
