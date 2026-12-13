"""Regression tests for a live bug hunt against real public sites.

Covers three related robustness bugs found driving Hydra against ordinary
public sites (example.com, httpbin, books.toscrape.com, etc.):

BUG #6 -- a background (fire-and-forget) browser peer-verification check
    could raise ``EgressIndeterminate`` and crash the primary scrape() call
    path on a false-positive CDN/anycast peer mismatch.
BUG #7 -- ``sdk.stop()`` (and per-session teardown) did not reliably
    cancel/join spawned background tasks, leaking them across start()/stop()
    cycles.
BUG #1 -- ``compile()``/``mount()`` discovery (Head 1) had no overall
    wall-clock budget, so a single slow/hanging candidate path (or a
    hanging DNS lookup) could stall the whole call for 75-180s.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hydra_aci.egress import (
    EgressDecision,
    EgressDenied,
    EgressIndeterminate,
    EgressPolicy,
    EgressReason,
)
from hydra_aci.heads.head1_scout import ProtocolScout
from hydra_aci.heads.head5_camouflage import BiometricCamouflage
from hydra_aci.sdk import HydraSDK


async def public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _decision(resolved: tuple[str, ...] = ("93.184.216.34",)) -> EgressDecision:
    return EgressDecision(
        True,
        EgressReason.ALLOWED_PUBLIC,
        "https://example.com/",
        host="example.com",
        resolved_addresses=resolved,
    )


# ---------------------------------------------------------------------------
# BUG #6(b): verify_peer tolerates a differing *public* CDN/anycast edge, but
# still hard-blocks private/loopback/link-local/metadata peers.
# ---------------------------------------------------------------------------


class TestVerifyPeerCdnTolerance:
    def test_matching_peer_is_allowed(self) -> None:
        policy = EgressPolicy(resolver=public_resolver)
        policy.verify_peer(_decision(), "93.184.216.34")  # does not raise

    def test_differing_public_edge_is_tolerated(self) -> None:
        """A CDN/anycast edge legitimately differs from the pre-resolved IP."""
        policy = EgressPolicy(resolver=public_resolver)
        # 1.1.1.1 is a real, public, non-reserved address distinct from the
        # pre-resolved 93.184.216.34 -- must not raise.
        policy.verify_peer(_decision(), "1.1.1.1")

    @pytest.mark.parametrize(
        "peer_ip",
        [
            "127.0.0.1",         # loopback
            "10.0.0.5",          # private
            "169.254.169.254",   # link-local / cloud metadata
            "192.168.1.1",       # private
            "::1",               # loopback (v6)
        ],
    )
    def test_non_public_peer_still_blocked(self, peer_ip: str) -> None:
        policy = EgressPolicy(resolver=public_resolver)
        with pytest.raises(EgressIndeterminate) as exc_info:
            policy.verify_peer(_decision(), peer_ip)
        assert exc_info.value.decision.reason is EgressReason.PEER_MISMATCH

    def test_invalid_peer_address_still_raises(self) -> None:
        policy = EgressPolicy(resolver=public_resolver)
        with pytest.raises(EgressIndeterminate):
            policy.verify_peer(_decision(), "not-an-ip")


# ---------------------------------------------------------------------------
# BUG #6(a): the fire-and-forget background peer-verification task must
# never crash the primary human_navigate()/scrape() call path.
# ---------------------------------------------------------------------------


class TestBackgroundPeerVerificationNeverCrashesPrimaryPath:
    @pytest.mark.asyncio
    async def test_drain_downgrades_background_task_failure_to_a_log(self) -> None:
        camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))
        page = object()
        page_id = id(page)

        async def _boom() -> None:
            raise EgressIndeterminate(
                EgressDecision(
                    False,
                    EgressReason.PEER_MISMATCH,
                    "https://example.com/asset.js",
                    detail="peer mismatch",
                )
            )

        task = asyncio.create_task(_boom())
        camouflage._response_tasks[page_id] = {task}
        camouflage._response_denials[page_id] = []

        # Must not raise -- a background verification failure is downgraded
        # to a log line, never propagated as a crash.
        await camouflage._drain_response_checks(page)

    @pytest.mark.asyncio
    async def test_drain_still_raises_proactive_guard_denials(self) -> None:
        """The pre-request ``guard()`` route block is a real SSRF gate and
        must keep surfacing -- only the passive background check is
        downgraded."""
        camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))
        page = object()
        page_id = id(page)
        denial = EgressDenied(
            EgressDecision(
                False,
                EgressReason.BLOCKED_ADDRESS,
                "http://169.254.169.254/",
                detail="private target blocked before request was sent",
            )
        )
        camouflage._response_denials[page_id] = [denial]

        with pytest.raises(EgressDenied):
            await camouflage._drain_response_checks(page)

    @pytest.mark.asyncio
    async def test_unretrieved_background_exception_is_logged_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Even if nobody ever calls ``_drain_response_checks`` again, the
        scheduling done-callback itself must retrieve/log the exception so it
        never surfaces as an unhandled 'Task exception was never retrieved'
        crash of the whole process."""
        camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))

        class FakePage:
            def __init__(self) -> None:
                self.response_handler = None

            async def route(self, _pattern: str, _handler: object) -> None:
                return None

            def on(self, event: str, handler: object) -> None:
                if event == "response":
                    self.response_handler = handler

        page = FakePage()
        await camouflage._install_egress_guard(page)
        assert page.response_handler is not None

        bad_response = SimpleNamespace(
            url="https://example.com/asset.js",
            server_addr=AsyncMock(return_value={"ipAddress": "127.0.0.1"}),
        )
        with caplog.at_level("WARNING"):
            page.response_handler(bad_response)
            # Let the fire-and-forget task run to completion.
            for _ in range(50):
                await asyncio.sleep(0)

        assert any(
            "background peer-verification check failed" in record.message
            for record in caplog.records
        )

    @pytest.mark.asyncio
    async def test_late_response_after_aclose_is_ignored_without_spawning_task(
        self,
    ) -> None:
        """Patchright may deliver an already-queued response event after H5
        teardown. The stale listener must not recreate work or index a removed
        task bucket."""
        camouflage = BiometricCamouflage(
            egress_policy=EgressPolicy(resolver=public_resolver)
        )

        class FakePage:
            def __init__(self) -> None:
                self.response_handler = None

            async def route(self, _pattern: str, _handler: object) -> None:
                return None

            def on(self, event: str, handler: object) -> None:
                if event == "response":
                    self.response_handler = handler

        page = FakePage()
        await camouflage._install_egress_guard(page)
        assert page.response_handler is not None
        check = AsyncMock()
        camouflage._check_observed_response = check

        await camouflage.aclose()
        page.response_handler(SimpleNamespace(url="https://example.com/late.js"))
        await asyncio.sleep(0)

        check.assert_not_awaited()
        assert camouflage._response_tasks == {}

    @pytest.mark.asyncio
    async def test_full_navigate_flow_survives_a_background_subresource_mismatch(
        self,
    ) -> None:
        """End-to-end: main navigation succeeds, a background subresource
        response later reports a private peer (the kind of thing that used
        to crash scrape() with RuntimeError: execution_failed) -- neither
        navigate call raises."""

        class FakeRoute:
            async def abort(self, _reason: str = "blockedbyclient") -> None:
                return None

            async def continue_(self) -> None:
                return None

        class FakePage:
            def __init__(self) -> None:
                self.response_handler = None
                self.route_handler = None

            async def route(self, _pattern: str, handler: object) -> None:
                self.route_handler = handler

            def on(self, event: str, handler: object) -> None:
                if event == "response":
                    self.response_handler = handler

            async def goto(self, url: str) -> object:
                return SimpleNamespace(
                    url=url,
                    server_addr=AsyncMock(return_value={"ipAddress": "93.184.216.34"}),
                )

        page = FakePage()
        camouflage = BiometricCamouflage(egress_policy=EgressPolicy(resolver=public_resolver))

        await camouflage.human_navigate(page, "https://example.com")

        bad_response = SimpleNamespace(
            url="https://example.com/asset.js",
            server_addr=AsyncMock(return_value={"ipAddress": "127.0.0.1"}),
        )
        page.response_handler(bad_response)
        for _ in range(50):
            await asyncio.sleep(0)

        # The next navigate() drains pending response checks -- must not
        # raise even though the background subresource check failed.
        await camouflage.human_navigate(page, "https://example.com")


# ---------------------------------------------------------------------------
# BUG #7: no background-task leaks across start()/stop() cycles.
# ---------------------------------------------------------------------------


class TestNoTaskLeaksAcrossStopCycles:
    @pytest.mark.asyncio
    async def test_camouflage_aclose_cancels_and_joins_all_pending_tasks(self) -> None:
        camouflage = BiometricCamouflage()
        page_id = 999

        async def _hang() -> None:
            await asyncio.sleep(3600)

        t1 = asyncio.create_task(_hang())
        t2 = asyncio.create_task(_hang())
        camouflage._response_tasks[page_id] = {t1, t2}
        camouflage._response_denials[page_id] = []
        camouflage._guarded_pages.add(page_id)

        await camouflage.aclose()

        assert t1.done() and t2.done()
        assert camouflage._response_tasks == {}
        assert camouflage._response_denials == {}
        assert camouflage._guarded_pages == set()

    @pytest.mark.asyncio
    async def test_sdk_stop_leaves_no_leaked_background_tasks(self) -> None:
        """Simulates a leaky session (an H5 camouflage instance with a still
        -pending background peer-verification task, as would exist after a
        real browser navigation) and asserts that a single ``stop()`` call
        cancels/joins it, closes the enclave, and empties kernel.sessions --
        the exact condition BUG #7 says must hold across repeated
        start()/stop() cycles."""

        class _StubEnclave:
            def __init__(self) -> None:
                self.closed = False

            async def close(self) -> None:
                self.closed = True

        for _ in range(3):
            sdk = HydraSDK()
            await sdk.start()

            camouflage = BiometricCamouflage()

            async def _hang() -> None:
                await asyncio.sleep(3600)

            leaked_task = asyncio.create_task(_hang())
            camouflage._response_tasks[12345] = {leaked_task}

            enclave = _StubEnclave()
            session_id = "leaky-session"
            sdk.kernel.sessions[session_id] = {
                "session_id": session_id,
                "camouflage": camouflage,
                "enclave": enclave,
                "state": "init",
            }

            assert not leaked_task.done()

            await sdk.stop()

            assert leaked_task.cancelled() or leaked_task.done()
            assert enclave.closed is True
            assert session_id not in sdk.kernel.sessions

    @pytest.mark.asyncio
    async def test_repeated_start_stop_cycles_leave_no_pending_tasks(self) -> None:
        """A bare start()/stop() cycle (no sessions at all) must not
        accumulate any pending task across repeated cycles -- this is the
        baseline the compile()+scrape()+crawl()-across-3-URLs scenario
        depends on."""
        baseline = {t for t in asyncio.all_tasks() if not t.done()}

        for _ in range(5):
            sdk = HydraSDK()
            await sdk.start()
            await sdk.stop()

        surviving = {
            t
            for t in asyncio.all_tasks()
            if not t.done() and t not in baseline and t is not asyncio.current_task()
        }
        assert surviving == set()


# ---------------------------------------------------------------------------
# BUG #1: DNS resolution and Head-1 discovery are wall-clock bounded.
# ---------------------------------------------------------------------------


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

    @pytest.mark.asyncio
    async def test_scout_discovery_has_a_wall_clock_budget(self) -> None:
        class HangingOneCandidatePolicy(EgressPolicy):
            def __init__(self) -> None:
                super().__init__(resolver=public_resolver)

            async def fetch(self, method: str, url: str, **_kwargs: object) -> object:
                await self.require(url)
                if url.rstrip("/").endswith("/robots.txt"):
                    # Simulate a candidate that never responds.
                    await asyncio.sleep(3600)
                return SimpleNamespace(status_code=404, headers={}, body=b"", url=url)

        scout = ProtocolScout(egress_policy=HangingOneCandidatePolicy())
        scout.discovery_budget_seconds = 2.0
        # Deliberately huge per-candidate timeout -- only the overall
        # wall-clock budget should be what saves us here.
        scout.request_timeout = 100.0

        start = time.monotonic()
        results = await asyncio.wait_for(scout.scout("https://example.com"), timeout=10.0)
        elapsed = time.monotonic() - start

        assert elapsed < 5.0
        assert isinstance(results, dict)
        # Coverage on the fast candidates was not sacrificed -- most probes
        # completed before the budget cut discovery off.
        assert len(results.get("probes", {})) >= 1
        reports = results.get("discovery_reports", [])
        assert any(r.get("source") == "discovery_budget" for r in reports)

    @pytest.mark.asyncio
    async def test_root_advertised_spec_is_found_even_if_all_common_paths_hang(
        self,
    ) -> None:
        """BUG: Phase 1 (the ~30-path common_paths sweep) used to run fully
        serialized ahead of Phase 2/3 (root Link-header + root-advertised spec
        fetch). On a slow site, Phase 1 alone could consume the whole
        discovery_budget_seconds, so the root-advertised OpenAPI spec --
        the highest-value structured surface -- was never fetched and the
        mount fell back to a browser even though a real API was advertised.

        Regression: Phase 1 must run in the background (not block Phase 2/3),
        so a root that quickly advertises a spec via a Link header is still
        discovered within budget even when every common_path candidate
        (including /robots.txt) hangs forever.
        """
        openapi_spec = json.dumps(
            {
                "openapi": "3.0.0",
                "info": {"title": "Widgets API", "version": "1.0.0"},
                "paths": {
                    "/widgets": {
                        "get": {
                            "operationId": "listWidgets",
                            "responses": {"200": {"description": "ok"}},
                        }
                    }
                },
            }
        ).encode("utf-8")

        base = "https://example.com"
        spec_path = "/discovered/openapi.json"  # deliberately NOT in common_paths

        class RootAdvertisedSpecPolicy(EgressPolicy):
            def __init__(self) -> None:
                super().__init__(resolver=public_resolver)

            async def fetch(self, method: str, url: str, **_kwargs: object) -> object:
                await self.require(url)
                path = url[len(base):] or "/"
                if path == "/":
                    # Root responds instantly and advertises the spec via
                    # an RFC 8631 Link header.
                    return SimpleNamespace(
                        status_code=200,
                        headers={
                            "Link": f'<{base}{spec_path}>; rel="describedby"'
                        },
                        body=b"<html></html>",
                        url=url,
                    )
                if path == spec_path:
                    return SimpleNamespace(
                        status_code=200, headers={}, body=openapi_spec, url=url
                    )
                # Every common_path candidate (including /robots.txt) hangs
                # forever -- simulates a slow/unresponsive site.
                await asyncio.sleep(3600)
                return SimpleNamespace(status_code=404, headers={}, body=b"", url=url)

        scout = ProtocolScout(egress_policy=RootAdvertisedSpecPolicy())
        scout.discovery_budget_seconds = 2.0
        scout.request_timeout = 100.0

        start = time.monotonic()
        results = await asyncio.wait_for(scout.scout(base), timeout=10.0)
        elapsed = time.monotonic() - start

        assert elapsed < 5.0
        # The root-advertised spec must be found even though Phase 1 (the
        # common_paths sweep) never completed within the budget.
        assert results.get("api_found") is True
        assert results.get("api_type") == "openapi"
        reports = results.get("discovery_reports", [])
        assert any(r.get("source") == "discovery_budget" for r in reports)
