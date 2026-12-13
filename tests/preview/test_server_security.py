from __future__ import annotations

import json

import httpx
import pytest
import websockets

from hydra_aci.preview.contracts import PreviewInputEvent
from hydra_aci.preview.leases import PreviewLeaseManager
from hydra_aci.preview.server import PreviewServer


def test_preview_server_rejects_non_loopback_bind() -> None:
    with pytest.raises(ValueError, match="loopback"):
        PreviewServer(host="0.0.0.0")


@pytest.mark.asyncio
async def test_preview_http_requires_lease_token_and_sets_security_headers() -> None:
    manager = PreviewLeaseManager()
    lease = manager.create("session-a", "run-a", "https://shop.example")
    server = PreviewServer(lease_manager=manager)
    await server.start()
    try:
        path = f"/preview/{lease.lease_id}"
        async with httpx.AsyncClient() as client:
            denied = await client.get(server.http_url(path))
            assert denied.status_code == 401

            wrong_host = await client.get(
                server.http_url(path, token=lease.bearer_token),
                headers={"Host": "attacker.example"},
            )
            assert wrong_host.status_code == 403

            allowed = await client.get(server.http_url(path, token=lease.bearer_token))
            assert allowed.status_code == 200
            assert allowed.headers["cache-control"] == "no-store"
            assert allowed.headers["referrer-policy"] == "no-referrer"
            assert "default-src 'none'" in allowed.headers["content-security-policy"]
            assert "shop.example" not in allowed.text
            assert "run-a" not in allowed.text

            handoff = await client.get(server.http_url(f"/handoff/{lease.lease_id}"))
            assert handoff.status_code == 200
            assert "httponly" in handoff.headers["set-cookie"].lower()
            assert lease.bearer_token not in str(handoff.url)
            assert lease.bearer_token not in handoff.text
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_preview_websocket_forwards_bounded_input_without_model_transport() -> None:
    received: list[PreviewInputEvent] = []

    async def handle(_lease, event: PreviewInputEvent) -> None:
        received.append(event)

    manager = PreviewLeaseManager()
    lease = manager.create("session-a", "run-a", "https://shop.example")
    server = PreviewServer(lease_manager=manager, input_handler=handle)
    await server.start()
    try:
        async with websockets.connect(
            server.websocket_url(lease.lease_id, lease.bearer_token),
            origin="null",
        ) as socket:
            hello = json.loads(await socket.recv())
            assert hello == {"type": "ready", "state": "open"}

            await socket.send(
                json.dumps(
                    {
                        "type": "input",
                        "event": {
                            "kind": "pointer",
                            "sequence": 1,
                            "x": 12.5,
                            "y": 20.0,
                            "button": 0,
                        },
                    }
                )
            )
            ack = json.loads(await socket.recv())
            assert ack == {"type": "ack", "sequence": 1}
            assert received[0].kind == "pointer"
            assert received[0].x == 12.5

        with pytest.raises(websockets.exceptions.InvalidStatus) as exc:
            async with websockets.connect(
                server.websocket_url(lease.lease_id, "wrong-token"),
                origin="null",
            ):
                pass
        assert exc.value.response.status_code == 401
    finally:
        await server.stop()


def test_preview_input_rejects_secret_sized_or_invalid_payloads() -> None:
    with pytest.raises(ValueError):
        PreviewInputEvent.from_untrusted(
            {"kind": "keyboard", "sequence": 1, "text": "x" * 4097}
        )
    with pytest.raises(ValueError):
        PreviewInputEvent.from_untrusted(
            {"kind": "pointer", "sequence": 1, "x": -1, "y": 5}
        )
