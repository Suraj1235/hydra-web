"""Suspensions: a check only the person can pass, waiting for them (§16.8.1 item 4, §16.8.7).

One record serves both runs. Attended, the person is asked now with a pause
card. Unattended, the record is the queue item: the step, what was done, what
comes next, a picture of the check and the deadline. Nothing is retried while it
waits, and a run resumes only after the page is read again and the wall is gone.
Pictures of pages may hold personal data, so the file store is owner-only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Protocol

from ..schema import PERSON, Caller, IdentityMode, PauseCard, PauseReason, Route, WallKind

__all__ = ["FileSuspensions", "MemorySuspensions", "SiteQueue", "Suspension", "SuspensionStore", "card_for",
           "digest", "in_quiet_hours", "queue_report"]

logger = logging.getLogger("hydra_aci.core.access")

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def digest(text: str) -> str:
    """A fingerprint of a page's visible text, spacing ignored."""

    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Suspension:
    id: str
    site: str
    url: str
    identity: IdentityMode
    host: str  # which session: "hydra", "person" or "provider:<name>"
    route: Route
    kind: WallKind
    reason: PauseReason  # HUMAN_CHECK or AUTHENTICATION
    queued: bool  # unattended: in the person's queue
    created_at: datetime
    task_id: str | None = None
    node_id: str | None = None
    step: str = ""  # the step it stopped at
    done: tuple[str, ...] = ()
    next_step: str = ""
    deadline: datetime | None = None  # after this the result is no longer useful
    picture: bytes | None = None  # PNG of the check
    watched: Mapping[str, str] = field(default_factory=dict)  # url -> digest of what the task saw there
    archived_digest: str | None = None  # the partial answer given meanwhile
    archived_at: datetime | None = None
    status: str = "waiting"  # "waiting", "resumed", "expired" or "withdrawn"
    delivered_at: datetime | None = None

    def overdue(self, now: datetime) -> bool:
        return self.deadline is not None and now >= self.deadline

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["picture"] = None if self.picture is None else base64.b64encode(self.picture).decode("ascii")
        data["watched"] = dict(self.watched)
        for name in ("created_at", "deadline", "archived_at", "delivered_at"):
            value = getattr(self, name)
            data[name] = None if value is None else value.isoformat()
        return data

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Suspension:
        known = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in known}
        for name in ("created_at", "deadline", "archived_at", "delivered_at"):
            if values.get(name) is not None:
                values[name] = datetime.fromisoformat(values[name])
        if values.get("picture") is not None:
            values["picture"] = base64.b64decode(values["picture"])
        values["identity"] = IdentityMode(values["identity"])
        values["route"] = Route(values["route"])
        values["kind"] = WallKind(values["kind"])
        values["reason"] = PauseReason(values["reason"])
        values["done"] = tuple(values.get("done") or ())
        return cls(**values)

    def with_status(self, status: str) -> Suspension:
        return replace(self, status=status)


class SuspensionStore(Protocol):
    async def put(self, item: Suspension) -> None: ...
    async def get(self, suspension_id: str) -> Suspension | None: ...
    async def items(self) -> list[Suspension]: ...


class MemorySuspensions:
    def __init__(self) -> None:
        self._items: dict[str, Suspension] = {}

    async def put(self, item: Suspension) -> None:
        self._items[item.id] = item

    async def get(self, suspension_id: str) -> Suspension | None:
        return self._items.get(suspension_id)

    async def items(self) -> list[Suspension]:
        return sorted(self._items.values(), key=lambda s: (s.created_at, s.id))


class FileSuspensions:
    """One owner-only JSON file per item, written atomically, so a queue outlives the process."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _path(self, suspension_id: str) -> Path:
        if not _SAFE_ID.match(suspension_id):
            raise ValueError(f"not a suspension id: {suspension_id!r}")
        return self.directory / f"{suspension_id}.json"

    async def put(self, item: Suspension) -> None:
        path = self._path(item.id)
        temporary = path.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(item.to_json(), handle)
        os.replace(temporary, path)

    async def get(self, suspension_id: str) -> Suspension | None:
        path = self._path(suspension_id)
        try:
            return Suspension.from_json(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError):
            logger.warning("unreadable queue item %s", path.name)
            return None

    async def items(self) -> list[Suspension]:
        found = [await self.get(p.stem) for p in self.directory.glob("*.json") if _SAFE_ID.match(p.stem)]
        return sorted((s for s in found if s is not None), key=lambda s: (s.created_at, s.id))


def card_for(item: Suspension, *, asked_by: Caller = PERSON) -> PauseCard:
    """The pause the person answers; they pass the check in their own window, not by answering."""

    signing = item.reason is PauseReason.AUTHENTICATION
    title = f"Sign in to {item.site}" if signing else f"{item.site} asks you to show you are a person"
    url = item.url if item.url.startswith(("http://", "https://")) else None
    return PauseCard(reason=item.reason, title=title, site=item.site, action=item.step[:2000], sign_in_url=url,
                     asked_by=asked_by)


@dataclass(frozen=True)
class SiteQueue:
    site: str
    queued: int  # items queued in the window
    nights: int  # distinct days in the window with at least one
    flagged: bool  # queued on most nights: change the keep-warm interval or the route


def queue_report(items: Iterable[Suspension], now: datetime, *, nights: int = 7,
                 tz: tzinfo | None = None) -> dict[str, SiteQueue]:
    """Queued tasks per site over the last ``nights`` days (§16.8.7)."""

    since = now - timedelta(days=nights)
    by_site: dict[str, list[Suspension]] = {}
    for item in items:
        if item.queued and item.created_at > since:
            by_site.setdefault(item.site, []).append(item)
    out = {}
    for site, found in sorted(by_site.items()):
        days = len({item.created_at.astimezone(tz).date() for item in found})
        out[site] = SiteQueue(site, len(found), days, days * 2 > nights)
    return out


def in_quiet_hours(now: datetime, quiet: tuple[int, int], tz: tzinfo | None = None) -> bool:
    """Whether to hold a delivery: a queued item is never an alert at three in the morning."""

    start, end = quiet
    hour = now.astimezone(tz).hour
    return start <= hour < end if start <= end else hour >= start or hour < end
