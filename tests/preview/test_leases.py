from __future__ import annotations

import pytest

from hydra_aci.preview.contracts import PreviewState
from hydra_aci.preview.leases import PreviewLeaseManager


def test_preview_lease_token_is_secret_and_session_scoped() -> None:
    manager = PreviewLeaseManager(clock=lambda: 100.0)
    lease = manager.create(
        session_id="session-a",
        run_id="run-a",
        origin="https://shop.example",
        ttl_seconds=60,
    )

    assert lease.lease_id != lease.bearer_token
    assert lease.bearer_token not in repr(lease)
    assert "bearer_token" not in lease.to_public_dict()
    assert manager.verify(lease.lease_id, lease.bearer_token).session_id == "session-a"

    with pytest.raises(PermissionError):
        manager.verify(lease.lease_id, "wrong-token")


def test_preview_lease_expires_and_cannot_be_reopened() -> None:
    now = [10.0]
    manager = PreviewLeaseManager(clock=lambda: now[0])
    lease = manager.create(
        session_id="session-a",
        run_id="run-a",
        origin="https://shop.example",
        ttl_seconds=5,
    )

    now[0] = 16.0
    with pytest.raises(TimeoutError):
        manager.verify(lease.lease_id, lease.bearer_token)
    assert manager.get_public(lease.lease_id)["state"] == PreviewState.EXPIRED.value


def test_preview_lease_has_one_terminal_transition() -> None:
    manager = PreviewLeaseManager(clock=lambda: 100.0)
    lease = manager.create(
        session_id="session-a",
        run_id="run-a",
        origin="https://shop.example",
    )

    completed = manager.complete(lease.lease_id, lease.bearer_token)
    assert completed.state is PreviewState.COMPLETED

    with pytest.raises(RuntimeError):
        manager.cancel(lease.lease_id, lease.bearer_token)


def test_closing_session_revokes_only_that_sessions_leases() -> None:
    manager = PreviewLeaseManager(clock=lambda: 100.0)
    first = manager.create("session-a", "run-a", "https://a.example")
    second = manager.create("session-b", "run-b", "https://b.example")

    assert manager.close_session("session-a") == 1
    with pytest.raises(RuntimeError):
        manager.verify(first.lease_id, first.bearer_token)
    assert manager.verify(second.lease_id, second.bearer_token).session_id == "session-b"
