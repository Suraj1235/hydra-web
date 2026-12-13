"""Persistent connection pooling for upstream MCP apps.

This is the seam that kills the process-per-call anti-pattern in
``hydra_aci.mcp_app_bridge.MCPAppClient`` (today, every ``list_tools()`` and
every ``call_tool()`` spawns a fresh subprocess and re-runs the ``initialize``
handshake -- see ``MCPAppClient._process`` / ``_MCPProcessContext``).
``ConnectionPool`` replaces that with one supervised, long-lived
:class:`~hydra_aci.mcp_client.transports.Transport` per
``(trust identity, auth scope)``, reused across ``initialize`` and every
subsequent ``list_tools``/``call_tool``.

``hydra_aci.mcp_app_bridge`` does not construct or depend on this class yet
(that wiring is a later wave) -- this module is self-contained and exercised
directly by ``tests/test_mcp_pool.py`` in the meantime.

SECURITY (non-negotiable, must not be weakened by pooling):

* A connection is keyed by ``(decision.subject.identity_id, auth_scope)``,
  never by app name alone -- if the approved artifact identity changes, that
  is a *different* key, so a stale process can never silently serve a call
  under a new identity.
* Trust identity is re-validated at **connect** time (before the first
  process/session for a key is created -- mirroring the existing pre-launch
  check in ``hydra_aci.mcp_app_bridge._MCPProcessContext.__aenter__``) *and*
  again on **every** ``get()`` (a cheap ``identity_id`` recompute-and-compare
  against the live ``MCPAppSpec``, so a pooled connection whose approved
  identity has drifted since it was created is torn down and denied, never
  silently reused). No call may ever run against a connection whose approved
  identity has drifted.
* Child process/session environment is constructed exclusively via
  ``hydra_aci.mcp_app_bridge.build_child_environment(spec, decision)`` --
  the safe-OS-env allowlist plus the caller's explicitly approved app env
  keys. Never ``os.environ.copy()``, at connect time or on any reconnect.
* A connection found to be dead (process exited, socket closed) is retired
  and replaced by a fresh connect (which re-runs both checks above) rather
  than silently reused or resurrected in place.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Callable, Dict, Tuple

from ..mcp_app_bridge import MCPAppSpec
from ..trust import MCPArtifactVerificationError, MCPTrustDecision
from .transports import Transport, transport_for_spec

#: Default auth scope used when a caller does not need to separate pooled
#: connections for the same trusted identity into multiple scopes.
DEFAULT_AUTH_SCOPE = "default"

PoolKey = Tuple[str, str]


class MCPPoolTrustError(MCPArtifactVerificationError):
    """Raised when a pooled connection's identity has drifted from its decision."""


@dataclass
class PooledConnection:
    """A live transport plus the trust decision it was authorized under.

    Attributes:
        key: The ``(identity_id, auth_scope)`` this connection is filed under.
        spec: The :class:`~hydra_aci.mcp_app_bridge.MCPAppSpec` the connection
            was opened against.
        decision: The :class:`~hydra_aci.trust.MCPTrustDecision` that
            authorized opening this connection.
        transport: The live :class:`~hydra_aci.mcp_client.transports.Transport`.
    """

    key: PoolKey
    spec: MCPAppSpec
    decision: MCPTrustDecision
    transport: Transport
    #: Set once this connection has been retired (explicitly closed by the
    #: pool, e.g. via ``close_all()`` or because it was found dead on
    #: checkout). Never part of equality/repr -- purely internal bookkeeping.
    _closed: bool = field(default=False, repr=False, compare=False)

    async def is_healthy(self) -> bool:
        """Return whether the underlying transport is still usable.

        Checks process liveness / socket state without issuing a wire
        request: a connection this pool has already retired is never
        healthy, and otherwise defers to the transport's own (optional)
        ``is_healthy`` hook if it exposes one, else assumes it is alive.
        """

        if self._closed:
            return False
        checker = getattr(self.transport, "is_healthy", None)
        if callable(checker):
            result = checker()
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        return True


#: Signature every transport constructor/factory must satisfy. Defaults to
#: :func:`~hydra_aci.mcp_client.transports.transport_for_spec`; tests inject a
#: fake spawner here so pool semantics (spawn/initialize-once, drift denial,
#: dead-connection replacement) can be verified without a real subprocess or
#: without depending on the Wave 1 transport implementation.
TransportFactory = Callable[..., Transport]


class ConnectionPool:
    """Supervises one persistent :class:`Transport` per ``(identity, scope)``.

    One process/session is spawned and ``initialize()``-d the first time a
    given ``(identity_id, auth_scope)`` is requested; every subsequent
    ``get()`` for that same key returns the same live connection instead of
    spawning again, until it is found dead or explicitly closed.
    """

    def __init__(
        self,
        *,
        timeout: float = 8.0,
        transport_factory: TransportFactory = transport_for_spec,
    ) -> None:
        self.timeout = timeout
        self._transport_factory = transport_factory
        self._connections: Dict[PoolKey, PooledConnection] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def key_for(decision: MCPTrustDecision, *, auth_scope: str = DEFAULT_AUTH_SCOPE) -> PoolKey:
        """Compute the pool key for a trust decision and auth scope."""

        return (decision.subject.identity_id, auth_scope)

    async def get(
        self,
        spec: MCPAppSpec,
        decision: MCPTrustDecision,
        *,
        auth_scope: str = DEFAULT_AUTH_SCOPE,
    ) -> PooledConnection:
        """Return a live, trust-revalidated connection for ``spec``/``decision``.

        1. Recompute ``spec.trust_subject().identity_id`` and compare it to
           ``decision.subject.identity_id``; raise :class:`MCPPoolTrustError`
           on drift -- before touching the pool or spawning anything --
           exactly like the existing pre-launch check in
           ``hydra_aci.mcp_app_bridge._MCPProcessContext.__aenter__``.
        2. If a connection already exists for
           ``key_for(decision, auth_scope=auth_scope)`` and
           ``await connection.is_healthy()``, return it unchanged (no new
           process, no repeated ``initialize``).
        3. Otherwise (no connection, or the existing one is dead) retire any
           dead connection, connect a fresh
           :class:`~hydra_aci.mcp_client.transports.Transport`, call
           ``initialize()`` on it exactly once, file it under that key, and
           return it.
        """

        live_identity = spec.trust_subject().identity_id
        if live_identity != decision.subject.identity_id:
            raise MCPPoolTrustError(
                f"trusted MCP app {spec.name!r} artifact changed before pool connect"
            )

        key = self.key_for(decision, auth_scope=auth_scope)

        async with self._lock:
            existing = self._connections.get(key)
            if existing is not None:
                if await existing.is_healthy():
                    return existing
                await self._retire(existing)

            transport = self._transport_factory(spec, decision, timeout=self.timeout)
            await transport.initialize()
            connection = PooledConnection(key=key, spec=spec, decision=decision, transport=transport)
            self._connections[key] = connection
            return connection

    async def _retire(self, connection: PooledConnection) -> None:
        """Mark ``connection`` dead, close its transport, and drop it from the pool."""

        connection._closed = True
        self._connections.pop(connection.key, None)
        try:
            await connection.transport.close()
        except Exception:
            pass

    async def close_all(self) -> None:
        """Close every pooled connection and clear the pool.

        Calls ``close()`` on every live transport (killing stdio child
        processes, closing HTTP/SSE sessions) even if individual closes
        raise, and marks each connection retired so a caller still holding a
        reference sees ``is_healthy() is False`` afterward.
        """

        async with self._lock:
            connections = list(self._connections.values())
            self._connections.clear()
            for connection in connections:
                connection._closed = True
                try:
                    await connection.transport.close()
                except Exception:
                    pass

    def __len__(self) -> int:
        return len(self._connections)
