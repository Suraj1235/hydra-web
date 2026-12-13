"""One package version must reach every public protocol identity."""

from __future__ import annotations

from types import SimpleNamespace

from hydra_aci import __version__
from hydra_aci.adapters.mcp import MCPAdapter
from hydra_aci.mcp_engine import RealtimeMCPEngine


def _sdk_stub() -> SimpleNamespace:
    return SimpleNamespace(kernel=SimpleNamespace(sessions={}))


def test_mcp_adapter_uses_the_package_version() -> None:
    result = MCPAdapter(_sdk_stub()).get_server_capabilities()

    assert result["serverInfo"]["version"] == __version__


def test_mcp_engine_resource_uses_the_package_version() -> None:
    engine = RealtimeMCPEngine(sdk=_sdk_stub())

    content = engine._read_resource("hydra://hydra/capabilities")

    assert content is not None
    assert content["server_info"]["version"] == __version__
