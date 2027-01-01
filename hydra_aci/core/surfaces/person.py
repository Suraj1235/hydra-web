"""The person behind a job: their password manager signs in; in tests, a stand-in answers approvals.

Why two parts and nothing else: a sign-in pause goes to the password manager
(:mod:`.signin`); a pause that asks for a yes goes, as the card itself, to the
approver endpoint a test harness gave the job. That endpoint is for tests only
(SUR-62): only the person's own surfaces take real answers, so it is used only
when the process that starts the job sets ``HYDRA_TEST_APPROVER=1``. A job file
can name an endpoint but never turn it on. Its address and token are read from
the job file by this surface only: no model, plan, tool call or event holds them.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from ..net.addresses import is_loopback_host
from ..ports import PauseReply
from ..schema import Decision, PauseAnswer, PauseReason, PauseRecord, jsonable
from .signin import PasswordManager
from .terminal import APPROVALS, card_text

__all__ = ["TEST_APPROVER_ENV", "JobPerson", "approver_for_tests"]

logger = logging.getLogger("hydra_aci.core.surfaces.person")

_AMOUNTS = ("total", "arg.total", "amount", "arg.amount")  # bound values that say what is paid
TEST_APPROVER_ENV = "HYDRA_TEST_APPROVER"


def approver_for_tests(url: str | None) -> str | None:
    """``url`` when a test harness switched its stand-in approver on for this process (loopback only)."""

    if not url:
        return None
    if os.environ.get(TEST_APPROVER_ENV) == "1" and is_loopback_host(urlsplit(url).hostname or ""):
        return url
    logger.warning("the job's approver endpoint is for tests and was not used: only the person approves")
    return None


def _money(record: PauseRecord) -> dict[str, Any]:
    """The amount and currency bound into the write, when it has them."""

    bound = {value.name: jsonable(value.value) for value in record.card.bound}
    for name in _AMOUNTS:
        value: Any = bound.get(name)
        currency: Any = bound.get("arg.currency")
        if isinstance(value, dict):
            value, currency = value.get("amount"), value.get("currency", currency)
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            return {"amount": value, "currency": currency}
    return {}


class JobPerson:
    """:class:`hydra_aci.core.ports.PauseChannel` for one job."""

    device = "person-endpoint"

    def __init__(self, passwords: PasswordManager, url: str | None = None, token: str | None = None) -> None:
        self.passwords = passwords
        self.url, self.token = url, SecretStr(token or "")
        self._cards: dict[str, PauseRecord] = {}

    def attended(self) -> bool:
        return self.url is not None or self.passwords.attended()

    async def present(self, record: PauseRecord) -> None:
        if record.card.reason is PauseReason.AUTHENTICATION:
            await self.passwords.present(record)
        else:
            self._cards[record.id] = record

    async def withdraw(self, pause_id: str) -> None:
        self._cards.pop(pause_id, None)
        await self.passwords.withdraw(pause_id)

    async def notify(self, message: str) -> None:
        logger.info("%s", message)

    async def _code(self, record: PauseRecord, timeout_s: float) -> PauseReply | None:
        """A check that asks for a code: the person reads it from their phone, this surface sends it."""

        if self.url is None or record.card.sign_in_url is None:
            return None
        card = {"kind": "one_time_code", "site": record.card.site, "summary": card_text(record)}
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=min(timeout_s or 60.0, 60.0)) as client:
                response = await client.post(self.url, json=card,
                                             headers={"X-Person-Token": self.token.get_secret_value()})
            response.raise_for_status()
            reply = response.json()
        except (httpx.HTTPError, ValueError, TypeError) as error:
            logger.warning("the person could not be asked: %s", type(error).__name__)
            return None
        code = str(reply.get("value") or "")
        if reply.get("approved") is not True or not code:
            return None
        try:
            passed = await self.passwords.verify_code(str(record.card.sign_in_url), code)
        except Exception as error:  # the type only: a message could repeat the code
            logger.warning("the check on %s failed: %s", record.card.site, type(error).__name__)
            return None
        if not passed:
            return None
        return PauseReply(PauseAnswer(decision=Decision.APPROVE, version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc), surface="person endpoint"))

    async def wait(self, pause_id: str, *, timeout_s: float) -> PauseReply | None:
        record = self._cards.pop(pause_id, None)
        if record is None:
            return await self.passwords.wait(pause_id, timeout_s=timeout_s)
        if record.card.reason is PauseReason.HUMAN_CHECK:
            return await self._code(record, timeout_s)
        if self.url is None or record.card.reason not in APPROVALS:
            return None
        kind = "admit" if record.card.reason is PauseReason.ADMISSION else "approve"
        card = {"kind": kind, "site": record.card.site, "summary": card_text(record), **_money(record)}
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=min(timeout_s or 60.0, 60.0)) as client:
                response = await client.post(self.url, json=card,
                                             headers={"X-Person-Token": self.token.get_secret_value()})
            response.raise_for_status()
            approved = response.json()["approved"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:  # no answer is not a yes
            logger.warning("the person could not be asked: %s", type(error).__name__)
            return None
        decision = Decision.APPROVE if approved is True else Decision.DECLINE
        said = str(response.json().get("reason") or "").strip()[:500] if decision is Decision.DECLINE else ""
        return PauseReply(PauseAnswer(decision=decision, version_seen=record.version, device=self.device,
                                      at=datetime.now(timezone.utc), surface="person endpoint", note=said or None))
