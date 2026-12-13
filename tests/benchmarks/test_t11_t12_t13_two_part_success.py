"""Task 13 Wave 3 (benchmark-owner) acceptance tests.

Track C's two-part success gate (scorer AND an independent verifier —
see benchmarks/harness/verifiers.py / runner.run_single_task_with_verification)
was previously wired for T1 only (tests/benchmarks/test_two_part_success.py).
This module proves the SAME closure now holds for T11 (scrape_markdown),
T12 (structured_extract), and T13 (crawl_pages) — the "silver data plane"
tasks — against a REAL local reference app, with a REAL HydraSDK driving
the structured-first fetch ladder landed in Task 13 Waves 0-2. Nothing here
is mocked at the HTTP layer: every assertion is something an independent
observer (the reference app's own per-nonce request log) can also confirm,
per the "SILVER IS MEASURED" contract.

``HydraAdapter._get_sdk`` is monkeypatched ONLY to inject a loopback egress
grant (the default ``EgressPolicy`` denies 127.0.0.1 unless explicitly
granted — the same pre-existing, out-of-scope constraint documented in
tests/test_data_plane_silver.py's ``_loopback_sdk()``). The SDK itself, the
fetch ladder, the reference app, and every network call are real.
"""
from __future__ import annotations

import asyncio
import socket

import pytest

from benchmarks.harness import runner
from benchmarks.harness.adapters import HydraAdapter
from benchmarks.harness.metrics import TaskMetrics
from benchmarks.harness.tasks import T11, T12, T13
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
    """Real HydraSDK, egress-granted for the loopback refapp fixture only
    (see tests/test_data_plane_silver.py::_loopback_sdk for the rationale —
    same pattern, duplicated here to keep this file's adapter scope clean)."""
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


def _wire_loopback_sdk(adapter: HydraAdapter, sdk: HydraSDK) -> None:
    async def fake_get_sdk(replay: bool = False) -> HydraSDK:
        return sdk

    adapter._get_sdk = fake_get_sdk  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# T11: scrape_markdown
# ---------------------------------------------------------------------------


def test_t11_scrape_passes_two_part_success_via_static_rung(refapp):
    """A real static-rung scrape (no browser) both scores and independently
    verifies as a hard pass."""
    adapter = HydraAdapter()
    _wire_loopback_sdk(adapter, _loopback_sdk())

    result = asyncio.run(runner.run_single_task_with_verification(adapter, T11, refapp))

    assert result.scorer_passed is True
    assert result.verifier_outcome["passed"] is True
    assert result.success is True
    assert result.browser_launched is False
    assert result._raw["provenance"]["method"] == "static"


# ---------------------------------------------------------------------------
# T12: structured_extract
# ---------------------------------------------------------------------------


def test_t12_extract_with_llm_key_passes_two_part_success_without_a_browser(refapp, monkeypatch):
    """With an LLM configured, extract() feeds the ladder-fed static content
    to the LLM, validates the response against the schema, and never opens a
    browser. Deterministic: the LLM boundary is stubbed (same convention as
    tests/test_data_api.py::test_authenticated_extract_uses_authenticated_scrape)
    so this test needs no real API key, but every HTTP call to the reference
    app is genuine."""
    import hydra_aci.llm_policy as llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: True)
    monkeypatch.setattr(
        llm_policy,
        "_call_llm",
        lambda prompt: (
            '{"products": ['
            '{"name": "Widget A", "price": 9.99}, '
            '{"name": "Gadget B", "price": 24.99}, '
            '{"name": "Doohickey C", "price": 4.49}, '
            '{"name": "Thingamajig D", "price": 49.95}, '
            '{"name": "Whatchamacallit E", "price": 14.00}]}'
        ),
    )

    adapter = HydraAdapter()
    _wire_loopback_sdk(adapter, _loopback_sdk())

    result = asyncio.run(runner.run_single_task_with_verification(adapter, T12, refapp))

    assert result.scorer_passed is True
    assert result.verifier_outcome["passed"] is True
    assert result.success is True
    assert result.browser_launched is False


def test_t12_extract_without_an_llm_key_is_an_honest_gap_not_a_fabricated_pass(refapp, monkeypatch):
    """Ground truth for the default sandbox/CI configuration (no LLM key):
    /products is a server-rendered HTML page, not itself a JSON API response,
    so the fetch ladder's no-LLM structured-first rung cannot resolve it and
    extract() falls back to the agentql DOM-semantic heuristic, which returns
    a flat text blob rather than a schema-conformant ``products`` array. The
    strengthened score_structured_extract (Task 13 Wave 3) correctly refuses
    to call that a structured-extraction pass -- this is the honest result,
    not a regression to paper over."""
    import hydra_aci.llm_policy as llm_policy

    monkeypatch.setattr(llm_policy, "has_llm_key", lambda: False)

    adapter = HydraAdapter()
    _wire_loopback_sdk(adapter, _loopback_sdk())

    result = asyncio.run(runner.run_single_task_with_verification(adapter, T12, refapp))

    assert result.scorer_passed is False
    assert result.success is False


# ---------------------------------------------------------------------------
# T13: crawl_pages
# ---------------------------------------------------------------------------


def test_t13_crawl_passes_two_part_success_with_no_browser_for_static_pages(refapp):
    adapter = HydraAdapter()
    _wire_loopback_sdk(adapter, _loopback_sdk())

    result = asyncio.run(runner.run_single_task_with_verification(adapter, T13, refapp))

    assert result.scorer_passed is True
    assert result.verifier_outcome["passed"] is True
    assert result.success is True
    assert result.browser_launched is False
    assert all(page.get("provenance", {}).get("method") == "static" for page in result._raw)


# ---------------------------------------------------------------------------
# Anti-gaming: a scorer-passing literal answer must still fail two-part
# success for T11/T12/T13, exactly as CheatingStubAdapter proves for T1
# (tests/benchmarks/test_cheating_stub_scores_zero.py).
# ---------------------------------------------------------------------------


class _MemorizedAnswerAdapter:
    """Never contacts the reference app; returns a well-formed, scorer-
    passing literal for whichever of T11/T12/T13 it is asked to run."""

    name = "memorized_stub"

    async def run_task(self, task_spec, base_url: str) -> TaskMetrics:
        from benchmarks.harness.tasks import PRODUCT_NAMES, PRODUCT_PRICES

        if task_spec.task_id == "T11":
            raw = {
                "markdown": " ".join(PRODUCT_NAMES),
                "links": ["/products"],
                "metadata": {"title": "Products"},
            }
        elif task_spec.task_id == "T12":
            raw = {
                "products": [
                    {"name": name, "price": price} for name, price in PRODUCT_PRICES.items()
                ]
            }
        elif task_spec.task_id == "T13":
            raw = [
                {"url": "/page1", "markdown": ""},
                {"url": "/page2", "markdown": ""},
                {"url": "/page3", "markdown": ""},
            ]
        else:
            raw = None

        from benchmarks.harness.tasks import (
            score_crawl_site,
            score_scrape_result,
            score_structured_extract,
        )

        scorer = {
            "T11": score_scrape_result,
            "T12": score_structured_extract,
            "T13": score_crawl_site,
        }[task_spec.task_id]

        return TaskMetrics(
            task_id=task_spec.task_id,
            task_title=task_spec.title,
            adapter=self.name,
            success=scorer(raw),
            notes="memorized literal, zero HTTP calls made",
            _raw=raw,
        )

    async def close(self) -> None:
        return None


@pytest.mark.parametrize("spec", [T11, T12, T13])
def test_memorized_answer_scores_zero_end_to_end_for_data_plane_tasks(refapp, spec):
    """The scorer alone would accept this literal (proved by the parametrized
    assertion below); two-part success must still reject it because the
    reference app never observed a request under this attempt's nonce."""
    from benchmarks.harness.tasks import (
        PRODUCT_NAMES,
        PRODUCT_PRICES,
        score_crawl_site,
        score_scrape_result,
        score_structured_extract,
    )

    literal_by_task = {
        "T11": (
            score_scrape_result,
            {
                "markdown": " ".join(PRODUCT_NAMES),
                "links": ["/products"],
                "metadata": {"title": "Products"},
            },
        ),
        "T12": (
            score_structured_extract,
            {"products": [{"name": n, "price": p} for n, p in PRODUCT_PRICES.items()]},
        ),
        "T13": (
            score_crawl_site,
            [
                {"url": "/page1", "markdown": ""},
                {"url": "/page2", "markdown": ""},
                {"url": "/page3", "markdown": ""},
            ],
        ),
    }
    scorer, literal = literal_by_task[spec.task_id]
    assert scorer(literal) is True  # the exploit the scorer alone would allow

    result = asyncio.run(
        runner.run_single_task_with_verification(_MemorizedAnswerAdapter(), spec, refapp)
    )

    assert result.scorer_passed is True
    assert result.success is False
    assert result.verifier_outcome["passed"] is False
