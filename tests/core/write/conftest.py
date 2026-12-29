"""The write tests' world: a local shop, the real store, kernel, egress and gate."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest_asyncio
from write_support import World, close_world, make_world


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    built = await make_world(tmp_path)
    try:
        yield built
    finally:
        await close_world(built)
