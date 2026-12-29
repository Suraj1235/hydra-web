"""The page runtime (design §14.1-14.6): BrowserHost and Page on Playwright Chromium.

Playwright is imported here, so importing ``hydra_aci.core`` without this
package stays free of the browser stack.
"""

from __future__ import annotations

from .frames import PageGone, PageUnresponsive
from .host import ChromiumHost
from .page import HydraPage
from .settle import close_overlay, is_private_choice
from .webmcp import PendingSubmit, WebMcpError

__all__ = ["ChromiumHost", "HydraPage", "PageGone", "PageUnresponsive", "PendingSubmit", "WebMcpError",
           "close_overlay", "is_private_choice"]
