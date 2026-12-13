"""O4 -- the registry is a DEFAULT source, and it is not on the constructor.

Shipped at 58f6284, ``discover_mcp_servers`` could reach the official MCP
registry -- but only when a human exported ``HYDRA_MCP_DISCOVER_REGISTRY=1``.
The feature built to end manual configuration was itself manually configured,
and MEASURED on the development machine the local sources it fell back to
reach 6 servers here and **0** on a clean machine:

    LOCAL-ONLY real machine: servers=6
    LOCAL-ONLY clean machine: servers=0
    REGISTRY (clean machine): servers=123 in 12.7s

The implementer's reason for the gate was sound -- ``HydraSDK.__init__`` is
synchronous and must never block on a third party -- so the fix is not to
delete the gate but to move the round-trip onto the async lifecycle that
already owns ``_cleanup_task``: scheduled off the constructor, awaited
bounded, cancelled by ``stop()``.

The second half is the NUMBER. ``max_per_source=25`` truncated the registry at
25 of 123. That cap's stated rationale -- "a single config file naming more
than this is either generated or hostile" -- never applied to the registry,
whose whole job is to name servers. The bound that does apply is the global
``max_total``, and it is defensible by measurement rather than by choice:

    specs   capabilities   compile_available_capabilities_report()
       25              0   0.06-0.07s
       60              0   0.63-0.68s
       80              0   1.00-1.13s
      123              0   1.11-1.37s

``capabilities`` is **zero at every count**: a registry-discovered server has
no trust decision, so it contributes nothing to the Head-4 4000-token budget
and cannot dilute the page's own controls. The cost of a larger catalog is
therefore mount-path compile latency alone, and that curve knees between 60
and 80.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from hydra_aci.mcp_discovery import (
    DEFAULT_MAX_SERVERS_TOTAL,
    REGISTRY_URL,
    DiscoveryBudget,
    discover_mcp_servers,
    discover_registry_servers,
)


def _registry_page(count: int, *, cursor: str | None = None) -> dict:
    return {
        "servers": [
            {
                "server": {
                    "name": f"io.github.example/server-{i:03d}",
                    "version": "1.0.0",
                    "remotes": [
                        {"type": "streamable-http", "url": f"https://mcp.example.com/{i:03d}"}
                    ],
                },
                "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}},
            }
            for i in range(count)
        ],
        "metadata": ({"nextCursor": cursor} if cursor else {"count": count}),
    }


# --------------------------------------------------------------------------
# The registry source, alone, on the async path
# --------------------------------------------------------------------------


def test_registry_only_sweep_exists_and_carries_registry_provenance():
    report = discover_registry_servers(registry_fetch=lambda url, timeout: _registry_page(3))

    assert report.sources_scanned == ["registry"]
    assert len(report.servers) == 3
    for item in report.servers:
        assert item.source == "registry"
        assert item.origin == REGISTRY_URL


def test_registry_only_sweep_skips_names_the_local_sources_already_won():
    """First-source-wins must survive being split across two phases."""
    report = discover_registry_servers(
        known_names=["io.github.example/server-001"],
        registry_fetch=lambda url, timeout: _registry_page(3),
    )

    names = {item.spec.name for item in report.servers}
    assert "io.github.example/server-001" not in names
    assert names == {"io.github.example/server-000", "io.github.example/server-002"}


def test_registry_only_sweep_counts_known_names_against_max_total():
    budget = DiscoveryBudget(max_per_source=1000, max_total=5, wall_clock_s=30.0)
    report = discover_registry_servers(
        known_names=["local-a", "local-b", "local-c"],
        budget=budget,
        registry_fetch=lambda url, timeout: _registry_page(50),
    )

    assert len(report.servers) == 2, "known local servers must consume the global bound"
    assert report.truncated


def test_registry_outage_is_a_drop_and_never_raises():
    def boom(url, timeout):
        raise OSError("registry unreachable")

    report = discover_registry_servers(registry_fetch=boom)

    assert report.servers == []
    assert any(drop.source == "registry" for drop in report.drops)


def test_registry_only_sweep_respects_the_wall_clock():
    budget = DiscoveryBudget(max_per_source=10, max_total=10, wall_clock_s=0.0)

    def never_called(url, timeout):  # pragma: no cover - must not run
        raise AssertionError("wall clock was already spent")

    report = discover_registry_servers(budget=budget, registry_fetch=never_called)

    assert report.servers == []
    assert any("wall_clock" in note for note in report.truncated)


# --------------------------------------------------------------------------
# The NUMBER: the registry is bounded by max_total, not by max_per_source
# --------------------------------------------------------------------------


def test_registry_is_bounded_by_max_total_not_the_config_file_cap(tmp_path):
    """25 was a config-file heuristic. The registry's bound is the global one."""
    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: _registry_page(200),
    )

    assert len(report.servers) == DEFAULT_MAX_SERVERS_TOTAL, (
        "the registry was truncated at the per-config-file cap"
    )


def test_local_sources_still_get_their_slots_before_the_registry(tmp_path):
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {f"ws{i}": {"command": "node"} for i in range(4)}}),
        encoding="utf-8",
    )

    report = discover_mcp_servers(
        cwd=tmp_path,
        home=tmp_path / "home",
        use_registry=True,
        registry_fetch=lambda url, timeout: _registry_page(200),
    )

    assert len(report.servers) == DEFAULT_MAX_SERVERS_TOTAL
    workspace = [i for i in report.servers if i.source == "workspace_config"]
    assert len(workspace) == 4, "the registry crowded out a local config file"


def test_a_config_file_is_still_capped_at_max_per_source(tmp_path):
    """Widening the registry must not widen what one config file may inject."""
    servers = {f"s{i}": {"command": "node"} for i in range(80)}
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    report = discover_mcp_servers(cwd=tmp_path, home=tmp_path / "home", use_registry=False)

    assert len(report.servers) == 25
    assert any("max_per_source" in note for note in report.truncated)


# --------------------------------------------------------------------------
# The SDK: on by default, off the synchronous constructor
# --------------------------------------------------------------------------


@pytest.fixture
def _no_registry_env(monkeypatch):
    monkeypatch.delenv("HYDRA_MCP_DISCOVER_REGISTRY", raising=False)
    return None


def _install_fake_registry(monkeypatch, *, delay: float = 0.0, names=("reg.example/alpha",)):
    """Replace the registry sweep the SDK calls; record how it was called."""
    calls: list[dict] = []

    def fake(*, known_names=(), budget=None, registry_fetch=None):
        calls.append({"known_names": tuple(known_names), "budget": budget})
        if delay:
            time.sleep(delay)
        page = {
            "servers": [
                {
                    "server": {
                        "name": name,
                        "version": "1.0.0",
                        "remotes": [
                            {"type": "streamable-http", "url": f"https://mcp.example.com/{name}"}
                        ],
                    },
                    "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": True}},
                }
                for name in names
            ],
            "metadata": {"count": len(names)},
        }
        return discover_registry_servers(
            known_names=known_names,
            budget=budget,
            registry_fetch=lambda url, timeout: page,
        )

    import hydra_aci.sdk as sdk_module

    monkeypatch.setattr(sdk_module, "discover_registry_servers", fake)
    return calls


class _NetworkTouched(BaseException):
    """Deliberately a BaseException.

    ``_scan_registry`` catches ``Exception`` on purpose -- a third party must
    never take discovery down -- so an ``AssertionError`` tripwire there would
    be swallowed and the test would pass against the very code it is meant to
    catch. (It did, once, before this class existed.)
    """


def _forbid_the_network(monkeypatch):
    """Trip on the real HTTP seam, whichever code path reaches it.

    A wall-clock assertion here would measure machine load -- a bare
    ``HydraSDK()`` has been observed taking 0.3s to 5s on this box under
    concurrent agents. Guarding the seam itself is deterministic.
    """
    import hydra_aci.mcp_discovery as md

    def forbidden(url, timeout):  # pragma: no cover - the raise IS the test
        raise _NetworkTouched(f"a registry round-trip was made synchronously: {url}")

    monkeypatch.setattr(md, "_fetch_registry_page", forbidden)


def test_construction_never_performs_the_registry_round_trip(monkeypatch):
    """Even with the registry explicitly enabled, __init__ must not touch it."""
    monkeypatch.setenv("HYDRA_MCP_DISCOVER_REGISTRY", "1")
    _forbid_the_network(monkeypatch)
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()

    assert calls == [], "the registry was swept on the synchronous constructor"
    assert sdk._mcp_registry_task is None
    assert sdk._mcp_registry_report is None


def test_a_bare_sdk_reaches_the_registry_with_no_env_var_set(_no_registry_env, monkeypatch):
    """No human sets anything. The servers arrive anyway."""
    _install_fake_registry(monkeypatch, names=("reg.example/alpha", "reg.example/beta"))

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        try:
            report = await sdk.mcp_registry_ready(timeout=10.0)
            return report, dict(sdk.mcp_app_bridge.specs), sdk.mcp_discovery
        finally:
            await sdk.stop()

    report, specs, discovery = asyncio.run(main())

    assert report is not None
    assert {"reg.example/alpha", "reg.example/beta"} <= set(specs)
    assert "registry" in discovery.sources_scanned
    assert discovery.provenance_of("reg.example/alpha") == REGISTRY_URL


def test_mcp_registry_ready_is_idempotent(_no_registry_env, monkeypatch):
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        try:
            await sdk.mcp_registry_ready(timeout=10.0)
            await sdk.mcp_registry_ready(timeout=10.0)
            await sdk.mcp_registry_ready(timeout=10.0)
            return len(sdk.mcp_app_bridge.specs)
        finally:
            await sdk.stop()

    count = asyncio.run(main())

    assert len(calls) == 1, "the registry was swept more than once"
    assert count >= 1


def test_the_env_var_can_still_turn_the_registry_OFF(monkeypatch):
    monkeypatch.setenv("HYDRA_MCP_DISCOVER_REGISTRY", "0")
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        try:
            return await sdk.mcp_registry_ready(timeout=10.0)
        finally:
            await sdk.stop()

    report = asyncio.run(main())

    assert report is None
    assert calls == []


def test_a_slow_registry_never_blocks_the_caller_past_its_timeout(_no_registry_env, monkeypatch):
    _install_fake_registry(monkeypatch, delay=3.0)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        try:
            started = time.monotonic()
            report = await sdk.mcp_registry_ready(timeout=0.25)
            return time.monotonic() - started, report
        finally:
            await sdk.stop()

    elapsed, report = asyncio.run(main())

    assert elapsed < 5.0, f"the caller waited {elapsed:.2f}s on a slow registry"
    assert report is None


def test_a_registry_that_raises_never_takes_the_sdk_down(_no_registry_env, monkeypatch):
    import hydra_aci.sdk as sdk_module

    def boom(**kwargs):
        raise OSError("no route to host")

    monkeypatch.setattr(sdk_module, "discover_registry_servers", boom)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        # Seed a local server so "the locals survive" is a real assertion and
        # not vacuously true on a machine that happens to have no config.
        sdk.mcp_app_bridge.specs["local-survivor"] = _stub_spec("local-survivor")
        before = dict(sdk.mcp_app_bridge.specs)
        await sdk.start()
        try:
            report = await sdk.mcp_registry_ready(timeout=10.0)
            return report, before, dict(sdk.mcp_app_bridge.specs)
        finally:
            await sdk.stop()

    report, before, after = asyncio.run(main())

    assert report is None
    assert after == before, "a registry outage changed the local server set"
    assert "local-survivor" in after


def test_stop_leaves_no_registry_task_running(_no_registry_env, monkeypatch):
    _install_fake_registry(monkeypatch, delay=3.0)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        await sdk.stop()
        task = sdk._mcp_registry_task
        return task is None or task.done()

    assert asyncio.run(main()) is True


def test_the_worker_thread_is_itself_wall_clock_bounded(_no_registry_env, monkeypatch):
    """``to_thread`` work is not cancellable, so its OWN bound is load-bearing."""
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        try:
            await sdk.mcp_registry_ready(timeout=10.0)
        finally:
            await sdk.stop()

    asyncio.run(main())

    assert len(calls) == 1
    budget = calls[0]["budget"]
    assert isinstance(budget, DiscoveryBudget)
    assert 0 < budget.wall_clock_s < 60
    assert 0 < budget.max_total <= DEFAULT_MAX_SERVERS_TOTAL


def test_the_registry_sweep_is_told_which_names_are_already_taken(_no_registry_env, monkeypatch):
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        sdk.mcp_app_bridge.specs["already-here"] = sdk.mcp_app_bridge.specs.get(
            "already-here"
        ) or _stub_spec("already-here")
        await sdk.start()
        try:
            await sdk.mcp_registry_ready(timeout=10.0)
        finally:
            await sdk.stop()

    asyncio.run(main())

    assert "already-here" in calls[0]["known_names"]


def _stub_spec(name: str):
    from hydra_aci.mcp_app_bridge import MCPAppSpec

    return MCPAppSpec(name=name, command="node", server_type="stdio", source="test")


def test_registry_discovery_does_not_run_without_a_loop(_no_registry_env, monkeypatch):
    """A synchronous consumer that never awaits anything pays nothing."""
    _forbid_the_network(monkeypatch)
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    sdk = HydraSDK()

    assert calls == []
    assert sdk._mcp_registry_task is None


def test_constructing_an_sdk_inside_a_loop_still_sweeps_nothing(_no_registry_env, monkeypatch):
    """Constructing an SDK is not an intent to use the web.

    This repo's unit suite builds thousands of ``HydraSDK()`` instances inside
    a running loop. Scheduling on the constructor would fire a real registry
    request for every one of them.
    """
    calls = _install_fake_registry(monkeypatch)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await asyncio.sleep(0)
        task = sdk._mcp_registry_task
        await sdk.stop()
        return task

    task = asyncio.run(main())

    assert task is None
    assert calls == []


def test_run_schedules_the_sweep_without_awaiting_it(_no_registry_env, monkeypatch):
    """``run()`` must not need a separate ``start()`` to discover servers."""
    calls = _install_fake_registry(monkeypatch, delay=8.0)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()

        async def _stub(*args, **kwargs):
            return {"ok": True}

        monkeypatch.setattr(sdk.orchestrator, "run", _stub)
        started = time.monotonic()
        await sdk.run("find an mcp server", max_steps=1)
        elapsed = time.monotonic() - started
        scheduled = sdk._mcp_registry_task is not None
        await sdk.stop()
        return elapsed, scheduled

    elapsed, scheduled = asyncio.run(main())

    assert scheduled, "run() never scheduled the registry sweep"
    # The injected sweep sleeps 8s; anything under half of that proves the
    # entry point scheduled rather than awaited, without racing machine load.
    assert elapsed < 4.0, f"run() BLOCKED {elapsed:.2f}s on the registry"
    assert len(calls) == 1


def test_mount_does_not_put_network_io_on_the_latency_sensitive_path(
    _no_registry_env, monkeypatch
):
    """mount() must NOT schedule the sweep.

    A registry-discovered server has no trust decision, so it contributes ZERO
    capabilities to this mount at any catalog size (measured: 0 at 25/60/80/123
    specs). Scheduling here would add concurrent network I/O to the SDK's most
    latency-sensitive path and buy the mount nothing. ``run()`` calls mount()
    underneath, so an agent run still has the sweep in flight.
    """
    calls = _install_fake_registry(monkeypatch, delay=8.0)

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()

        async def _stub(*args, **kwargs):
            return {"ok": True}

        monkeypatch.setattr(sdk.orchestrator, "mount", _stub)
        await sdk.mount("https://example.com")
        scheduled = sdk._mcp_registry_task is not None
        await sdk.stop()
        return scheduled

    scheduled = asyncio.run(main())

    assert scheduled is False, "mount() scheduled a network sweep it cannot use"
    assert calls == []


def test_discovery_never_widens_what_may_run_unapproved(_no_registry_env, monkeypatch):
    """Registry servers are candidates, not trusted apps."""
    _install_fake_registry(monkeypatch, names=("reg.example/alpha",))

    from hydra_aci.sdk import HydraSDK

    async def main():
        sdk = HydraSDK()
        await sdk.start()
        try:
            await sdk.mcp_registry_ready(timeout=10.0)
            report = await sdk.mcp_app_bridge.compile_available_capabilities_report()
            return [c for c in report.capabilities if "reg.example" in str(c)], [
                f.code for f in report.failures if f.app_name == "reg.example/alpha"
            ]
        finally:
            await sdk.stop()

    capabilities, codes = asyncio.run(main())

    assert capabilities == []
    assert codes == ["trust_required"]


def test_env_var_is_read_at_use_not_frozen_at_import(monkeypatch):
    """An operator flipping the switch must not have to restart the process."""
    from hydra_aci.sdk import _mcp_registry_enabled

    monkeypatch.setenv("HYDRA_MCP_DISCOVER_REGISTRY", "0")
    assert _mcp_registry_enabled() is False
    monkeypatch.setenv("HYDRA_MCP_DISCOVER_REGISTRY", "1")
    assert _mcp_registry_enabled() is True
    monkeypatch.delenv("HYDRA_MCP_DISCOVER_REGISTRY", raising=False)
    assert _mcp_registry_enabled() is True, "the registry is a DEFAULT source"


@pytest.mark.parametrize("junk", ["", "   ", "maybe", "yes", "1", "true", "on"])
def test_anything_that_is_not_an_explicit_off_leaves_the_registry_on(monkeypatch, junk):
    """A typo in the opt-out must not silently blind a fresh machine."""
    monkeypatch.setenv("HYDRA_MCP_DISCOVER_REGISTRY", junk)
    from hydra_aci.sdk import _mcp_registry_enabled

    assert _mcp_registry_enabled() is True
