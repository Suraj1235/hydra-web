"""A DNS lookup that hangs cannot hang an egress decision."""

from __future__ import annotations

import asyncio
import time

import pytest

from hydra_aci.core.netpolicy import EgressPolicy, EgressReason


class TestDiscoveryAndDnsAreBounded:
    @pytest.mark.asyncio
    async def test_dns_resolution_never_hangs_indefinitely(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _hanging_getaddrinfo(*_args: object, **_kwargs: object) -> object:
            await asyncio.sleep(3600)

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "getaddrinfo", _hanging_getaddrinfo)

        policy = EgressPolicy()  # real resolver (not example.com's shortcut)
        start = time.monotonic()
        decision = await asyncio.wait_for(
            policy.evaluate("https://definitely-not-example.invalid/"), timeout=8.0
        )
        elapsed = time.monotonic() - start

        assert elapsed < 8.0
        assert decision.allowed is False
        assert decision.reason is EgressReason.DNS_FAILURE
