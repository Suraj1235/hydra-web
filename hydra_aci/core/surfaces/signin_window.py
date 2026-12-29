"""Hydra's own browser, shown to the person, for the sign-in or the check a wall asks for (§16.3).

Why a window on the site itself: "the person signs in, never Hydra on its own; in
Hydra's own engine the person types the password" (§16.3). The site's page takes
it, so passwords, codes and second factors go to the site alone; Hydra reads only
the cookies the site leaves and keeps them in the vault for that origin. A
program at the person's terminal cannot type into the window. The window is
finished when the site lets the person in (it asked, stopped asking, set a cookie
and answers), or when the person closes it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import httpx
from pydantic import SecretStr

from ..access.signin import SignIns
from ..net import CONTEXT_OPTIONS, AddressGuard, AllowList, PinningProxy, launch_options
from ..schema import PauseReason, PauseRecord, origin_of
from .signin import PasswordManager

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page, Response

__all__ = ["NoWindow", "SignInWindow"]

logger = logging.getLogger("hydra_aci.core.surfaces.signin_window")

#: What the page still asks for: a password, a one-time code, or nothing.
_ASKS = """() => document.querySelector('input[type=password]') ? 'password' : document.querySelector(
    'input[autocomplete=one-time-code], input[name=otp i], input[name=code i]') ? 'code' : ''"""
_POLL_S = 0.3
_SETTLED = 4  # polls without a form before the window is taken as done


class NoWindow(RuntimeError):
    """No window can be shown here: no screen, or no browser installed."""


class SignInWindow:
    """``person`` is for tests: it acts in the window as the person would."""

    def __init__(self, sessions: SignIns, *, allow: AllowList | None = None, start_url: str | None = None,
                 headless: bool = False, person: Callable[[Page], Awaitable[None]] | None = None) -> None:
        self.sessions = sessions
        self.allow = allow or AllowList()
        self.headless = headless
        self.person = person
        self.start_url = start_url
        self._site = PasswordManager({}, sessions, allow=self.allow, start_url=start_url)  # finds the form

    @property
    def persistent(self) -> bool:
        return self.sessions.vault.persistent

    async def open(self, record: PauseRecord) -> bool:
        """The person's turn on the site; True when it left them signed in (and Hydra kept that)."""

        url = str(record.card.sign_in_url)
        if not self._site.may_sign_in(origin_of(url)):
            return False
        screen = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        if not self.headless and sys.platform.startswith("linux") and not screen:
            raise NoWindow("no screen")
        try:
            from playwright.async_api import Error as PlaywrightError
            from playwright.async_api import async_playwright
        except ImportError:
            raise NoWindow("playwright is not installed") from None
        try:
            start = await self._site.form_page(url)
        except (httpx.HTTPError, ValueError) as error:  # the person finds it from the page that asked
            logger.info("no sign-in page found at %s: %s", record.card.site, type(error).__name__)
            start = url
        async with PinningProxy(AddressGuard(self.allow)) as proxy, async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(headless=self.headless, **launch_options(proxy.url))
            except PlaywrightError as error:
                raise NoWindow(f"the browser did not start ({type(error).__name__})") from None
            try:
                return await self._turn(browser, url, start, record.card.reason)
            except PlaywrightError as error:  # the type only: a message could repeat what was typed
                logger.warning("the sign-in window failed: %s", type(error).__name__)
                return False
            finally:
                await browser.close()

    async def _turn(self, browser: Browser, url: str, start: str, reason: PauseReason) -> bool:
        origin = origin_of(url)
        context = await browser.new_context(**CONTEXT_OPTIONS)
        seeded = {**self.sessions.checks.get(origin, {}), **self._site.session_cookies(origin)}  # the person's own
        await context.add_cookies([{"name": name, "value": value, "url": origin + "/"}
                                   for name, value in seeded.items()])
        page = await context.new_page()
        status = [200]  # the site's last answer to the window's own address

        def answered(response: Response) -> None:
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                status[0] = response.status

        page.on("response", answered)
        await page.goto(start)
        before = await self._cookies(context, url)
        passed, signed_in = await self._done(context, page, url, before, reason, status)
        if not passed:
            return False
        cookies = await context.cookies(url)
        if reason is PauseReason.HUMAN_CHECK and not signed_in:  # what a sign-in sets is never shared
            self._site.share_check(origin, dict(await self._cookies(context, url) - before))
        expiries = [c.get("expires", -1) for c in cookies if c.get("expires", -1) > 0]
        self.sessions.keep(origin, SecretStr("; ".join(f"{c.get('name')}={c.get('value')}" for c in cookies)),
                           expires_at=datetime.fromtimestamp(min(expiries), timezone.utc) if expiries else None)
        return True

    @staticmethod
    async def _cookies(context: BrowserContext, url: str) -> set[tuple[str, str]]:
        return {(str(c.get("name")), str(c.get("value"))) for c in await context.cookies(url)}

    async def _done(self, context: BrowserContext, page: Page, url: str, before: set[tuple[str, str]],
                    reason: PauseReason, status: list[int]) -> tuple[bool, bool]:
        """Until the site lets the person in, or they close the window.

        ``(passed, a password was asked for)``. A sign-in is done only after a password was asked,
        so a check in front of it does not end the turn.
        """

        from playwright.async_api import Error as PlaywrightError

        origin = origin_of(url)
        asked, password, settled, last, sent_home = False, False, 0, "unseen", False
        person = asyncio.ensure_future(self.person(page)) if self.person is not None else None
        try:
            while not page.is_closed():
                try:
                    last = str(await page.evaluate(_ASKS))
                except PlaywrightError:  # a page is loading
                    await asyncio.sleep(_POLL_S)
                    continue
                changed = await self._cookies(context, url) - before
                enough = password if reason is PauseReason.AUTHENTICATION else asked
                if last:
                    asked, password, settled = True, password or last == "password", 0
                elif status[0] in (401, 403) and not sent_home:  # passed, but still to sign in: from the home page
                    sent_home, settled = True, 0
                    with contextlib.suppress(PlaywrightError):
                        await page.goto(self.start_url or origin + "/")
                    continue
                elif enough and status[0] < 400 and page.url.startswith(origin + "/") and changed:
                    settled += 1
                    if settled >= _SETTLED:
                        return True, password
                await asyncio.sleep(_POLL_S)
            return last == "" and status[0] < 400 and bool(await self._cookies(context, url) - before), password
        finally:
            if person is not None:
                person.cancel()
                with contextlib.suppress(BaseException):
                    await person
