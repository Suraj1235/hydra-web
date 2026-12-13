"""An authenticated URL must never be handed to a third party.

The reader-proxy rung renders a page by asking someone else to fetch it:

    reader_proxy_enabled = True                      # ON by default
    reader_proxy_url     = "https://r.jina.ai/{url}"

and it builds `proxy_url = template.replace("{url}", target)`, so **the entire
target URL is sent to r.jina.ai** -- path, query string and any token in it.

`_from_reader_proxy` takes an `authenticated: bool` parameter and NEVER READS IT.
MEASURED: the identifier appears exactly once in the whole function, on its own
signature line. Its gates are `want`, `browser_rung_follows`,
`reader_proxy_enabled` and the template -- nothing about authentication.

And the flag is not decorative. Production sets it:

    sdk.py:4295   crawl -> self.scrape(url, authenticated=True)
    sdk.py:4464   export_to_pydantic(target, schema, authenticated=True)

so a user who crawls or extracts from a signed-in page has every one of those
URLs disclosed to a third party, by default, in a product badged local-first.
That is Wave Zero Z8.

⚠ THE FIX IS A REFUSAL, NOT A REDACTION. There is no safe way to ask someone
else to fetch a private URL: the URL *is* the secret. The rung declines and the
ladder falls through to rungs that keep the request inside this process --
local_file, cache, static, and the browser.

⚠ AND IT MUST NOT COST REACH. An UNAUTHENTICATED read still proxies exactly as
before; the proxy is a real capability rung and this removes it only where it
cannot be used safely.
"""

from __future__ import annotations

import pytest

from hydra_aci.config import HydraConfig
from hydra_aci.data.fetch_ladder import FetchLadder

_PRIVATE = "https://intranet.example/report?session=abc123&token=s3cret"


class _Response:
    status_code = 200
    headers = {"Content-Type": "text/plain"}
    text = "# Report\n\nplenty of rendered text " + ("x " * 400)


class _Egress:
    """Records every outbound request the rung makes."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def fetch(self, method, url, **kw):
        self.urls.append(str(url))
        return _Response()


class _Robots:
    async def allowed(self, url):  # noqa: D401 - test double
        return True


def _ladder(egress: _Egress) -> FetchLadder:
    ladder = FetchLadder.__new__(FetchLadder)
    config = HydraConfig()
    config.reader_proxy_enabled = True
    config.reader_proxy_url = "https://r.jina.ai/{url}"
    ladder._get_egress_policy = lambda sdk: egress  # type: ignore[method-assign]
    ladder._get_robots_policy = lambda sdk: _Robots()  # type: ignore[method-assign]
    # Deliberately NOT stubbing a config accessor: the rung reads
    # `getattr(sdk, "config", None)`, so the config must arrive the way production
    # supplies it. An earlier version of this file stubbed a `_get_config` helper
    # that does not exist on FetchLadder, which made the test pass while the real
    # path would have raised AttributeError.
    del config
    return ladder


async def _run(ladder: FetchLadder, *, authenticated: bool):
    return await ladder._from_reader_proxy(
        _PRIVATE,
        sdk=_Sdk(),
        session_id=None,
        want="markdown",
        schema=None,
        authenticated=authenticated,
        _shared={},
    )


class _Sdk:
    def __init__(self) -> None:
        self.config = HydraConfig()
        self.config.reader_proxy_enabled = True
        self.config.reader_proxy_url = "https://r.jina.ai/{url}"


@pytest.mark.asyncio
async def test_an_authenticated_url_never_reaches_the_proxy() -> None:
    """THE MEASURED CASE: the URL is the secret, so the rung must decline."""
    egress = _Egress()

    result = await _run(_ladder(egress), authenticated=True)

    assert egress.urls == [], (
        f"an authenticated URL was handed to a third party: {egress.urls}"
    )
    assert result is None


@pytest.mark.asyncio
async def test_the_secret_itself_never_appears_in_an_outbound_url() -> None:
    """Stated separately because it is the harm, not the mechanism: no token of
    a private URL may appear in anything sent off-box."""
    egress = _Egress()

    await _run(_ladder(egress), authenticated=True)

    joined = " ".join(egress.urls)
    for secret in ("session=abc123", "s3cret", "intranet.example"):
        assert secret not in joined, f"{secret!r} left this process"


@pytest.mark.asyncio
async def test_an_unauthenticated_read_still_uses_the_proxy() -> None:
    """THE BOUND THAT MATTERS: the proxy is a real capability rung. This removes
    it only where it cannot be used safely, never generally."""
    egress = _Egress()

    result = await _run(_ladder(egress), authenticated=False)

    assert len(egress.urls) == 1, egress.urls
    assert egress.urls[0].startswith("https://r.jina.ai/"), egress.urls
    assert result is not None, "the unauthenticated proxy read stopped working"
