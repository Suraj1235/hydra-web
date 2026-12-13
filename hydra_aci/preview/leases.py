"""In-memory, short-lived authorization leases for preview sessions."""

from __future__ import annotations

import hmac
import secrets
import threading
import time
import uuid
from dataclasses import replace
from typing import Callable

from .contracts import PreviewLease, PreviewState


class PreviewLeaseManager:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._leases: dict[str, PreviewLease] = {}
        self._lock = threading.RLock()

    def create(
        self,
        session_id: str,
        run_id: str,
        origin: str,
        ttl_seconds: float = 300.0,
    ) -> PreviewLease:
        if not session_id or not run_id or not origin:
            raise ValueError("Preview lease requires session, run, and origin")
        if ttl_seconds <= 0 or ttl_seconds > 3600:
            raise ValueError("Preview lease TTL must be between 0 and 3600 seconds")
        now = self._clock()
        lease = PreviewLease(
            lease_id=uuid.uuid4().hex,
            session_id=session_id,
            run_id=run_id,
            origin=origin,
            bearer_token=secrets.token_urlsafe(32),
            created_at=now,
            expires_at=now + float(ttl_seconds),
        )
        with self._lock:
            self._leases[lease.lease_id] = lease
        return lease

    def verify(self, lease_id: str, bearer_token: str) -> PreviewLease:
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None or not hmac.compare_digest(
                lease.bearer_token.encode("utf-8"),
                str(bearer_token).encode("utf-8"),
            ):
                raise PermissionError("Invalid preview lease")
            if lease.state is PreviewState.EXPIRED or self._clock() >= lease.expires_at:
                expired = replace(lease, state=PreviewState.EXPIRED)
                self._leases[lease_id] = expired
                raise TimeoutError("Preview lease expired")
            if lease.terminal:
                raise RuntimeError("Preview lease is closed")
            return lease

    def mark_active(self, lease_id: str, bearer_token: str) -> PreviewLease:
        lease = self.verify(lease_id, bearer_token)
        if lease.state is PreviewState.ACTIVE:
            return lease
        return self._replace(lease, PreviewState.ACTIVE)

    def complete(self, lease_id: str, bearer_token: str) -> PreviewLease:
        return self._replace(self.verify(lease_id, bearer_token), PreviewState.COMPLETED)

    def cancel(self, lease_id: str, bearer_token: str) -> PreviewLease:
        return self._replace(self.verify(lease_id, bearer_token), PreviewState.CANCELLED)

    def close_session(self, session_id: str) -> int:
        closed = 0
        with self._lock:
            for lease_id, lease in tuple(self._leases.items()):
                if lease.session_id == session_id and not lease.terminal:
                    self._leases[lease_id] = replace(lease, state=PreviewState.CANCELLED)
                    closed += 1
        return closed

    def get_public(self, lease_id: str) -> dict[str, object]:
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise KeyError(lease_id)
            return lease.to_public_dict()

    def authorize_loopback_handoff(self, lease_id: str) -> PreviewLease:
        """Authorize a browser arriving over the server's loopback socket.

        This intentionally has no bearer argument: PreviewServer calls it only
        after validating the loopback bind, Host, path, and Origin. The method
        is never exposed through MCP or a network transport.
        """
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None:
                raise PermissionError("Invalid preview lease")
            if lease.state is PreviewState.EXPIRED or self._clock() >= lease.expires_at:
                self._leases[lease_id] = replace(lease, state=PreviewState.EXPIRED)
                raise TimeoutError("Preview lease expired")
            if lease.terminal:
                raise RuntimeError("Preview lease is closed")
            return lease

    def cancel_for_session(self, lease_id: str, session_id: str) -> PreviewLease:
        """Cancel a lease through its already-authenticated Hydra session."""
        with self._lock:
            lease = self._leases.get(lease_id)
            if lease is None or not hmac.compare_digest(lease.session_id, session_id):
                raise PermissionError("Preview lease does not belong to this session")
            if lease.terminal:
                raise RuntimeError("Preview lease is closed")
            cancelled = replace(lease, state=PreviewState.CANCELLED)
            self._leases[lease_id] = cancelled
            return cancelled

    def _replace(self, lease: PreviewLease, state: PreviewState) -> PreviewLease:
        changed = replace(lease, state=state)
        with self._lock:
            current = self._leases.get(lease.lease_id)
            if current is None or current.terminal:
                raise RuntimeError("Preview lease is closed")
            self._leases[lease.lease_id] = changed
        return changed
