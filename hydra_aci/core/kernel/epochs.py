"""Page epochs (§13.8.5).

Why: a handle resolved on one page must never click on another. Every load, and
every single-page route change that moves the URL or the main landmark, gives a
new epoch, and a handle from an older one is resolved again. Numbers come from
one counter for all pages, so a reused page id can never match an old handle.
The finer check (attachment and fingerprint at the moment of acting) belongs to
the executor, because a list re-render changes neither URL nor landmark.
"""

from __future__ import annotations

import itertools
import logging

from .errors import StaleEpoch

logger = logging.getLogger("hydra_aci.core.kernel")


class PageEpochs:
    """The current epoch of every live page."""

    def __init__(self) -> None:
        self._counter = itertools.count(1)
        self._pages: dict[str, tuple[int, str, str | None]] = {}

    def loaded(self, page_id: str, *, url: str, landmark: str | None = None) -> int:
        """A page load: always a new epoch, even of the same URL."""

        epoch = next(self._counter)
        self._pages[page_id] = (epoch, url, landmark)
        return epoch

    def route_changed(self, page_id: str, *, url: str, landmark: str | None = None) -> int:
        """A new epoch only if the URL or the main landmark differs."""

        current = self._pages.get(page_id)
        if current is not None and current[1:] == (url, landmark):
            return current[0]
        return self.loaded(page_id, url=url, landmark=landmark)

    def current(self, page_id: str) -> int:
        """0 for a page that is unknown or closed."""

        found = self._pages.get(page_id)
        return found[0] if found else 0

    def require(self, page_id: str, epoch: int) -> None:
        """Refuse an older epoch: the target must be resolved again on this page."""

        current = self.current(page_id)
        if epoch != current or current == 0:
            logger.info("stale epoch %s on page %s (now %s)", epoch, page_id, current)
            raise StaleEpoch(f"page {page_id} moved from epoch {epoch} to {current}; resolve the target again")

    def forget(self, page_id: str) -> None:
        self._pages.pop(page_id, None)
