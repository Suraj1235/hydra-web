"""Waiting out a self-clearing check (§14.8, SAF-68): ten polls a second apart, then the person.

Why this is allowed: an unmodified browser loads the page and runs the site's own
script, as any visitor's browser does. Nothing is solved, spoofed or retried
under another identity; a check that needs a person goes to the person.
"""

from __future__ import annotations

import asyncio
import logging

from ..net.egress import HttpEgress
from ..ports import BrowserHost
from ..resolve.walls import detect_wall
from ..schema import IdentityMode, WallKind, origin_of, site_key
from .signin import SignIns

__all__ = ["ChallengeWaiter"]

logger = logging.getLogger("hydra_aci.core.access.challenge")

POLLS, INTERVAL_S = 10, 1.0


class ChallengeWaiter:
    def __init__(self, browser: BrowserHost, egress: HttpEgress, sessions: SignIns, *, polls: int = POLLS,
                 interval_s: float = INTERVAL_S) -> None:
        self.browser, self.egress, self.sessions = browser, egress, sessions
        self.polls, self.interval_s = polls, interval_s

    async def wait_out(self, url: str) -> bool:
        """True once the page shows no check; the cookies that passed it then go with later requests."""

        page = await self.browser.open_page(identity=IdentityMode.AGENT, site=site_key(url))
        try:
            await page.goto(url)
            for attempt in range(self.polls + 1):
                if attempt:
                    await asyncio.sleep(self.interval_s)
                snapshot = await page.snapshot()
                wall = detect_wall(200, {}, visible_text=snapshot.text, html="", url=snapshot.url or url)
                if wall is None or wall.kind is not WallKind.INTERACTIVE_CHECK:
                    cookies = {c["name"]: c["value"] for c in await page.cookies()}
                    self.egress.passed_check(origin_of(url), cookies)
                    self.sessions.checks.setdefault(origin_of(url), {}).update(cookies)  # for a sign-in there
                    return True
            return False
        except Exception as error:  # the person can still pass it
            logger.warning("waiting out the check at %s failed: %s", url, error)
            return False
        finally:
            await page.close()
