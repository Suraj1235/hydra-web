"""Fixtures for the kernel tests: a store and kernel on a temporary file, driven by a fake clock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from hydra_aci.core.kernel import SqliteKernel
from hydra_aci.core.store import SqliteStore
from hydra_aci.core.testing import FakeClock, RecordingSink


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def sink() -> RecordingSink:
    return RecordingSink()


@pytest_asyncio.fixture
async def store(tmp_path: Path, clock: FakeClock) -> AsyncIterator[SqliteStore]:
    async with SqliteStore(tmp_path / "store.db", clock=clock) as opened:
        yield opened


@pytest.fixture
def kernel(store: SqliteStore, sink: RecordingSink) -> SqliteKernel:
    return SqliteKernel(store, events=sink, contexts=2)
