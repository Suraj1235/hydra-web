"""Hydra's own tab in the person's running Chrome or Edge, over its debugging connection (§16.8.3).

Why: the person's own browser already holds their sign-ins. Only person-session
pages go there, and only when the person turned it on where they start Hydra.
Their other tabs are never routed, navigated or closed, and nothing of their
session is read out or stored.

There is no pinning proxy and no launch flag here, so the tab itself is closed
up: every request passes the same commit gate and an address check, windows the
gate could not see are refused by a sandbox header the browser enforces, and the
channels that bypass request interception are removed from the tab. No user
agent, header or fingerprint the site sees is changed.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from ..net.addresses import is_loopback_host

__all__ = ["SANDBOX_HEADERS", "TAB_JS", "TabSessions", "debugging_endpoint", "leave_dialog"]

# No "allow-popups": a popup's first request would leave before any check could be put on it.
SANDBOX_HEADERS = {"content-security-policy": (
    "sandbox allow-same-origin allow-scripts allow-forms allow-modals allow-downloads allow-pointer-lock "
    "allow-orientation-lock allow-presentation allow-top-navigation allow-storage-access-by-user-activation")}

TAB_JS = """
(() => {
  for (const name of ['SharedWorker', 'RTCPeerConnection', 'webkitRTCPeerConnection', 'WebSocketStream',
                      'WebTransport']) { try { delete window[name]; } catch {} }
  try {  // a service worker's requests are not the tab's: it is told nothing and registers nothing
    ServiceWorker.prototype.postMessage = function () {};
    ServiceWorkerContainer.prototype.register = () => Promise.reject(new Error('not in this tab'));
  } catch {}
  // A beacon or keepalive request outlives the page, past request interception: not from this tab.
  navigator.sendBeacon = () => false;
  const send = window.fetch;
  window.fetch = (input, init) => send(input instanceof Request && input.keepalive
    ? new Request(input, { keepalive: false }) : input, init && init.keepalive ? { ...init, keepalive: false } : init);
  const here = event => {  // a link or form aimed at a new window works in this tab instead
    const el = event.target && event.target.closest && event.target.closest('a[href], area[href], form');
    if (el) el.setAttribute('target', '_self');
    if (event.submitter) event.submitter.removeAttribute('formtarget');
  };
  addEventListener('click', here, true);
  addEventListener('submit', here, true);
})();
"""


class TabSessions:
    """What net/'s guard and the response rewriter take as a browser, narrowed to one tab."""

    def __init__(self, context: Any, page: Any) -> None:
        self._context, self._page = context, page

    async def new_browser_cdp_session(self) -> Any:
        return await self._context.new_cdp_session(self._page)


def debugging_endpoint(url: str) -> str:
    """``url`` if it names a debugging port on this machine; it gives full control of the browser."""

    parts = urlsplit(url)
    if parts.scheme not in ("http", "ws") or not is_loopback_host(parts.hostname or ""):
        raise ValueError("your browser's debugging address must be on this machine, like http://127.0.0.1:9222")
    return url


def leave_dialog(dialog: Any) -> None:
    """A dialog in one of the person's own tabs stays for them: Playwright would otherwise dismiss it."""
