"""Fixtures of the page-runtime tests: local pages and a shared browser.

No test touches the live web: pages are served on loopback addresses (distinct
addresses are distinct sites, so cross-origin frames become out-of-process
under ``--site-per-process``), and browser tests skip cleanly without Chromium.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import pytest_asyncio
from page_testing import LOOPBACK, AllowAll, LocalSite, bindable, chromium_installed

from hydra_aci.core.schema import IdentityMode


@pytest.fixture(scope="session")
def sites() -> Iterator[list[LocalSite]]:
    """Three origins: 127.0.0.1, .2 and .3 (ports only where extra loopback addresses fail)."""

    hosts = ["127.0.0.1", "127.0.0.2", "127.0.0.3"]
    if not bindable("127.0.0.2"):
        hosts = ["127.0.0.1"] * 3
    servers = [LocalSite(h) for h in hosts]
    yield servers
    for server in servers:
        server.close()


@pytest.fixture
def site(sites: list[LocalSite]) -> LocalSite:
    server = sites[0]
    server.hits.clear()
    return server


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def host() -> AsyncIterator[Any]:
    if not chromium_installed():
        pytest.skip("Chromium is not installed")
    from hydra_aci.core.page import ChromiumHost

    async with ChromiumHost(allow=LOOPBACK) as browser_host:
        yield browser_host


@pytest_asyncio.fixture(loop_scope="module")
async def page(host: Any) -> AsyncIterator[Any]:
    opened = await host.open_page(identity=IdentityMode.AGENT, gate=AllowAll())
    yield opened
    await opened.close()
