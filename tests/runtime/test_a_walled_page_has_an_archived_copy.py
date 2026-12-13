"""A wall is a defect with a path, and the path is DATED.

MEASURED live, 2026-08-20, over an ordinary open-web sample: **6 of 21 sites
refuse Hydra's plain fetch at the HTTP edge** (etsy 403, ebay 403, indeed 403,
stackoverflow 403, reuters 401, wayfair 429). For the walled ones the public
archive holds a real capture in **5 of 8** cases, across TWO anti-bot vendors:

    target          vendor headers                 live   archive
    etsy            x-datadome / server: DataDome  403    70,951 chars (2019!)
    indeed          cf-mitigated: challenge        403    24,195 chars
    stackoverflow   cf-mitigated: challenge        403    65,024 chars
    wine.com        x-datadome, x-dd-b: 259        403    47,428 chars
    g2              x-datadome + cf-ray            403    86,762 chars
    reuters / wayfair / ebay                       401/429/403 -> no route

A CLASS answer, not a per-site carve-out: no hostname appears in any condition.

⚠ WHY THIS IS THE LAST RESORT AND NOT A FETCH-LADDER RUNG. A first attempt made
it the last rung of `FetchLadder.fetch_document` and was REVERTED before it ever
shipped. `live_guard.py:4710` records wine.com's 403 as a REDEEMABLE
interstitial -- 403 at t=0, and **1,079,863 chars of live catalogue at t=12s**
in the stealth browser. A ladder rung fires before the browser gets those 12
seconds, so mount's tier-D read would take a month-old snapshot over an
obtainable LIVE page. The archive now runs only after the walled branch has
spent EVERY live route: the browserless same-site read, the site's own API, and
the logged-in profile browser. Live beats archived by ORDERING, so no freshness
threshold is needed to choose between them.

⚠ SILENT WRONGNESS IS THE WORST OUTCOME AVAILABLE, so the capture date must
reach the DRIVER, not merely exist somewhere. `_snippet_text` reads a fixed key
list -- content, text, extracted_data, markdown, data, answer, value, result,
details -- which does NOT include `metadata`. A date stamped into `metadata` is
invisible, so it goes in the CONTENT HEAD, which every downstream truncation
keeps. Etsy's only usable capture being from **2019** is why this is not
theoretical.
"""

from __future__ import annotations

import pytest

from hydra_aci.llm_policy import _snippet_text
from hydra_aci.runtime.orchestrator import (
    _BROWSERLESS_RESCUE_MIN_CHARS,
    _archived_copy_of,
    _browserless_read_of_same_site,
)

_WALLED = "https://www.wine.com/list/wine/7155"
_CATALOGUE = "Cabernet Sauvignon, Napa Valley, 92 points, $29.99 a bottle. " * 200


class _Provenance:
    def __init__(self, source_url: str) -> None:
        self.source_url = source_url


class _Result:
    def __init__(self, markdown: str, source_url: str = "") -> None:
        self.markdown = markdown
        self.links = None
        self.metadata: dict = {}
        self.provenance = _Provenance(source_url) if source_url else None


class _Ladder:
    """The measured shape: the origin serves nothing, the archive serves a page."""

    def __init__(self, *, archive_body: str | None, served_url: str = "") -> None:
        self.archive_body = archive_body
        self.served_url = served_url
        self.seen: list[str] = []

    async def fetch_document(self, url, *, sdk=None, skip_cache=False, **kw):
        self.seen.append(url)
        if "web.archive.org" in url:
            if self.archive_body is None:
                return None
            return _Result(self.archive_body, self.served_url)
        return _Result("")  # the wall: the ladder serves nothing


class _Sdk:
    def __init__(self, ladder: _Ladder) -> None:
        self._ladder = ladder

    def _get_fetch_ladder(self) -> _Ladder:
        return self._ladder


@pytest.mark.asyncio
async def test_a_walled_page_is_served_from_its_archived_copy() -> None:
    """THE MEASURED CASE: every live route refused and a capture exists."""
    ladder = _Ladder(archive_body=_CATALOGUE)

    served = await _archived_copy_of(_Sdk(ladder), _WALLED)

    assert served is not None, "a walled page with a good archived copy served nothing"
    assert "Cabernet" in _snippet_text(served)
    assert any("web.archive.org" in u for u in ladder.seen)


@pytest.mark.asyncio
async def test_the_capture_date_reaches_the_driver_not_just_the_metadata() -> None:
    """THE ONE THAT MATTERS MOST. Computing evidence is not delivering it -- this
    codebase has shipped that mistake twice. Assert the RENDERED string the
    driver actually reads, through the real channel, not the payload shape."""
    ladder = _Ladder(
        archive_body=_CATALOGUE,
        served_url=f"http://web.archive.org/web/20260720022115id_/{_WALLED}",
    )

    served = await _archived_copy_of(_Sdk(ladder), _WALLED)
    rendered = _snippet_text(served)

    assert "2026-07-20" in rendered, (
        "the driver cannot date the snapshot; a month-old price served as live "
        "is silent wrongness"
    )
    assert "archive" in rendered.lower()
    assert "refuses" in rendered.lower()
    # The banner must lead, because truncation keeps the head.
    assert rendered.index("ARCHIVED COPY") < rendered.index("Cabernet")


@pytest.mark.asyncio
async def test_an_undated_capture_is_still_declared_an_archive() -> None:
    """An unknown capture date is not a licence to present a snapshot as live."""
    served = await _archived_copy_of(_Sdk(_Ladder(archive_body=_CATALOGUE)), _WALLED)

    assert "ARCHIVED COPY" in _snippet_text(served)


@pytest.mark.asyncio
async def test_an_unarchived_wall_refuses_rather_than_guesses() -> None:
    """MEASURED: reuters (401), wayfair (429) and ebay (404) have no usable
    capture. No route is an answer; a fabrication is not."""
    assert await _archived_copy_of(_Sdk(_Ladder(archive_body=None)), _WALLED) is None


@pytest.mark.asyncio
async def test_the_archives_own_failure_page_is_not_a_rescue() -> None:
    """MEASURED on ebay: the archive's "no capture" page carries 11,267 chars of
    real text, and accepting an upstream's report of its own failure as content
    is the defect class this module documents repeatedly."""
    stub = "Wayback Machine has not archived that URL."

    assert await _archived_copy_of(_Sdk(_Ladder(archive_body=stub)), _WALLED) is None
    assert len(stub) < _BROWSERLESS_RESCUE_MIN_CHARS


@pytest.mark.asyncio
async def test_the_archive_never_asks_the_archive() -> None:
    """The resolver reads through the same ladder, so without this an archive
    outage would recurse into itself."""
    ladder = _Ladder(archive_body=_CATALOGUE)

    served = await _archived_copy_of(
        _Sdk(ladder), f"http://web.archive.org/web/20260720022115id_/{_WALLED}"
    )

    assert served is None
    assert ladder.seen == []


@pytest.mark.asyncio
async def test_the_early_rescue_never_reaches_for_the_archive() -> None:
    """THE ORDERING BOUND. `_browserless_read_of_same_site` runs FIRST in the
    walled branch, before the site's own API and before the profile browser --
    both LIVE routes. If the archive were reachable from there it would preempt
    them, which is precisely why the fetch-ladder version was reverted."""
    ladder = _Ladder(archive_body=_CATALOGUE)

    out = await _browserless_read_of_same_site(_Sdk(ladder), _WALLED, goal="wine prices")

    assert out is None
    assert not any("web.archive.org" in u for u in ladder.seen), (
        "the archive was consulted before the API fallback and the profile "
        "browser had their turn"
    )
