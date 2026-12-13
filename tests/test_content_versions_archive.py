"""C-ARCHIVE (Ruling 7): a PERMANENT, append-only content archive.

MEASURED PREMISE (before this existed), against `content_snapshots`:

    A. rows after 3 captures of ONE url: 1  [('version THREE', '.../pricing')]
    B. rows after capturing a SECOND url on the same domain: 1  [('careers ...')]
    C. can we recall 'version ONE'? False
    D. content_snapshots in _TTL_PRUNED_MEMORY_TABLES: True
    E. snapshots after TTL prune(1s): 0
    F. archive has a versions API? []

So WATCH-16 (permanent archive), WATCH-13 (changelog) and WATCH-42
(point-in-time recall) were arithmetically impossible there: the table is
``PRIMARY KEY(tenant, domain)`` written ``INSERT OR REPLACE`` and is TTL-pruned.
These tests pin the new ``content_versions`` table instead -- one row per
(tenant, url, content_hash), never TTL-pruned, capped by an explicit,
*reported* retention policy.
"""

import os
import sqlite3
import time

import pytest

from hydra_aci.heads.head8_archive import (
    KnowledgeArchive,
    MAX_PINNED_VERSIONS_PER_TENANT,
    MAX_VERSIONS_PER_URL,
    TRIVIAL_CHANGE_RATIO,
    describe_change,
    semantic_text,
)

URL = "https://example.com/pricing"
OTHER = "https://example.com/careers"


def _archive(tmp_path) -> KnowledgeArchive:
    return KnowledgeArchive(db_path=os.path.join(str(tmp_path), "versions.db"))


def _t(n: int) -> str:
    """A deterministic captured_at, n seconds after 2026-01-01T00:00:00Z."""
    mm, ss = divmod(n, 60)
    hh, mm = divmod(mm, 60)
    return f"2026-01-01T{hh:02d}:{mm:02d}:{ss:02d}.000000+00:00"


# ---------------------------------------------------------------------------
# (a) three bodies for one URL -> three rows, newest first; a fourth capture
#     does not destroy the first.
# ---------------------------------------------------------------------------
def test_three_bodies_for_one_url_keep_three_versions_newest_first(tmp_path):
    arc = _archive(tmp_path)
    for i, body in enumerate(("one", "two", "three")):
        arc.record_content_version(URL, body, captured_at=_t(i))

    versions = arc.list_content_versions(URL)
    assert [v["content_text"] for v in versions] == ["three", "two", "one"]

    arc.record_content_version(URL, "four", captured_at=_t(3))
    versions = arc.list_content_versions(URL)
    assert [v["content_text"] for v in versions] == ["four", "three", "two", "one"]
    assert versions[-1]["content_text"] == "one", "the first capture must survive"


def test_recapturing_an_unchanged_body_costs_zero_rows(tmp_path):
    arc = _archive(tmp_path)
    first = arc.record_content_version(URL, "same", captured_at=_t(0))
    again = arc.record_content_version(URL, "same", captured_at=_t(5))
    assert first["recorded"] is True
    assert again["recorded"] is False
    assert len(arc.list_content_versions(URL)) == 1
    # ...but the re-observation IS recorded, so "we checked and nothing changed"
    # is distinguishable from "we never checked".
    assert arc.list_content_versions(URL)[0]["last_seen_at"] == _t(5)


# ---------------------------------------------------------------------------
# (b) two URLs on one domain keep independent baselines (today the second
#     evicts the first).
# ---------------------------------------------------------------------------
def test_two_urls_on_one_domain_keep_independent_baselines(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version(URL, "pricing body", captured_at=_t(0))
    arc.record_content_version(OTHER, "careers body", captured_at=_t(1))

    assert [v["content_text"] for v in arc.list_content_versions(URL)] == ["pricing body"]
    assert [v["content_text"] for v in arc.list_content_versions(OTHER)] == ["careers body"]


def test_a_trailing_slash_is_the_same_page(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version("https://example.com/pricing", "body", captured_at=_t(0))
    arc.record_content_version("https://example.com/pricing/#top", "body2", captured_at=_t(1))
    assert len(arc.list_content_versions(URL)) == 2


# ---------------------------------------------------------------------------
# (c) point-in-time recall between two captures returns the FIRST text.
# ---------------------------------------------------------------------------
def test_point_in_time_recall_returns_the_version_live_at_that_moment(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version(URL, "january body", captured_at="2026-01-01T00:00:00.000000+00:00")
    arc.record_content_version(URL, "march body", captured_at="2026-03-01T00:00:00.000000+00:00")

    hit = arc.content_version_at(URL, "2026-02-01T00:00:00+00:00")
    assert hit is not None
    assert hit["content_text"] == "january body"

    assert arc.content_version_at(URL, "2026-04-01T00:00:00+00:00")["content_text"] == "march body"
    assert arc.content_version_at(URL, "2025-12-31T00:00:00+00:00") is None


# ---------------------------------------------------------------------------
# (d) content_versions survives a TTL prune that empties site_profiles.
# ---------------------------------------------------------------------------
def test_ttl_prune_empties_profiles_but_never_the_archive(tmp_path):
    arc = _archive(tmp_path)
    arc.save_profile(
        domain="example.com", fingerprint_hash="", axtree={}, jit_tools=[],
        discovered_apis=[], content_text="cached body", content_url=URL,
    )
    arc.record_content_version(URL, "archived body")
    # CURRENT_TIMESTAMP has one-second resolution, so the wait must clear the
    # TTL by more than one whole second for the sweep to see the row as stale.
    time.sleep(2.2)
    arc.prune(max_profile_age_seconds=1)

    with sqlite3.connect(arc.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM site_profiles").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM content_snapshots").fetchone()[0] == 0
    assert [v["content_text"] for v in arc.list_content_versions(URL)] == ["archived body"]
    assert "content_versions" not in KnowledgeArchive._TTL_PRUNED_MEMORY_TABLES


# ---------------------------------------------------------------------------
# (e) 60 versions with the cap at 50 -> exactly 50, oldest dropped, and the
#     truncation is RECORDED so "permanent" is never claimed falsely.
# ---------------------------------------------------------------------------
def test_version_cap_evicts_oldest_first_and_records_the_truncation(tmp_path):
    arc = _archive(tmp_path)
    assert MAX_VERSIONS_PER_URL == 50
    for i in range(60):
        arc.record_content_version(URL, f"body {i}", captured_at=_t(i))

    versions = arc.list_content_versions(URL)
    assert len(versions) == MAX_VERSIONS_PER_URL
    assert versions[0]["content_text"] == "body 59"
    assert versions[-1]["content_text"] == "body 10"

    history = arc.content_history(URL)
    assert history["versions_truncated"] == 10
    assert history["complete"] is False


def test_pinned_versions_are_exempt_from_eviction(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version(URL, "body 0", captured_at=_t(0), pinned=True)
    for i in range(1, 60):
        arc.record_content_version(URL, f"body {i}", captured_at=_t(i))

    texts = [v["content_text"] for v in arc.list_content_versions(URL)]
    assert "body 0" in texts, "a pinned version must never be evicted"
    assert len(texts) == MAX_VERSIONS_PER_URL


def test_the_table_byte_cap_is_enforced_by_the_sweep(tmp_path, monkeypatch):
    """The per-url cap bounds one page; this bounds the whole archive. It runs
    in prune(), not on every write: LENGTH() over every stored body is a scan
    of the entire archive, and paying it per capture would make the hot path
    cost grow with the history it exists to keep."""
    import hydra_aci.heads.head8_archive as archive_module

    monkeypatch.setattr(archive_module, "MAX_VERSION_TABLE_BYTES", 2000)
    arc = _archive(tmp_path)
    for i in range(10):
        arc.record_content_version(f"https://example.com/p{i}", "x" * 500, captured_at=_t(i))

    with sqlite3.connect(arc.db_path) as conn:
        before = conn.execute(
            "SELECT SUM(LENGTH(content_text)) FROM content_versions"
        ).fetchone()[0]
    assert before == 5000, "the write path must not pay for the table-wide scan"

    arc.prune()
    with sqlite3.connect(arc.db_path) as conn:
        after = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(content_text)), 0) FROM content_versions"
        ).fetchone()[0]
        survivors = [
            row[0] for row in conn.execute(
                "SELECT url FROM content_versions ORDER BY captured_at ASC"
            ).fetchall()
        ]
    assert after <= 2000
    assert survivors == ["https://example.com/p6", "https://example.com/p7",
                         "https://example.com/p8", "https://example.com/p9"], (
        "eviction must be oldest-first across the whole table"
    )


def test_pin_cap_is_refused_loudly(tmp_path):
    arc = _archive(tmp_path)
    assert MAX_PINNED_VERSIONS_PER_TENANT == 1000
    arc.record_content_version(URL, "body", captured_at=_t(0))
    with sqlite3.connect(arc.db_path) as conn:
        conn.execute(
            "UPDATE content_versions SET pinned = 1 WHERE url = ?",
            (URL,),
        )
        # Fake a tenant already at the pin cap.
        for i in range(MAX_PINNED_VERSIONS_PER_TENANT):
            conn.execute(
                "INSERT OR IGNORE INTO content_versions "
                "(tenant, url, captured_at, last_seen_at, content_hash, semantic_hash, "
                " content_text, render, pinned, versions_truncated) "
                "VALUES ('default', ?, ?, ?, ?, ?, ?, 'test', 1, 0)",
                (f"https://pinned.example/{i}", _t(i), _t(i), f"hash{i}", f"sem{i}", "x"),
            )
    with pytest.raises(ValueError, match="pin"):
        arc.pin_content_version(URL, arc.list_content_versions(URL)[0]["content_hash"])


# ---------------------------------------------------------------------------
# (f) a body differing only in a timestamp/nonce is NOT a semantic change --
#     reporting a redesign on every cache-buster is the silent-wrongness
#     failure mode of a watcher.
# ---------------------------------------------------------------------------
def test_a_timestamp_only_change_is_not_a_semantic_change(tmp_path):
    old = "Prices\nPro $20/mo\nGenerated at 2026-01-01T00:00:00Z nonce=8f3c9a1b2d4e6f70\n"
    new = "Prices\nPro $20/mo\nGenerated at 2026-01-02T11:22:33Z nonce=1122334455667788\n"
    assert semantic_text(old) == semantic_text(new)

    change = describe_change(old, new, label="https://example.com/pricing")
    assert change["changed"] is True, "the raw bytes did change"
    assert change["semantic_changed"] is False
    assert change["volatile_only"] is True

    arc = _archive(tmp_path)
    arc.record_content_version(URL, old, captured_at=_t(0))
    second = arc.record_content_version(URL, new, captured_at=_t(1))
    assert second["recorded"] is True, "a new hash is still recorded"
    assert second["semantic_changed"] is False
    assert len(arc.list_content_versions(URL)) == 2


def test_a_real_edit_is_a_semantic_change(tmp_path):
    old = "Prices\nPro $20/mo\nGenerated at 2026-01-01T00:00:00Z\n"
    new = "Prices\nPro $30/mo\nGenerated at 2026-01-02T00:00:00Z\n"
    change = describe_change(old, new, label=URL)
    assert change["semantic_changed"] is True
    assert change["volatile_only"] is False


# ---------------------------------------------------------------------------
# WATCH-28b: trivial tweak vs real redesign -- a REPORTED ratio, never a
# silent judgement.
# ---------------------------------------------------------------------------
def test_change_class_separates_a_tweak_from_a_redesign():
    body = "\n".join(f"line {i}" for i in range(100))
    tweak = body.replace("line 7\n", "line seven\n")
    redesign = "\n".join(f"totally new {i}" for i in range(100))

    t = describe_change(body, tweak, label=URL)
    assert t["change_class"] == "trivial"
    assert 0 < t["change_ratio"] <= TRIVIAL_CHANGE_RATIO
    assert t["change_ratio_threshold"] == TRIVIAL_CHANGE_RATIO

    r = describe_change(body, redesign, label=URL)
    assert r["change_class"] == "redesign"
    assert r["change_ratio"] > TRIVIAL_CHANGE_RATIO

    same = describe_change(body, body, label=URL)
    assert same["change_class"] == "unchanged"
    assert same["change_ratio"] == 0.0


def test_unified_diff_is_labelled_with_the_url_on_both_sides():
    change = describe_change("a\n", "b\n", label=URL)
    assert URL in change["diff"]
    assert "(older)" in change["diff"] and "(newer)" in change["diff"]


# ---------------------------------------------------------------------------
# WATCH-13: a changelog of every change, oldest -> newest.
# ---------------------------------------------------------------------------
def test_changelog_reports_every_change_with_its_diff(tmp_path):
    arc = _archive(tmp_path)
    body = "".join(f"line {i}\n" for i in range(50))
    tweaked = body.replace("line 7\n", "line seven\n")
    rebuilt = "".join(f"brand new {i}\n" for i in range(50))

    arc = _archive(tmp_path)
    arc.record_content_version(URL, body, captured_at=_t(0))
    arc.record_content_version(URL, tweaked, captured_at=_t(1))
    arc.record_content_version(URL, rebuilt, captured_at=_t(2))

    log = arc.content_changelog(URL)
    assert [e["from_captured_at"] for e in log] == [_t(0), _t(1)]
    assert log[0]["change_class"] == "trivial"
    assert log[1]["change_class"] == "redesign"
    assert "-line 7" in log[0]["diff"] and "+line seven" in log[0]["diff"]
    assert all(e["semantic_changed"] is True for e in log)


def test_changelog_of_an_unwatched_url_is_empty_not_invented(tmp_path):
    arc = _archive(tmp_path)
    assert arc.content_changelog("https://example.com/never-seen") == []
    assert arc.content_version_at("https://example.com/never-seen", _t(0)) is None
    assert arc.content_history("https://example.com/never-seen")["versions"] == 0


# ---------------------------------------------------------------------------
# "Forget this domain" must reach the permanent archive too. A promise to
# forget that leaves a permanent history of the same pages is a promise
# broken silently.
# ---------------------------------------------------------------------------
def test_forget_domain_erases_the_permanent_archive_for_that_domain(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version(URL, "pricing body", captured_at=_t(0))
    arc.record_content_version("https://other.example/page", "other body", captured_at=_t(1))
    # A host that merely CONTAINS the domain must survive.
    arc.record_content_version("https://evil-example.com/x", "lookalike", captured_at=_t(2))

    arc.forget_domain("example.com")

    assert arc.list_content_versions(URL) == []
    assert len(arc.list_content_versions("https://other.example/page")) == 1
    assert len(arc.list_content_versions("https://evil-example.com/x")) == 1


def test_forget_domain_leaves_another_tenants_archive_alone(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version(URL, "mine", tenant="a", captured_at=_t(0))
    arc.record_content_version(URL, "theirs", tenant="b", captured_at=_t(1))
    arc.forget_domain("example.com", tenant="a")
    assert arc.list_content_versions(URL, tenant="a") == []
    assert len(arc.list_content_versions(URL, tenant="b")) == 1


# ---------------------------------------------------------------------------
# Renderings: two captures taken through DIFFERENT renderers are not evidence
# of a page change. Saying otherwise would report a redesign every time the
# fetch ladder picks another rung.
# ---------------------------------------------------------------------------
def test_a_rendering_change_is_reported_as_not_comparable(tmp_path):
    arc = _archive(tmp_path)
    arc.record_content_version(URL, "plain body", captured_at=_t(0), render="static")
    arc.record_content_version(URL, "Title: x\n\nplain body", captured_at=_t(1), render="reader_proxy")
    entry = arc.content_changelog(URL)[0]
    assert entry["render_changed"] is True
    assert entry["comparable"] is False
