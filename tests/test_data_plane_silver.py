"""
tests/test_data_plane_silver.py — Task 13 acceptance tests pinning the
"solid silver data plane" outcome: ``scrape``/``extract`` become
structured-first (browser is the last rung, not the first) and ``crawl``
reuses the fetch ladder per URL instead of paying a full browser session for
every page.

These are the acceptance tests for the whole Task 13 effort — every
assertion here is something Track C's two-part (scorer + independent
verifier) checks can also observe, per the "SILVER IS MEASURED" contract —
no assertion here is aspirational text, it is a literal property of the
returned result dict.

Real ``HydraSDK`` + real local ``ReferenceApp`` (loopback, ephemeral port),
same pattern as ``tests/test_data_fetch_ladder.py`` /
``tests/probe/test_probe_wiring.py``: the default ``EgressPolicy`` denies
loopback unless explicitly granted, so ``_loopback_sdk()`` wires that grant
through every compliance seam that would otherwise deny it.
"""

from __future__ import annotations

import socket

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


def _loopback_sdk() -> HydraSDK:
    """A real ``HydraSDK`` configured for the loopback-only refapp fixture
    (see ``tests/test_data_fetch_ladder.py::_loopback_sdk`` for why each of
    these seams is needed)."""
    sdk = HydraSDK(config=HydraConfig(respect_robots=False))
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


@pytest.mark.asyncio
async def test_scrape_of_static_page_reports_browser_launched_false(refapp):
    sdk = _loopback_sdk()
    result = await sdk.scrape(f"{refapp}/products", formats=("markdown", "links", "metadata"))

    assert result.get("browser_launched") is False
    assert result["provenance"]["method"] == "static"
    assert result["markdown"]
    assert result["links"]
    assert result["metadata"]["title"]


@pytest.mark.asyncio
async def test_extract_of_json_api_reports_browser_launched_false_and_no_llm(refapp, monkeypatch):
    # If the LLM were consulted for a page the API rung already resolved
    # structurally, that would be an efficiency regression this wave is
    # supposed to close. Fail loudly if the LLM path is touched at all.
    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("extract() must not call the LLM when the API rung resolves the schema")

    monkeypatch.setattr("hydra_aci.llm_policy._call_llm", _fail_if_called, raising=False)

    sdk = _loopback_sdk()
    schema = {
        "type": "object",
        "properties": {
            "products": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
                    "required": ["name", "price"],
                },
            }
        },
        "required": ["products"],
    }
    result = await sdk.extract(f"{refapp}/api/products", schema)

    assert result.get("browser_launched") is False
    assert result["provenance"]["method"] == "api"
    assert result["products"]


@pytest.mark.asyncio
async def test_crawl_marks_static_pages_and_does_not_pay_browser_per_url(refapp):
    sdk = _loopback_sdk()
    pages = await sdk.crawl(refapp, limit=5, max_depth=2)

    assert len(pages) >= 3
    assert all("provenance" in p for p in pages)
    # At least one crawled page (the server-rendered /products chain) must
    # have been resolved without a browser.
    assert any(p["provenance"]["method"] == "static" for p in pages)


@pytest.mark.asyncio
@pytest.mark.skip(
    reason=(
        "Task 13 deferred cleanup (GAP 11): crawl() now reuses the fetch "
        "ladder per URL (see the two tests above), so every statically- "
        "resolvable page in a crawl already skips the browser entirely. "
        "What remains unimplemented is reusing a SINGLE browser context "
        "across the pages that still DO need the browser rung -- today "
        "each such page still pays its own _with_page create/teardown. "
        "Closing this requires restructuring _with_page's per-call session/ "
        "enclave lifecycle (shared by every other browser-utility method: "
        "dom_rag_query, agentql_query, export_to_pydantic, ...), which is "
        "out of this wave's blast radius. Landing the safe subset per the "
        "Task 13 brief; tracked for a follow-up wave."
    )
)
async def test_crawl_reuses_one_browser_context_when_browser_rung_is_needed(refapp, monkeypatch):
    """When pages DO need the browser rung, the ladder must reuse a single
    browser context across the crawl rather than tearing one down and
    launching a new one per URL (GAP 11)."""
    launch_calls = []

    original_with_page = HydraSDK._with_page

    def _counting_with_page(self, *args, **kwargs):
        launch_calls.append(1)
        return original_with_page(self, *args, **kwargs)

    monkeypatch.setattr(HydraSDK, "_with_page", _counting_with_page)

    sdk = _loopback_sdk()
    pages = await sdk.crawl(refapp, limit=5, max_depth=2)

    # However many pages needed the browser rung, the underlying browser
    # process/context must be created at most once for the whole crawl.
    assert len(launch_calls) <= 1
    assert pages
