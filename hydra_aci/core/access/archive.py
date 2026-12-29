"""The public archive copy: last, and only for public reads (§14.8 step 7; SAF-75, EXE-101).

Read through the egress layer as the agent: the Wayback availability API finds
the closest capture, and its ``id_`` form returns the page as captured, dated by
the Memento ``Memento-Datetime`` header (RFC 7089). A URL carrying a secret or a
personal value is never sent to the archive, which is a third party.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

from ..ports import Egress, EgressError, EgressRefused, FetchRequest, FetchResponse, Purpose
from ..schema import find_personal_values, find_secrets, redact_text

__all__ = ["ArchivedCopy", "PublicArchive", "sendable"]

logger = logging.getLogger("hydra_aci.core.access")

_STAMP = re.compile(r"^\d{14}$")
_PREFIX = re.compile(r"^\d{4,14}$")  # a time to look near
_SERVED = re.compile(r"/(\d{14})id_/")  # the capture a replay address was redirected to


@dataclass(frozen=True)
class ArchivedCopy:
    url: str  # the page asked for
    captured_at: datetime
    response: FetchResponse


def sendable(url: str) -> bool:
    """Whether a URL may be shown to a third party."""

    parts = urlsplit(url)
    return (parts.scheme in ("http", "https") and not parts.username and not parts.password
            and redact_text(url) == url and not find_secrets(url) and not find_personal_values(url))


def _dated(response: FetchResponse, stamp: str | None) -> datetime | None:
    """When the copy was captured: the Memento header (RFC 7089), else the replay address. Never undated."""

    dated = next((v for k, v in response.headers.items() if k.lower() == "memento-datetime"), None)
    if dated:
        try:
            return parsedate_to_datetime(dated).astimezone(timezone.utc)
        except (TypeError, ValueError):
            pass
    return datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc) if stamp else None


class PublicArchive:
    def __init__(self, egress: Egress, *, availability_url: str = "https://archive.org/wayback/available",
                 replay_url: str = "https://web.archive.org/web") -> None:
        self.egress = egress
        self.availability_url = availability_url
        self.replay_url = replay_url.rstrip("/")

    async def _get(self, url: str) -> FetchResponse | None:
        try:
            response = await self.egress.fetch(FetchRequest(url=url, purpose=Purpose.READ))
        except (EgressRefused, EgressError) as error:
            logger.info("archive not reached: %s", redact_text(str(error)))
            return None
        return response if response.status == 200 else None

    async def at(self, url: str, timestamp: str) -> ArchivedCopy | None:
        """The capture of ``url`` nearest ``timestamp`` (``YYYYMMDDhhmmss``, a prefix will do), or None."""

        if not sendable(url) or not _PREFIX.match(timestamp):
            return None
        response = await self._get(f"{self.replay_url}/{timestamp}id_/{url}")  # redirects to the nearest capture
        if response is None:
            return None
        stamped = _SERVED.search(response.url)
        captured = _dated(response, stamped.group(1) if stamped else None)
        return None if captured is None else ArchivedCopy(url, captured, response)

    async def copy(self, url: str) -> ArchivedCopy | None:
        """The closest successful capture of ``url``, or None."""

        if not sendable(url):
            return None
        found = await self._get(f"{self.availability_url}?url={quote(url, safe='')}")
        if found is None:
            return None
        try:
            closest = json.loads(found.body)["archived_snapshots"]["closest"]
            stamp, ok = str(closest["timestamp"]), closest.get("available") and str(closest.get("status")) == "200"
        except (ValueError, KeyError, TypeError):
            return None
        if not ok or not _STAMP.match(stamp):
            return None
        response = await self._get(f"{self.replay_url}/{stamp}id_/{url}")
        if response is None:
            return None
        captured = _dated(response, stamp)
        return None if captured is None else ArchivedCopy(url, captured, response)
