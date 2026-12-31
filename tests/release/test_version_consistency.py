"""One package version must reach every public protocol identity."""

from __future__ import annotations

from hydra_aci import __version__
from hydra_aci.core.surfaces.mcp_server import build_server


def test_the_mcp_server_uses_the_package_version() -> None:
    server = build_server(object(), lambda ctx: None)  # type: ignore[arg-type]

    assert server.create_initialization_options().server_version == __version__
