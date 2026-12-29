"""Hydra's new core (schema 3.0.0): the bridge between a model and the web.

Submodules load on first use, so ``import hydra_aci.core`` pulls in neither the
schema nor any old part; core code never imports head5, ``challenges`` or the
old orchestrator.
"""

from __future__ import annotations

from importlib import import_module
from importlib.util import find_spec
from typing import Any


def __getattr__(name: str) -> Any:
    """Import a core subpackage (``schema``, ``ports``, ``testing`` ...) on first access."""

    if not name.startswith("_") and find_spec(f"{__name__}.{name}") is not None:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
