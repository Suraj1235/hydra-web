"""Pairing outside callers (§20.5.6): one token each, stored hashed, and a grant only the person writes.

Why here: both MCP servers and the ``hydra mcp`` command agree on who a caller
is. A caller's name is what it calls itself and grants nothing; its sites, and
whether it may prepare writes, are what the person typed when pairing it.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import secrets
from collections.abc import Sequence
from datetime import datetime, timezone

from ..api import named_private_destination
from ..net.addresses import AllowList
from ..ports import CallerStore
from ..schema import Caller, Grant, SiteGrant, site_key

__all__ = ["caller_for", "find", "pair", "private_destinations", "register_local", "site_url"]


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def site_url(site: str) -> str:
    """The address to open for a granted site key: plain HTTP only for an address on this machine or network."""

    host = site.rsplit(":", 1)[0] if site.count(":") == 1 else site
    try:
        local = not ipaddress.ip_address(host.strip("[]")).is_global
    except ValueError:
        local = host == "localhost"
    return f"{'http' if local else 'https'}://{site}/"


def private_destinations(grants: Sequence[Grant]) -> AllowList:
    """The loopback or private addresses the person named when pairing; a caller's arguments open nothing."""

    found = [named_private_destination(site_url(g.site)) for grant in grants for g in grant.sites]
    return AllowList(hosts=frozenset().union(*(a.hosts for a in found)),
                     endpoints=frozenset().union(*(a.endpoints for a in found)))


def caller_for(name: str, caller_id: str, sites: Sequence[str], *, writes: bool = False,
               store_access: bool = False) -> tuple[Caller, Grant]:
    keys = dict.fromkeys(site_key(s) for s in sites)
    label = "may prepare writes" if writes else "read-only"
    grant = Grant(sites=tuple(SiteGrant(site=key) for key in keys), may_prepare_writes=writes,
                  may_use_store=store_access, label=label)
    caller = Caller(caller=name, caller_id=caller_id, grant=label, outside=True,
                    paired_at=datetime.now(timezone.utc))
    return caller, grant


async def pair(store: CallerStore, name: str, sites: Sequence[str], *, writes: bool = False,
               store_access: bool = False) -> tuple[Caller, str]:
    """A new caller and its token. The token is returned once and only its hash is kept."""

    token = secrets.token_urlsafe(32)
    caller, grant = caller_for(name, "cal_" + secrets.token_hex(8), sites, writes=writes, store_access=store_access)
    await store.put_caller(caller, grant, token_hash=_hash(token))
    return caller, token


async def register_local(store: CallerStore, name: str, sites: Sequence[str], *, writes: bool = False,
                         store_access: bool = False) -> Caller:
    """The caller on the other end of a stdio server, with the grant the person put on its command line.

    Stored so that ``hydra resume`` in another process applies the same grant. The
    same command line is the same caller; no token can authenticate as it.
    """

    identity = json.dumps([name, sorted({site_key(s) for s in sites}), writes, store_access])
    caller, grant = caller_for(name, "local_" + _hash(identity)[:16], sites, writes=writes,
                               store_access=store_access)
    await store.put_caller(caller, grant, token_hash=_hash(secrets.token_urlsafe(32)))
    return caller


async def find(store: CallerStore, token: str) -> tuple[Caller, Grant] | None:
    return await store.find_caller(_hash(token)) if token else None
