"""Fixtures for the SQLite store tests: a fake clock and a store on a temporary file.

Every test using ``store`` runs twice: plain, and with payloads sealed (§14.6.4).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import FakeClock

KEY = bytes(range(32))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    return tmp_path / "core" / "store.db"


@pytest_asyncio.fixture(params=[None, KEY], ids=["plain", "sealed"])
async def store(request: pytest.FixtureRequest, store_path: Path, clock: FakeClock) -> AsyncIterator[SqliteStore]:
    async with SqliteStore(store_path, clock=clock, key=request.param) as opened:
        yield opened
