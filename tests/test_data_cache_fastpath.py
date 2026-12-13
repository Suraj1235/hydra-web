"""
tests/test_data_cache_fastpath.py — Task 13b: close the amortized-speed gap.

Prior to this task, ``FetchLadder._from_cache`` was a real, freshness-gated
rung (Task 13 Wave 1), but nothing ever POPULATED
``KnowledgeArchive.content_snapshots`` except the unrelated ``diff()`` path
-- so a plain repeat ``scrape()``/``extract()`` of the same URL never hit
the cache rung in practice. These tests pin, against a real
``benchmarks.refapp.server.ReferenceApp`` (loopback-only, ephemeral port,
same pattern as ``tests/test_data_fetch_ladder.py`` /
``tests/probe/test_probe_wiring.py``):

    (a) a repeat ``scrape()`` of the same URL populates the cache on the
        first (cold) call and SERVES from it on the second (warm) call --
        ``provenance.method == "cache"``, ``browser_launched is False``,
        content still present.
    (b) the freshness gate still holds: once the stored snapshot is aged
        past its TTL, a repeat scrape does NOT serve the (possibly) stale
        cache -- it re-fetches (Task 12's ``FreshnessChecker`` contract is
        never bypassed by this task's cache-populate change).
    (c) an authenticated scrape never populates the cache (no cross-tenant/
        secret leak risk), and the redaction guard
        (``KnowledgeArchive._memory_payload_has_secret``) independently
        refuses to persist secret-looking content even if asked to.
    (d) ``extract()``'s validate -> coerce -> retry-once -> honest-partial
        orchestration (sdk.py's C-F6 LLM rung) is exercised end to end with
        a real LLM double: a first schema-nonconformant response followed
        by a conformant retry succeeds; a persistently nonconformant LLM
        yields an honest partial, never a fabricated field.
"""

from __future__ import annotations

import socket
import urllib.parse

import pytest

from benchmarks.refapp.server import ReferenceApp
from hydra_aci.config import HydraConfig
from hydra_aci.egress import EgressGrant, EgressPolicy
from hydra_aci.sdk import HydraSDK


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _loopback_sdk(tmp_path, **config_overrides) -> HydraSDK:
    """A real ``HydraSDK`` configured for the loopback-only refapp fixture,
    with a hermetic per-test archive DB and the warm-mount freshness
    checker enabled (required for ``FetchLadder._from_cache`` to ever
    fire -- see ``hydra_aci/data/fetch_ladder.py``'s module docstring).

    See ``tests/test_data_fetch_ladder.py::_loopback_sdk`` for why every one
    of the compliance seams below (egress grant, ``respect_robots=False``,
    camouflage factory) is needed to unblock a real loopback fetch/browser
    fallback in this fixture.
    """
    config = HydraConfig(
        respect_robots=False,
        archive_db_path=tmp_path / "archive.db",
        archive_warm_mount_revalidate=True,
        **config_overrides,
    )
    sdk = HydraSDK(config=config)
    sdk.egress_policy = EgressPolicy(grant=EgressGrant.from_values(hosts=["127.0.0.1"]))
    sdk.executor.egress_policy = sdk.egress_policy
    from hydra_aci.heads.head5_camouflage import BiometricCamouflage

    sdk._camouflage_factory = lambda: BiometricCamouflage(egress_policy=sdk.egress_policy)
    return sdk


@pytest.fixture
def refapp():
    app = ReferenceApp()
    base_url = app.start(port=_free_port())
    try:
        yield base_url
    finally:
        app.stop()


# ---------------------------------------------------------------------------
# (a) repeat scrape populates + serves the fresh-gated cache
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_repeat_scrape_populates_then_serves_the_content_cache(refapp, tmp_path):
    sdk = _loopback_sdk(tmp_path)
    formats = ("markdown", "links", "metadata")

    first = await sdk.scrape(f"{refapp}/products", formats=formats)
    assert first["provenance"]["method"] in ("static", "api")
    assert first["browser_launched"] is False
    assert "Products" in first["markdown"]

    second = await sdk.scrape(f"{refapp}/products", formats=formats)
    assert second["provenance"]["method"] == "cache"
    assert second["browser_launched"] is False
    assert "Products" in second["markdown"]


# ---------------------------------------------------------------------------
# (b) freshness gate holds: an aged snapshot is never served as fresh
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_aged_cache_entry_is_not_served_stale(refapp, tmp_path):
    sdk = _loopback_sdk(tmp_path)
    domain = urllib.parse.urlparse(refapp).netloc
    formats = ("markdown", "links", "metadata")

    first = await sdk.scrape(f"{refapp}/products", formats=formats)
    assert first["provenance"]["method"] in ("static", "api")

    # Sanity: within the TTL window, a repeat scrape DOES hit the cache.
    second = await sdk.scrape(f"{refapp}/products", formats=formats)
    assert second["provenance"]["method"] == "cache"

    # Age the stored snapshot's updated_at far past the DOM TTL window --
    # simulating "this snapshot might be stale" -- by rewriting the
    # timestamp directly in the archive (no mocking of the freshness gate
    # itself: the real FreshnessChecker/HttpxConditionalProbe still runs).
    with sdk.archive._get_connection() as conn:
        with conn:
            conn.execute(
                "UPDATE content_snapshots SET updated_at = ? WHERE domain = ?",
                ("2000-01-01 00:00:00", domain),
            )

    third = await sdk.scrape(f"{refapp}/products", formats=formats)
    assert third["provenance"]["method"] != "cache"
    # Still browserless -- the ladder's static rung re-serves it.
    assert third["browser_launched"] is False


# ---------------------------------------------------------------------------
# (c) authenticated / secret-bearing content is never cached cross-tenant
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_authenticated_scrape_never_populates_the_content_cache(refapp, tmp_path):
    sdk = _loopback_sdk(tmp_path)
    domain = urllib.parse.urlparse(refapp).netloc

    result = await sdk.scrape(f"{refapp}/products", authenticated=True)

    # Authenticated scrapes skip the structured-first ladder fast path
    # entirely (sdk.py's scrape() gate) -- always the full browser flow.
    assert result["browser_launched"] is True
    assert sdk.archive.get_content_snapshot(domain) is None


def test_cache_populate_refuses_secret_bearing_content(tmp_path):
    sdk = _loopback_sdk(tmp_path)

    sdk._cache_scrape_snapshot(
        "https://example.com/account", "Authorization: Bearer sk_live_abcdef123"
    )

    assert sdk.archive.get_content_snapshot("example.com") is None


def test_cache_populate_refuses_authenticated_content(tmp_path):
    """Task 17: ``_cache_scrape_snapshot(authenticated=True)`` never persists,
    even when the content itself looks perfectly innocuous and the config
    gate is left at its default (True) -- the belt-and-suspenders auth guard
    fires unconditionally, independent of the secret-content heuristic.
    """
    sdk = _loopback_sdk(tmp_path)

    sdk._cache_scrape_snapshot(
        "https://example.com/account",
        "Plain public product page content.",
        authenticated=True,
    )

    assert sdk.archive.get_content_snapshot("example.com") is None


def test_cache_populate_respects_the_config_gate(tmp_path):
    sdk = _loopback_sdk(tmp_path, archive_cache_scrapes=False)

    sdk._cache_scrape_snapshot("https://example.com/", "Plain public product page content.")

    assert sdk.archive.get_content_snapshot("example.com") is None


# ---------------------------------------------------------------------------
# (d) extract()'s validate -> coerce -> retry-once -> honest-partial
# ---------------------------------------------------------------------------

_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "price": {"type": "number"}},
    "required": ["title", "price"],
}


@pytest.mark.asyncio
async def test_extract_retries_once_then_returns_the_conformant_result(refapp, tmp_path, monkeypatch):
    import hydra_aci.llm_policy as llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: True)

    responses = iter(
        [
            '{"title": "Widget"}',  # nonconformant: missing required "price"
            '{"title": "Widget", "price": 9.99}',  # conformant retry
        ]
    )
    calls = []

    def fake_call_llm(prompt):
        calls.append(prompt)
        return next(responses)

    monkeypatch.setattr(llm_policy, "_call_llm", fake_call_llm)

    sdk = _loopback_sdk(tmp_path)
    result = await sdk.extract(f"{refapp}/products", _SCHEMA)

    assert len(calls) == 2
    assert result["title"] == "Widget"
    assert result["price"] == 9.99


@pytest.mark.asyncio
async def test_extract_persistent_nonconformance_is_an_honest_partial(refapp, tmp_path, monkeypatch):
    import hydra_aci.llm_policy as llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: True)

    calls = []

    def fake_call_llm(prompt):
        calls.append(prompt)
        return '{"title": "Widget"}'  # always missing "price" -- never conforms

    monkeypatch.setattr(llm_policy, "_call_llm", fake_call_llm)

    sdk = _loopback_sdk(tmp_path)
    result = await sdk.extract(f"{refapp}/products", _SCHEMA)

    # Exactly one retry -- never more -- and the result is the original
    # best-effort extraction, never a fabricated "price".
    assert len(calls) == 2
    assert result["title"] == "Widget"
    assert "price" not in result
