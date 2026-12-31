"""The page runtime (design §14.1-14.6): BrowserHost and Page on Playwright Chromium.

Exports load on first use (PEP 562), so a module of this package that needs no
browser imports without Playwright, and ``hydra_aci.core`` stays usable without
the ``browser`` extra.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .frames import PageGone, PageUnresponsive
    from .host import ChromiumHost
    from .page import HydraPage
    from .settle import close_overlay, is_private_choice
    from .webmcp import PendingSubmit, WebMcpError

_EXPORTS = {
    "ChromiumHost": ".host",
    "HydraPage": ".page",
    "PageGone": ".frames",
    "PageUnresponsive": ".frames",
    "PendingSubmit": ".webmcp",
    "WebMcpError": ".webmcp",
    "close_overlay": ".settle",
    "is_private_choice": ".settle",
}

__all__ = ["ChromiumHost", "HydraPage", "PageGone", "PageUnresponsive", "PendingSubmit", "WebMcpError",
           "close_overlay", "is_private_choice"]


def __getattr__(name: str) -> Any:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module, __name__), name)
