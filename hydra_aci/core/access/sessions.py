"""One consistent identity per session, and the person's own route slots (§16.8.1 item 1; SAF-65).

A session is one (site, identity) on one host: its browser profile, network route
and window mode stay fixed while it lives. Access never opens a second client
with its cookies and never changes its identity. A different host (the person's
own browser, or a provider the person configured) is a different session with
its own cookies, never a moved one.

The browser reports itself as it is. Headless Chromium says ``HeadlessChrome``,
which many edges refuse; the honest remedy is a window (or a virtual display),
not a rewritten user agent, so access prefers a window when one can be shown.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from ..ports import BrowserHost, Clock, GateDecision, IdSource, OutgoingRequest
from ..schema import IdentityMode

__all__ = ["PersonGate", "Provider", "Session", "SessionBook", "window_available"]


def window_available() -> bool:
    """Whether a browser window can be shown on this machine."""

    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return sys.platform in ("darwin", "win32")


@dataclass(frozen=True)
class Provider:
    """Route 6: a remote browser or network route the person configured, on their own account.

    Its features and terms are the provider's; Hydra drives its ``host`` like
    any other and every result says it was used. None is configured by default.
    """

    name: str
    host: BrowserHost
    sites: tuple[str, ...] = ()  # empty: any site
    holds_person_session: bool = False  # the person signed in on it themselves

    def serves(self, site: str) -> bool:
        return not self.sites or site in self.sites


class PersonGate:
    """Every request passes: for the window the *person* acts in, never for Hydra's acts.

    Why: the default page gate is read-only, so the person could not submit a
    sign-in or a check form. Access hands this page to the person-only surface
    and never calls ``act`` on it. Egress address rules still apply.
    """

    def expect(self, intent_id: str, requests: Sequence[object]) -> None:
        return None

    def check(self, request: OutgoingRequest) -> GateDecision:
        return GateDecision(True, "the person's own window")

    def clear(self, intent_id: str) -> None:
        return None


@dataclass(frozen=True)
class Session:
    id: str
    site: str
    identity: IdentityMode
    host: str  # "hydra", "person" or "provider:<name>"
    headless: bool
    opened_at: datetime


class SessionBook:
    """The live sessions of this process. A binding never changes; it is retired and replaced."""

    def __init__(self, clock: Clock, ids: IdSource) -> None:
        self.clock = clock
        self.ids = ids
        self._live: dict[tuple[str, IdentityMode, str], Session] = {}

    def bind(self, site: str, identity: IdentityMode, host: str, *, headless: bool) -> Session:
        """The live session, whatever mode was asked; else a new one."""

        key = (site, identity, host)
        session = self._live.get(key)
        if session is None:
            session = self._live[key] = Session(self.ids.new_id("session"), site, identity, host, headless,
                                                self.clock.now())
        return session

    def current(self, site: str, identity: IdentityMode, host: str) -> Session | None:
        return self._live.get((site, identity, host))

    def retire(self, site: str, identity: IdentityMode, host: str) -> None:
        self._live.pop((site, identity, host), None)
