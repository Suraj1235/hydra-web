"""C-ARCHIVE, SDK surface: WATCH-12/13/15/16/17/28b/42.

Every verb here is a thin composition over Head 8's `content_versions` table
and ONE capture helper (`_capture_page_text`), which is what these tests stub:
no network, no browser, and the composition is what is under test.
"""

import os
import sqlite3

import pytest

from hydra_aci.heads.head8_archive import KnowledgeArchive


class _StubSDK:
    """The real archive verbs bound to a fake page fetcher.

    The methods under test are taken UNBOUND off HydraSDK, so this exercises
    the shipped code rather than a re-implementation of it.
    """

    def __init__(self, tmp_path, bodies):
        self.archive = KnowledgeArchive(db_path=os.path.join(str(tmp_path), "watch.db"))
        self.bodies = bodies  # url -> (text, render) | Exception
        self.fetched = []

    # --- the one seam every archive verb goes through -------------------
    async def _capture_page_text(self, target, *, cdp_url=None):
        self.fetched.append(target)
        body = self.bodies.get(target)
        if body is None:
            return {"url": target, "text": "", "render": "none", "ok": False,
                    "error": "capture_failed"}
        text, render = body
        return {"url": target, "text": text, "render": render, "ok": bool(text.strip()),
                "error": None if text.strip() else "empty_body"}

    def _archive_tenant(self):
        return "default"


def _bind(stub):
    from hydra_aci.sdk import HydraSDK

    for name in (
        "_archive_content_version", "archive_page", "changelog", "recall",
        "compare_pages", "watch_pages", "wayback_snapshot", "wayback_compare",
        "_render_key_of", "_wayback_via_capture_url", "pin_version",
    ):
        setattr(type(stub), name, getattr(HydraSDK, name))
    return stub


@pytest.fixture
def sdk(tmp_path):
    return _bind(_StubSDK(tmp_path, {}))


# ---------------------------------------------------------------------------
# WATCH-16 + WATCH-13 + WATCH-42 end to end.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_archive_then_changelog_then_recall(sdk):
    url = "https://example.com/pricing"
    sdk.bodies[url] = ("Pro $20/mo\nBasic $5/mo\n", "ladder:static")
    first = await sdk.archive_page(url)
    assert first["archived"] is True
    assert first["versions"] == 1
    assert first["complete"] is True

    sdk.bodies[url] = ("Pro $30/mo\nBasic $5/mo\n", "ladder:static")
    second = await sdk.archive_page(url)
    assert second["archived"] is True
    assert second["changed"] is True and second["semantic_changed"] is True
    assert second["versions"] == 2

    log = sdk.changelog(url)
    assert len(log["changes"]) == 1
    assert "-Pro $20/mo" in log["changes"][0]["diff"]
    assert "+Pro $30/mo" in log["changes"][0]["diff"]

    at = log["changes"][0]["from_captured_at"]
    recalled = sdk.recall(url, at)
    assert recalled["found"] is True
    assert recalled["content_text"] == "Pro $20/mo\nBasic $5/mo\n"


@pytest.mark.asyncio
async def test_recall_before_the_first_capture_is_a_miss_not_the_current_body(sdk):
    url = "https://example.com/pricing"
    sdk.bodies[url] = ("today's body", "ladder:static")
    await sdk.archive_page(url)

    missed = sdk.recall(url, "1999-01-01T00:00:00+00:00")
    assert missed["found"] is False
    assert missed["content_text"] is None
    assert "nothing archived" in missed["reason"]


@pytest.mark.asyncio
async def test_a_failed_capture_is_never_archived_as_an_empty_page(sdk):
    url = "https://example.com/gone"
    sdk.bodies[url] = ("", "ladder:static")
    result = await sdk.archive_page(url)
    assert result["archived"] is False
    assert result["versions"] == 0, "an empty body must not become a version"


@pytest.mark.asyncio
async def test_secret_looking_content_is_never_archived(sdk):
    """The archive keeps what the cache expires, so it cannot be the more
    permissive of the two -- and the refusal is reported, not silent."""
    url = "https://example.com/token"
    sdk.bodies[url] = ("Authorization: Bearer sk_live_41f9c2a7b3", "ladder:static")
    result = await sdk.archive_page(url)
    assert result["archived"] is False
    assert result["versions"] == 0
    assert sdk._archive_content_version(url, sdk.bodies[url][0])["reason"] == (
        "secret_looking_content"
    )


@pytest.mark.asyncio
async def test_recapture_of_an_unchanged_page_adds_no_version(sdk):
    url = "https://example.com/stable"
    sdk.bodies[url] = ("unchanged body", "ladder:static")
    await sdk.archive_page(url)
    again = await sdk.archive_page(url)
    assert again["archived"] is False
    assert again["changed"] is False
    assert again["versions"] == 1


@pytest.mark.asyncio
async def test_pinning_protects_the_newest_version_and_can_be_released(sdk):
    """The pin cap tells a caller to 'unpin something before pinning more';
    that remedy has to be reachable or the refusal is a dead end."""
    url = "https://example.com/keep-me"
    sdk.bodies[url] = ("the body worth keeping", "ladder:static")
    await sdk.archive_page(url)

    pinned = sdk.pin_version(url)
    assert pinned["pinned"] is True and pinned["changed"] is True
    assert sdk.archive.list_content_versions(url)[0]["pinned"] is True

    released = sdk.pin_version(url, pinned["content_hash"], pinned=False)
    assert released["changed"] is True
    assert sdk.archive.list_content_versions(url)[0]["pinned"] is False


def test_pinning_an_unarchived_url_says_so(sdk):
    result = sdk.pin_version("https://example.com/never-archived")
    assert result["changed"] is False
    assert "never been archived" in result["error"]


# ---------------------------------------------------------------------------
# diff()'s baseline is the permanent archive, not the TTL-pruned snapshot
# cache. Ruling 7: "audit and migrate any caller that reads
# get_content_snapshot MEANING history" -- diff() was that caller.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_diff_baseline_survives_the_snapshot_cache_ttl(tmp_path):
    import shutil
    import tempfile
    from unittest.mock import patch

    from hydra_aci.heads.head8_archive import KnowledgeArchive
    from hydra_aci.sdk import HydraSDK

    tmpdir = tempfile.mkdtemp()
    try:
        sdk = HydraSDK()
        sdk.archive = KnowledgeArchive(db_path=os.path.join(tmpdir, "ttl.db"))

        async def body(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "Plans start at $10", "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=body):
            first = await sdk.diff("https://example.com/pricing")
            assert first["diff"].startswith("(no previous snapshot")

            # The cache TTL sweeps content_snapshots. Under the old design
            # this erased the baseline and the next check called itself a
            # first capture again -- a page watched for a year with no memory
            # of a single check.
            sdk.archive.prune(max_profile_age_seconds=-1)
            with sqlite3.connect(sdk.archive.db_path) as conn:
                assert conn.execute(
                    "SELECT COUNT(*) FROM content_snapshots"
                ).fetchone()[0] == 0

            second = await sdk.diff("https://example.com/pricing")
        assert second["changed"] is False
        assert second["diff"] == ""
        assert second["old_hash"] == first["new_hash"], (
            "the baseline must survive the cache TTL"
        )
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.mark.asyncio
async def test_diff_does_not_diff_two_pages_of_one_domain(tmp_path):
    """Keyed by url, the /careers-vs-/pricing collision cannot happen at all
    -- the old design had to detect it and throw the baseline away."""
    import shutil
    import tempfile
    from unittest.mock import patch

    from hydra_aci.heads.head8_archive import KnowledgeArchive
    from hydra_aci.sdk import HydraSDK

    tmpdir = tempfile.mkdtemp()
    try:
        sdk = HydraSDK()
        sdk.archive = KnowledgeArchive(db_path=os.path.join(tmpdir, "pages.db"))

        async def careers(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "We are hiring engineers", "cache_hit": False}

        async def pricing(target, formats=("prose",), cdp_url=None):
            return {"url": target, "prose": "Plans start at $10", "cache_hit": False}

        with patch.object(sdk, "scrape", side_effect=careers):
            await sdk.diff("https://example.com/careers")
        with patch.object(sdk, "scrape", side_effect=pricing):
            result = await sdk.diff("https://example.com/pricing")

        assert "hiring engineers" not in result["diff"]
        assert result["diff"] == "(no previous snapshot -- this is the first capture)"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# WATCH-12: two URLs, diffed directly.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_compare_two_urls_directly(sdk):
    sdk.bodies["https://a.example/p"] = ("alpha\nshared\n", "ladder:static")
    sdk.bodies["https://b.example/p"] = ("beta\nshared\n", "ladder:static")
    result = await sdk.compare_pages("https://a.example/p", "https://b.example/p")
    assert result["compared"] is True
    assert result["identical"] is False
    assert result["comparable"] is True
    assert "https://a.example/p" in result["diff"]
    assert "https://b.example/p" in result["diff"]
    assert "-alpha" in result["diff"] and "+beta" in result["diff"]


@pytest.mark.asyncio
async def test_compare_across_two_renderers_is_reported_not_comparable(sdk):
    sdk.bodies["https://a.example/p"] = ("body", "ladder:static")
    sdk.bodies["https://b.example/p"] = ("Title: p\n\nbody", "ladder:reader_proxy")
    result = await sdk.compare_pages("https://a.example/p", "https://b.example/p")
    assert result["compared"] is True
    assert result["comparable"] is False


@pytest.mark.asyncio
async def test_compare_reports_a_failed_side_instead_of_diffing_nothing(sdk):
    sdk.bodies["https://a.example/p"] = ("body", "ladder:static")
    result = await sdk.compare_pages("https://a.example/p", "https://missing.example/p")
    assert result["compared"] is False
    assert "https://missing.example/p" in result["errors"]


# ---------------------------------------------------------------------------
# WATCH-15: a list of pages in one request, bounded.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_watch_a_list_reports_only_the_changed_pages(sdk):
    urls = [f"https://example.com/p{i}" for i in range(3)]
    for url in urls:
        sdk.bodies[url] = (f"body of {url}", "ladder:static")
    first = await sdk.watch_pages(urls)
    assert first["watched"] == 3
    assert all(r["first_capture"] for r in first["results"])

    sdk.bodies[urls[1]] = ("a completely different body", "ladder:static")
    second = await sdk.watch_pages(urls)
    assert second["changed"] == [urls[1]]
    assert second["failed"] == []


@pytest.mark.asyncio
async def test_watch_bounds_the_list_and_reports_what_it_dropped(sdk):
    urls = [f"https://example.com/p{i}" for i in range(30)]
    for url in urls:
        sdk.bodies[url] = ("body", "ladder:static")
    result = await sdk.watch_pages(urls, max_urls=5)
    assert result["watched"] == 5
    assert result["requested"] == 30
    assert len(result["truncated"]) == 25
    assert len(sdk.fetched) == 5, "the bound must bound the FETCHES, not just the report"


@pytest.mark.asyncio
async def test_watch_reports_a_dead_url_without_failing_the_batch(sdk):
    sdk.bodies["https://example.com/ok"] = ("body", "ladder:static")
    result = await sdk.watch_pages(["https://example.com/ok", "https://example.com/dead"])
    assert result["failed"] == ["https://example.com/dead"]
    assert any(r["url"] == "https://example.com/ok" and r["ok"] for r in result["results"])


@pytest.mark.asyncio
async def test_watch_does_not_call_a_timestamp_a_change(sdk):
    url = "https://example.com/clock"
    sdk.bodies[url] = ("Prices\nPro $20\nrendered 2026-01-01T00:00:00Z\n", "ladder:static")
    await sdk.watch_pages([url])
    sdk.bodies[url] = ("Prices\nPro $20\nrendered 2026-01-02T09:31:11Z\n", "ladder:static")
    second = await sdk.watch_pages([url])
    entry = second["results"][0]
    assert entry["changed"] is True, "the bytes did change"
    assert entry["semantic_changed"] is False
    assert entry["volatile_only"] is True
    assert second["changed"] == [], "a re-rendered clock is not a page change"


# ---------------------------------------------------------------------------
# WATCH-17: Wayback read + compare, through the ordinary ladder.
# ---------------------------------------------------------------------------
class _FakeLadder:
    """A ladder keyed by URL. `served_as` models Wayback's redirect: the
    provenance's source_url is the capture actually served, which is how the
    REAL capture timestamp is learned."""

    def __init__(self, payloads, served_as=None):
        self.payloads = payloads
        self.served_as = served_as or {}
        self.skip_cache_seen = []
        self.requested = []

    async def fetch_document(self, url, *, sdk=None, authenticated=False, skip_cache=False):
        self.skip_cache_seen.append(skip_cache)
        self.requested.append(url)
        body = self.payloads.get(url)
        if body is None:
            return None
        source = self.served_as.get(url, url)

        class _R:
            markdown = body
            provenance = type("P", (), {"method": "static", "source_url": source,
                                        "status": 200})()
        return _R()


_AVAIL = (
    "http://archive.org/wayback/available?url=https%3A%2F%2Fwww.python.org%2F&timestamp="
)
_CAPTURE = "http://web.archive.org/web/{ts}id_/https://www.python.org/"


@pytest.mark.asyncio
async def test_wayback_snapshot_resolves_a_capture_and_reports_the_real_date(sdk):
    """Asking for 20200101 and being served the 2019-12-31 capture is normal;
    the reported date must be the one that was CAPTURED, not the one asked for."""
    sdk._get_fetch_ladder = lambda: _FakeLadder(
        {_CAPTURE.format(ts="20200101"): "archived body"},
        served_as={
            _CAPTURE.format(ts="20200101"):
                "http://web.archive.org/web/20191231233039id_/https:/www.python.org/",
        },
    )
    got = await sdk.wayback_snapshot("https://www.python.org/", "20200101")
    assert got["available"] is True
    assert got["resolved_by"] == "capture_url"
    assert got["snapshot_timestamp"] == "20191231233039"


@pytest.mark.asyncio
async def test_wayback_falls_back_to_the_availability_api(sdk):
    """The capture URL is tried first; when it serves nothing, the JSON API
    is asked."""
    ladder = _FakeLadder({
        _AVAIL + "20200101": (
            '{"archived_snapshots": {"closest": {"available": true, "status": "200", '
            '"timestamp": "20200101003432", '
            '"url": "http://web.archive.org/web/20200101003432/https://www.python.org/"}}}'
        ),
    })
    sdk._get_fetch_ladder = lambda: ladder
    got = await sdk.wayback_snapshot("https://www.python.org/", "20200101")
    assert got["available"] is True
    assert got["resolved_by"] == "availability_api"
    assert got["snapshot_timestamp"] == "20200101003432"
    assert ladder.requested[0].startswith("http://web.archive.org/web/")


@pytest.mark.asyncio
async def test_wayback_snapshot_reports_a_gap_instead_of_inventing_one(sdk):
    sdk._get_fetch_ladder = lambda: _FakeLadder({
        _AVAIL + "18000101": '{"archived_snapshots": {}}',
    })
    got = await sdk.wayback_snapshot("https://www.python.org/", "18000101")
    assert got["available"] is False
    assert "no wayback capture" in got["error"]


class _FlakyLadder:
    """archive.org's availability API, as MEASURED: the same request answered
    with an empty body, then a non-JSON body, then the real JSON."""

    def __init__(self, final):
        self.final = final
        self.calls = 0

    async def fetch_document(self, url, *, sdk=None, authenticated=False, skip_cache=False):
        if url.startswith("http://web.archive.org/web/"):
            return None  # the direct capture URL serves nothing in this scenario
        self.calls += 1
        bodies = ['{"archived_snapshots": {}}', "<html>slow down</html>", self.final]
        body = bodies[min(self.calls, len(bodies)) - 1]

        class _R:
            markdown = body
            provenance = type("P", (), {"method": "static", "source_url": url,
                                        "status": 200})()
        return _R()


@pytest.mark.asyncio
async def test_wayback_reasks_an_api_that_contradicts_itself(sdk, monkeypatch):
    monkeypatch.setattr("hydra_aci.sdk._WAYBACK_RETRY_SECONDS", 0)
    ladder = _FlakyLadder(
        '{"archived_snapshots": {"closest": {"available": true, '
        '"timestamp": "20200101003432", "url": "http://wb/2020/py"}}}'
    )
    sdk._get_fetch_ladder = lambda: ladder
    got = await sdk.wayback_snapshot("https://www.python.org/", "20200101")
    assert got["available"] is True
    assert got["attempts"] == 3
    assert got["snapshot_url"] == "http://wb/2020/py"


@pytest.mark.asyncio
async def test_wayback_compare_diffs_two_fixed_points_in_time(sdk):
    ladder = _FakeLadder(
        {
            _CAPTURE.format(ts="20200101"): "archived 2020 body",
            _CAPTURE.format(ts="20240101"): "archived 2024 body",
        },
        served_as={
            _CAPTURE.format(ts="20200101"): "http://wb/2020/py",
            _CAPTURE.format(ts="20240101"): "http://wb/2024/py",
        },
    )
    sdk._get_fetch_ladder = lambda: ladder
    sdk.bodies["http://wb/2020/py"] = ("Latest: Python 3.8\n", "ladder:static")
    sdk.bodies["http://wb/2024/py"] = ("Latest: Python 3.12\n", "ladder:static")

    result = await sdk.wayback_compare("https://www.python.org/", "20200101", "20240101")
    assert result["compared"] is True
    assert result["identical"] is False
    assert "3.8" in result["diff"] and "3.12" in result["diff"]
    assert all(skip is True for skip in ladder.skip_cache_seen), (
        "a change-watcher must never be answered from its own cache"
    )


@pytest.mark.asyncio
async def test_wayback_compare_refuses_when_one_side_is_missing(sdk):
    sdk._get_fetch_ladder = lambda: _FakeLadder(
        {_CAPTURE.format(ts="20200101"): "archived 2020 body"},
        served_as={_CAPTURE.format(ts="20200101"): "http://wb/2020/py"},
    )
    sdk.bodies["http://wb/2020/py"] = ("body", "ladder:static")
    result = await sdk.wayback_compare("https://www.python.org/", "20200101", "17000101")
    assert result["compared"] is False
    assert "no capture" in result["reason"]
