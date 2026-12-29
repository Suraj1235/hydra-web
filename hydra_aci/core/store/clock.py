"""The real clock and id source behind :class:`~hydra_aci.core.ports.Clock` and ``IdSource``."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone


class SystemClock:
    """Aware UTC wall time for records and expiry; monotonic seconds for budgets."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class UuidIds:
    """Ids unique across processes and restarts (``ev_…``, ``intent_…``)."""

    def new_id(self, prefix: str) -> str:
        return f"{prefix}_{uuid.uuid4().hex}"
