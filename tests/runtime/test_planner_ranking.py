from __future__ import annotations

import hashlib
from typing import Any

import pytest

from hydra_aci.capabilities import (
    CapabilitySource,
    CostEstimate,
    TrustLevel,
    VerifierDescriptor,
)
from hydra_aci.runtime.bindings import (
    BrowserBinding,
    ExecutableCapability,
    StaticBinding,
    descriptor_for_binding,
)
from hydra_aci.runtime.planner import plan_execution
from hydra_aci.runtime.registry import CapabilityRegistry
from hydra_aci.runtime.route import FallbackReason
from hydra_aci.side_effects import SideEffect


def _fingerprint(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _entry(
    name: str,
    *,
    intent_tags: tuple[str, ...] = ("find", "invoice"),
    source: CapabilitySource = CapabilitySource.API,
    trust: TrustLevel = TrustLevel.TRUSTED,
    side_effect: SideEffect = SideEffect.READ_ONLY,
    confidence: float = 0.8,
    cost: CostEstimate | None = None,
    verifier: VerifierDescriptor | None = None,
    browser: bool = False,
) -> ExecutableCapability:
    binding = (
        BrowserBinding(
            action="extract_content",
            semantic_target={"role": "region", "name": name},
            selector=f"#{name}",
        )
        if browser
        else StaticBinding(data={"name": name}, source_fingerprint=_fingerprint(name))
    )
    descriptor = descriptor_for_binding(
        binding,
        namespace="fixture",
        name=f"fixture__{name}",
        description=" ".join(intent_tags),
        source=source,
        origin="https://example.com",
        side_effect=side_effect,
        trust=trust,
        confidence=confidence,
        intent_tags=intent_tags,
        cost=cost,
        verifier=verifier,
    )
    return ExecutableCapability(descriptor=descriptor, binding=binding)


def _primary_name(*entries: ExecutableCapability, goal: str = "find invoice") -> str:
    plan = plan_execution(CapabilityRegistry.build(entries), goal)
    assert plan.primary is not None
    return plan.primary.capability_name


def test_relevance_threshold_is_applied_before_structured_source_priority() -> None:
    irrelevant_api = _entry(
        "weather_api",
        intent_tags=("weather", "forecast"),
        source=CapabilitySource.OPENAPI,
        trust=TrustLevel.VERIFIED,
        confidence=1.0,
        verifier=VerifierDescriptor(type="schema", checks=("output", "status")),
    )
    relevant_browser = _entry(
        "invoice_browser",
        source=CapabilitySource.DOM,
        trust=TrustLevel.DISCOVERED,
        confidence=0.4,
        browser=True,
    )

    plan = plan_execution(
        CapabilityRegistry.build((irrelevant_api, relevant_browser)),
        "find invoice",
    )

    assert plan.primary is not None
    assert plan.primary.capability_id == relevant_browser.descriptor.capability_id
    assert len(plan.rejections) == 1
    assert plan.rejections[0].route.capability_id == irrelevant_api.descriptor.capability_id
    assert plan.rejections[0].reason is FallbackReason.GOAL_MISMATCH


def test_one_step_of_a_long_multistep_goal_is_not_rejected_by_goal_length() -> None:
    upload = _entry(
        "upload_file",
        intent_tags=("upload", "local", "file", "pdf"),
        source=CapabilitySource.DOM,
        side_effect=SideEffect.MUTATING,
        verifier=VerifierDescriptor(
            type="postcondition", checks=("file_count_at_least",)
        ),
        browser=True,
    )
    goal = (
        "At https://www.ilovepdf.com/compress_pdf, upload the local PDF file at "
        "C:/tmp/hydra-c26-compressible.pdf, keep recommended compression selected, "
        "click Compress PDF, wait for processing, download the result, and report "
        "the output path and before and after sizes."
    )

    plan = plan_execution(CapabilityRegistry.build((upload,)), goal)

    assert plan.primary is not None
    assert plan.primary.capability_id == upload.descriptor.capability_id


@pytest.mark.parametrize(
    ("better", "worse"),
    [
        (
            {"verifier": VerifierDescriptor(type="schema", checks=("status", "output"))},
            {"verifier": VerifierDescriptor(type="schema", checks=("status",))},
        ),
        (
            {"trust": TrustLevel.VERIFIED},
            {"trust": TrustLevel.DISCOVERED},
        ),
        (
            {
                "side_effect": SideEffect.READ_ONLY,
                "verifier": VerifierDescriptor(type="postcondition", checks=("state",)),
            },
            {
                "side_effect": SideEffect.MUTATING,
                "verifier": VerifierDescriptor(type="postcondition", checks=("state",)),
            },
        ),
        (
            {"confidence": 0.95},
            {"confidence": 0.55},
        ),
        (
            {"cost": CostEstimate(requests=1, bytes=100, latency_ms=100)},
            {"cost": CostEstimate(requests=2, bytes=100, latency_ms=100)},
        ),
        (
            {"cost": CostEstimate(requests=1, bytes=100, latency_ms=100)},
            {"cost": CostEstimate(requests=1, bytes=100, latency_ms=500)},
        ),
        (
            {"source": CapabilitySource.API},
            {"source": CapabilitySource.DOM},
        ),
    ],
    ids=(
        "verifier-strength",
        "trust",
        "side-effect-safety",
        "confidence",
        "cost",
        "latency",
        "structured-source",
    ),
)
def test_pairwise_ranking_dimensions_prefer_safer_stronger_routes(
    better: dict[str, Any],
    worse: dict[str, Any],
) -> None:
    better_name = "safe1" if "side_effect" in better else "better"
    worse_name = "write1" if "side_effect" in worse else "worse"
    better_entry = _entry(better_name, **better)
    worse_entry = _entry(worse_name, **worse)

    assert _primary_name(worse_entry, better_entry) == f"fixture__{better_name}"
    assert _primary_name(better_entry, worse_entry) == f"fixture__{better_name}"


def test_relevance_is_the_first_ranking_dimension() -> None:
    relevant = _entry(
        "relevant",
        intent_tags=("find", "invoice"),
        trust=TrustLevel.DISCOVERED,
        confidence=0.3,
    )
    partial = _entry(
        "partial",
        intent_tags=("find",),
        trust=TrustLevel.VERIFIED,
        confidence=1.0,
        verifier=VerifierDescriptor(type="schema", checks=("status", "output")),
    )

    assert _primary_name(partial, relevant) == "fixture__relevant"


def test_strong_verifier_type_outranks_many_weak_checks() -> None:
    schema = _entry(
        "schema",
        verifier=VerifierDescriptor(type="schema", checks=("output",)),
    )
    generic = _entry(
        "generic",
        verifier=VerifierDescriptor(
            type="custom",
            checks=("a", "b", "c", "d"),
        ),
    )

    assert _primary_name(generic, schema) == "fixture__schema"


def test_browser_cannot_be_primary_while_a_sufficient_structured_route_exists() -> None:
    structured = _entry(
        "structured",
        intent_tags=("invoice",),
        source=CapabilitySource.EMBEDDED_DATA,
        trust=TrustLevel.DISCOVERED,
        confidence=0.3,
    )
    browser = _entry(
        "browser",
        source=CapabilitySource.DOM,
        trust=TrustLevel.VERIFIED,
        confidence=1.0,
        verifier=VerifierDescriptor(type="schema", checks=("status", "output")),
        browser=True,
    )

    plan = plan_execution(
        CapabilityRegistry.build((browser, structured)),
        "find invoice",
    )

    assert plan.primary is not None
    assert plan.primary.capability_id == structured.descriptor.capability_id
    assert plan.fallbacks[0].capability_id == browser.descriptor.capability_id


def test_every_structured_fallback_precedes_every_browser_fallback() -> None:
    structured_a = _entry(
        "structured_a",
        intent_tags=("invoice",),
        source=CapabilitySource.API,
    )
    structured_b = _entry(
        "structured_b",
        intent_tags=("invoice",),
        source=CapabilitySource.EMBEDDED_DATA,
    )
    browser_a = _entry(
        "browser_a",
        source=CapabilitySource.DOM,
        browser=True,
    )
    browser_b = _entry(
        "browser_b",
        source=CapabilitySource.DOM,
        browser=True,
    )

    plan = plan_execution(
        CapabilityRegistry.build(
            (browser_a, structured_a, browser_b, structured_b)
        ),
        "find invoice",
    )

    assert {route.capability_id for route in plan.ordered_routes[:2]} == {
        structured_a.descriptor.capability_id,
        structured_b.descriptor.capability_id,
    }


def test_equal_scores_are_deterministic_across_registry_input_order() -> None:
    alpha = _entry("alpha")
    beta = _entry("beta")

    forward = plan_execution(CapabilityRegistry.build((alpha, beta)), "find invoice")
    reverse = plan_execution(CapabilityRegistry.build((beta, alpha)), "find invoice")

    assert forward == reverse
