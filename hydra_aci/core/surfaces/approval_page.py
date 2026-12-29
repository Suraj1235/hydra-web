"""The person's yes or no: an approval page on 127.0.0.1 whose one-time address only their browser gets (§22.3.4).

Why: nothing typed at a terminal or sent by an MCP client can be shown to come
from the person, because a program can drive either. The address goes to the
person's web browser and nowhere else: not into a tool result, and not onto a
terminal, a log or a pipe, where the program at the other end would read it and
approve. This reuses the first Hydra's page (:mod:`hydra_aci.person_approval`),
whose limit holds here too: software with a shell as the same user can do what
the person can.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from ...person_approval import PersonApprovalGate, _open_browser
from ..ports import PauseReply
from ..schema import Decision, PauseAnswer, PauseRecord
from .cards import APPROVALS, card_text

__all__ = ["PagePerson", "open_at_once", "to_browser"]

logger = logging.getLogger("hydra_aci.core.surfaces.approval_page")


class NoBrowser(RuntimeError):
    """The person's browser could not be opened, so the card is not shown anywhere."""


def to_browser(url: str, summary: str) -> str:
    """The person's browser or nothing. At most one window each half minute: a caller cannot flood the person."""

    if not _open_browser(url):
        raise NoBrowser("no browser could be opened")
    return "in your web browser"


def open_at_once(url: str, summary: str) -> str:
    """:func:`to_browser` for the person's own run: each of its cards opens at once."""

    if not _open_browser(url, interval=0.0):
        raise NoBrowser("no browser could be opened")
    return "in your web browser"


class PagePerson:
    """:class:`hydra_aci.core.ports.PauseChannel` over the loopback approval page.

    It shows yes-or-no cards. A question or a sign-in stays for the person's terminal.
    """

    device = "approval-page"

    def __init__(self, deliver: Callable[[str, str], str] | None = None, *, approved_note: str = "") -> None:
        self.gate = PersonApprovalGate(deliver=deliver or to_browser)
        self.approved_note = approved_note
        self._asked: dict[str, tuple[PauseRecord, dict[str, Any]]] = {}
        self._where: dict[str, str] = {}

    def attended(self) -> bool:
        return True

    def where(self, pause_id: str) -> str | None:
        """Where the person was shown the card ("in your web browser"), never its address."""

        return self._where.get(pause_id)

    async def present(self, record: PauseRecord) -> None:
        if record.card.reason not in APPROVALS:
            return
        held = self._asked.get(record.id)
        if held is None:
            expires = time.monotonic() + (record.expires_at - datetime.now(timezone.utc)).total_seconds()
            pending = SimpleNamespace(kind=SimpleNamespace(value=record.card.reason.value),
                                      summary=card_text(record), tool_name=record.card.title, expires_at=expires,
                                      note="Approval covers exactly this call. None of your sign-ins are used."
                                      if record.card.asked_by.outside else "Approval covers exactly this call.",
                                      approved_note=self.approved_note)
            request = {"pending": pending,
                       "tool_meta": {"action": record.card.action or record.card.title},
                       "arguments": {"asked by": record.card.asked_by.caller, "site": record.card.site,
                                     "pause": record.id}}
            held = self._asked[record.id] = (record, request)
        try:
            self._where[record.id] = await asyncio.to_thread(self.gate.ask, held[1])
        except Exception as error:  # the pause stays open for another try
            logger.warning("could not show the approval page (%s)", type(error).__name__)

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        """What they pressed, if they have; it never blocks the caller's request."""

        held = self._asked.get(pause_id)
        if held is None:
            return None
        record, request = held
        decision = self.gate.decision(request)
        if decision is None:
            return None
        return PauseReply(PauseAnswer(
            decision=Decision.APPROVE if decision == "approved" else Decision.DECLINE, version_seen=record.version,
            device=self.device, at=datetime.now(timezone.utc), surface="loopback approval page"))

    async def withdraw(self, pause_id: str) -> None:
        self._asked.pop(pause_id, None)
        self._where.pop(pause_id, None)
        self.gate.retain(request for _, request in self._asked.values())

    async def notify(self, message: str) -> None:
        logger.info("%s", message)

    def close(self) -> None:
        self.gate.close()
