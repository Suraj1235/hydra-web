"""The person at the terminal: the card is printed here; their yes is given where only they can give it (§22.2.2).

Why not a typed yes: a program can drive a terminal (an agent's shell, expect, a
pty), type into it and read what is printed there. So a yes is taken only on the
approval page whose address the person's browser gets (:mod:`.approval_page`),
and a sign-in only in a window on the site itself (:mod:`.signin_window`). The
terminal takes what approves nothing: "no", and the answer to a question.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import TYPE_CHECKING, TextIO

from ..ports import PauseReply
from ..schema import Decision, PauseAnswer, PauseReason, PauseRecord
from .approval_page import PagePerson, open_at_once
from .cards import APPROVALS, card_text

if TYPE_CHECKING:
    from .signin_window import SignInWindow

__all__ = ["APPROVALS", "TerminalPerson", "card_text"]

logger = logging.getLogger("hydra_aci.core.surfaces.terminal")

#: Pauses the person settles on the site itself.
_ON_THE_SITE = frozenset({PauseReason.AUTHENTICATION, PauseReason.HUMAN_CHECK})
_POLL_S = 0.2


class TerminalPerson:
    """:class:`hydra_aci.core.ports.PauseChannel` for the person running ``hydra run`` or ``hydra resume``.

    ``window`` takes their sign-ins; without one (an outside caller's run) none is asked for.
    """

    device = "terminal"

    def __init__(self, *, no_input: bool = False, stdin: TextIO | None = None, out: TextIO | None = None,
                 page: PagePerson | None = None, window: SignInWindow | None = None,
                 own_browser: bool = False) -> None:
        self.no_input = no_input
        self.stdin, self.out = stdin or sys.stdin, out or sys.stderr
        self.page = page or PagePerson(open_at_once, approved_note="Hydra continues in your terminal.")
        self.window = window
        self.own_browser = own_browser  # Hydra works in their running browser: they sign in there, then approve
        self._cards: dict[str, PauseRecord] = {}

    def attended(self) -> bool:
        # The person must see the card (out) and be at the keyboard (stdin).
        return not self.no_input and self.stdin.isatty() and self.out.isatty()

    async def present(self, record: PauseRecord) -> None:
        self._cards[record.id] = record

    async def withdraw(self, pause_id: str) -> None:
        self._cards.pop(pause_id, None)
        await self.page.withdraw(pause_id)

    async def notify(self, message: str) -> None:
        logger.info("%s", message)

    def close(self) -> None:
        self.page.close()

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self._cards.get(pause_id)
        if record is None or not self.attended():
            return None
        card = record.card
        try:
            async with asyncio.timeout(timeout_s or None):
                if card.reason in APPROVALS:
                    return await self._approval(record)
                if card.reason is PauseReason.CLARIFICATION:
                    return await self._question(record)
                if (card.reason in _ON_THE_SITE and card.sign_in_url and self.window is not None
                        and not card.asked_by.outside):
                    return await self._on_the_site(record, self.window)
                if card.reason in _ON_THE_SITE and self.own_browser and not card.asked_by.outside:
                    self._say(f"Do this on {card.site} in your own browser, in a tab of your own (Hydra's tab sends "
                              "nothing you did not approve). Then approve.")
                    return await self._approval(record)
        except TimeoutError:
            return None
        return None

    def _say(self, text: str) -> None:
        print(text, file=self.out, flush=True)

    def _reply(self, record: PauseRecord, decision: Decision, values: dict[str, str] | None = None,
               surface: str = "terminal", note: str | None = None) -> PauseReply:
        return PauseReply(PauseAnswer(decision=decision, values=values, version_seen=record.version,
                                      device=self.device, at=datetime.now(timezone.utc), surface=surface, note=note))

    async def _approval(self, record: PauseRecord) -> PauseReply | None:
        """A yes on the approval page only; a "no" typed here declines."""

        self._say("\n" + card_text(record))
        await self.page.present(record)
        if self.page.where(record.id) is None:
            self._say("Hydra could not open your browser. This terminal cannot approve, because any program that can "
                      "type here could. Nothing was sent. To answer, run this where your browser can open: "
                      f"hydra resume {record.id}")
            return None
        self._say("Approve or decline on the page Hydra opened in your browser. Nothing typed here can approve; "
                  "type no to decline, or no and why to have Hydra show one corrected step.")
        self._drop_typeahead()  # only what is typed after the card was shown counts
        typed = asyncio.ensure_future(self._line()) if self._watchable() else None
        try:
            while True:
                reply = await self.page.wait(record.id, timeout_s=0)
                if reply is not None:
                    return reply
                if typed is None:
                    await asyncio.sleep(_POLL_S)
                    continue
                if not (await asyncio.wait({typed}, timeout=_POLL_S))[0]:
                    continue
                line = typed.result()
                if said := re.match(r"(?i)\s*n(?:o)?(?![a-z])[\s:,.;-]*(.*)", line):
                    return self._reply(record, Decision.DECLINE, note=" ".join(said[1].split())[:500] or None)
                if line:
                    self._say("Only the page in your browser can approve. Type no to decline.")
                typed = asyncio.ensure_future(self._line()) if line else None  # "": the input closed
        finally:
            if typed is not None:
                typed.cancel()

    async def _question(self, record: PauseRecord) -> PauseReply | None:
        self._say("\n" + card_text(record))
        self._drop_typeahead()
        print("Your answer (empty to stop): ", end="", file=self.out, flush=True)
        line = await self._line()
        if not line:  # the input closed
            return None
        text = line.strip()
        return self._reply(record, Decision.VALUE, {"answer": text}) if text else self._reply(record, Decision.DECLINE)

    async def _on_the_site(self, record: PauseRecord, window: SignInWindow) -> PauseReply | None:
        from .signin_window import NoWindow

        card = record.card
        doing = "sign in" if card.reason is PauseReason.AUTHENTICATION else "pass the check"
        self._say("\n" + card_text(record))
        self._say(f"Hydra is opening {card.site} in a browser window: {doing} there. Hydra keeps the session the site "
                  "sets, never what you type. The window closes once you are in; you can also close it.")
        try:
            passed = await window.open(record)
        except NoWindow as why:
            self._say(f"No window can be opened here ({why}). To {doing}, run this on a computer with a screen: "
                      f"hydra resume {record.id}")
            return None
        if not passed:
            self._say(f"{card.site} did not sign you in; nothing was kept.")
            return None
        if not window.persistent:
            self._say("No key store here, so this session lasts for this run only "
                      "(set HYDRA_VAULT_KEY or install keyring to keep it).")
        return self._reply(record, Decision.APPROVE, surface="sign-in window")

    def _watchable(self) -> bool:
        """Whether typing can be read while something else is awaited."""

        try:
            loop, fd = asyncio.get_running_loop(), self.stdin.fileno()
            loop.add_reader(fd, lambda: None)
            loop.remove_reader(fd)
        except (NotImplementedError, OSError, ValueError):  # an event loop that cannot watch a console
            return False
        return True

    def _drop_typeahead(self) -> None:
        if sys.platform == "win32":  # no termios there
            return
        try:
            import termios

            termios.tcflush(self.stdin.fileno(), termios.TCIFLUSH)
        except (ImportError, OSError, ValueError):  # not a POSIX terminal
            pass
        except Exception as error:  # termios.error
            logger.debug("typed-ahead input not dropped: %s", error)

    async def _line(self) -> str:
        """One typed line, cancellable at the timeout; "" when the input closed."""

        loop = asyncio.get_running_loop()
        typed: asyncio.Future[str] = loop.create_future()
        try:
            fd = self.stdin.fileno()

            def ready() -> None:
                if not typed.done():
                    typed.set_result(os.read(fd, 4096).decode("utf-8", "replace"))

            loop.add_reader(fd, ready)
        except (NotImplementedError, OSError, ValueError):  # an event loop that cannot watch a console
            return await asyncio.to_thread(self.stdin.readline)
        try:
            return await typed
        finally:
            loop.remove_reader(fd)
