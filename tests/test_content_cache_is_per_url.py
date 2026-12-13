"""A domain's content snapshot is ONE page -- it must never be served as another.

LIVE, real-world suite (2026-08-02), three of four failures traced to one defect:

    release_lookup   -> "The only content retrieved was unrelated GitHub
                         marketing text about Copilot and security campaigns"
    multi_fact_cross -> "All eight read attempts returned no readable content"
    hotel_compare    -> "the second and third sources returned no readable
                         content across four attempts"

`FetchLadder._from_cache` looked the snapshot up by NETLOC alone::

    domain = parsed.netloc or url
    snapshot = archive.get_content_snapshot(domain, tenant=tenant)

and `content_snapshots` is `PRIMARY KEY(tenant, domain)` written with
`INSERT OR REPLACE` -- exactly ONE row per domain. So once a run mounted
`https://github.com` and cached the homepage, every later read of
`https://github.com/facebook/react/releases` short-circuited at rung 1 and got
the HOMEPAGE back. The ladder never reached the static rung, which serves that
same URL perfectly (measured: 353,189 chars from en.wikipedia.org, 80,364 from
python.org, while the run reported "no readable content").

The writer always intended per-URL -- `_cache_scrape_snapshot`'s own docstring
says "so a repeat fetch of the SAME URL can hit FetchLadder._from_cache". Only
the key was wrong. The snapshot now records the URL it was taken from, and the
cache rung serves it only for that URL.
"""
from __future__ import annotations

import asyncio
import urllib.parse

import pytest

from hydra_aci.data.fetch_ladder import FetchLadder


class _Verdict:
    fresh = True


class _FreshnessChecker:
    async def check_liveness(self, url, validators, policy=None):
        return _Verdict()


class _Archive:
    """Stands in for Head 8: one snapshot row per (tenant, domain)."""

    def __init__(self, row):
        self.row = row
        self.asked = []

    def get_content_snapshot(self, domain, *, tenant="default"):
        self.asked.append(domain)
        return dict(self.row)


class _SDK:
    def __init__(self, row):
        self.archive = _Archive(row)
        self.freshness_checker = _FreshnessChecker()

    def _archive_tenant(self):
        return "default"

    def _parse_archive_timestamp(self, value):
        return None


def _snapshot(text, url):
    return {
        "content_hash": "h",
        "content_text": text,
        "updated_at": "2026-08-02 00:00:00",
        "source_url": url,
    }


async def _cache_rung(sdk, url):
    return await FetchLadder()._from_cache(
        url, sdk=sdk, session_id=None, want="markdown",
        schema=None, authenticated=False, _shared={},
    )


HOME = "https://github.com/"
DEEP = "https://github.com/facebook/react/releases"


def test_a_snapshot_of_one_page_is_not_served_for_another_page():
    """The live defect: github.com's homepage served as the releases page."""
    sdk = _SDK(_snapshot("GitHub Copilot marketing text", HOME))

    result = asyncio.run(_cache_rung(sdk, DEEP))

    assert result is None, (
        "the cache rung served the snapshot of "
        f"{HOME} as the content of {DEEP} -- the ladder then never reaches the "
        "static rung, which fetches that page perfectly"
    )


def test_the_snapshot_is_still_served_for_the_url_it_was_taken_from():
    """The amortized-speed win must survive: same URL still hits the cache."""
    sdk = _SDK(_snapshot("GitHub Copilot marketing text", HOME))

    result = asyncio.run(_cache_rung(sdk, HOME))

    assert result is not None
    assert result.markdown == "GitHub Copilot marketing text"
    assert result.provenance.method == "cache"


@pytest.mark.parametrize(
    "stored,requested",
    [
        ("https://github.com/", "https://github.com"),          # trailing slash
        ("https://github.com/a?x=1", "https://github.com/a?x=1#frag"),  # fragment
    ],
)
def test_trivially_equivalent_urls_still_hit_the_cache(stored, requested):
    """Do not throw away the cache over a trailing slash or a #fragment."""
    sdk = _SDK(_snapshot("body", stored))

    assert asyncio.run(_cache_rung(sdk, requested)) is not None


def test_a_snapshot_with_no_recorded_url_is_never_served():
    """Rows written before this fix have unknown provenance -- do not guess."""
    row = _snapshot("body", HOME)
    del row["source_url"]
    sdk = _SDK(row)

    assert asyncio.run(_cache_rung(sdk, HOME)) is None
    assert asyncio.run(_cache_rung(sdk, DEEP)) is None


def test_the_archive_round_trips_the_source_url(tmp_path):
    """Head 8 must actually persist and return the URL a snapshot came from."""
    from hydra_aci.heads.head8_archive import KnowledgeArchive

    archive = KnowledgeArchive(db_path=tmp_path / "a.db")
    archive.save_profile(
        domain="example.com",
        fingerprint_hash="",
        axtree={},
        jit_tools=[],
        discovered_apis=[],
        content_text="page body",
        content_url="https://example.com/deep/page",
    )

    snap = archive.get_content_snapshot("example.com")
    assert snap["content_text"] == "page body"
    assert snap["source_url"] == "https://example.com/deep/page"


def test_sdk_cache_populate_records_the_url_it_fetched(tmp_path):
    """The writer knows the URL; it must stop discarding it."""
    from hydra_aci.config import HydraConfig
    from hydra_aci.sdk import HydraSDK

    config = HydraConfig()
    object.__setattr__(config, "archive_db_path", tmp_path / "archive.db")
    sdk = HydraSDK(config=config)

    url = "https://example.com/products/widget"
    sdk._cache_scrape_snapshot(url, "Widget costs $19.99")

    snap = sdk.archive.get_content_snapshot(urllib.parse.urlparse(url).netloc)
    assert snap is not None and snap["source_url"] == url
