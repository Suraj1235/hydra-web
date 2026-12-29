"""Which route reached each page, and how often a run had to wait (§14.8, §16.8.2, SAF-76, SAF-89).

Why a log of its own: the access study reports each route's pass, suspension
and queue rates, and a result says how every page was reached. URLs are redacted
before they are kept.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from ..schema import IdentityMode, Route, redact_text
from .suspend import SiteQueue

__all__ = ["AccessReport", "RouteEntry", "RouteLog"]


@dataclass(frozen=True)
class RouteEntry:
    at: datetime
    site: str
    url: str
    route: Route
    via: str  # "http", "static", "browser" or "archive"
    host: str
    identity: IdentityMode
    signed: bool  # carried the agent's Web Bot Auth signature
    outcome: str  # "content", "wall", "error", "gone", "shell" or "no_value"
    detail: str = ""
    task_id: str | None = None


@dataclass(frozen=True)
class AccessReport:
    tasks: int
    suspensions: int  # attended runs that waited for the person
    queued: int  # unattended runs queued for the person
    suspensions_per_100_tasks: float
    by_route: Mapping[str, int] = field(default_factory=dict)  # route -> pages reached
    queue_by_site: Mapping[str, SiteQueue] = field(default_factory=dict)


class RouteLog:
    def __init__(self, limit: int = 10_000) -> None:
        self._entries: deque[RouteEntry] = deque(maxlen=limit)
        self.tasks: set[str] = set()

    def add(self, entry: RouteEntry) -> RouteEntry:
        entry = RouteEntry(**{**entry.__dict__, "url": redact_text(entry.url), "detail": redact_text(entry.detail)})
        self._entries.append(entry)
        if entry.task_id:
            self.tasks.add(entry.task_id)
        return entry

    def entries(self, *, site: str | None = None, task_id: str | None = None) -> list[RouteEntry]:
        return [e for e in self._entries
                if (site is None or e.site == site) and (task_id is None or e.task_id == task_id)]

    def reached(self, url: str) -> RouteEntry | None:
        """The route that last brought content for ``url``."""

        wanted = redact_text(url)
        return next((e for e in reversed(self._entries) if e.url == wanted and e.outcome == "content"), None)

    def by_route(self) -> dict[str, int]:
        return dict(Counter(e.route.value for e in self._entries if e.outcome == "content"))
