"""Top-level Hydra command line interface.

This package replaces the historical flat ``hydra_aci/cli.py`` module.
``main`` is re-exported here so ``from hydra_aci.cli import main`` and the
``hydra = hydra_aci.cli:main`` console-script entry point both keep working
unchanged.
"""

from __future__ import annotations

from .commands import main

__all__ = ["main"]
