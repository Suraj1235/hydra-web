"""The testbed's local web, started once per test module."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from benchmarks.testbed.server import WorldServer
from benchmarks.testbed.world import WorldConfig


@pytest.fixture(scope="module")
def testbed() -> Iterator[dict[str, str]]:
    """Site name -> base URL (with a trailing slash), a fresh world."""

    with WorldServer() as server:
        server.load(WorldConfig())
        yield server.bases
