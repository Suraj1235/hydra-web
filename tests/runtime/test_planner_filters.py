from __future__ import annotations

from dataclasses import asdict
import hashlib
import json

from hydra_aci.capabilities import (
    AuthRequirement,
    AvailabilityState,
    CapabilitySource,
    FreshnessPolicy,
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
from hydra_aci.runtime.route import FallbackReason, PlanBudget
from hydra_aci.side_effects import SideEffect


def _fingerprint(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _entry(
    name: str,
    *,
    description: str = "Find invoices",
    origin: str = "https://example.com",
    source: CapabilitySource = CapabilitySource.EMBEDDED_DATA,
    availability: AvailabilityState = AvailabilityState.AVAILABLE,
    trust: TrustLevel = TrustLevel.VERIFIED,
    confidence: float = 0.9,
    freshness: FreshnessPolicy | None = None,
    required: tuple[str, ...] = (),
    auth_required: bool = False,
    auth_handles: tuple[str, ...] = (),
    side_effect: SideEffect = SideEffect.READ_ONLY,
    verifier: VerifierDescriptor | None = None,
    browser: bool = False,
) -> ExecutableCapability:
    binding = (
        BrowserBinding(
            action="click",
            semantic_target={"role": "button", "name": name},
            selector=f"#{name}",
        )
        if browser
        else StaticBinding(data={"name": name}, source_fingerprint=_fingerprint(name))
    )
    descriptor = descriptor_for_binding(
        binding,
        namespace="fixture",
        name=f"fixture__{name}",
        description=description,
        source=source,
        origin=origin,
        side_effect=side_effect,
        trust=trust,
        confidence=confidence,
        input_schema={
            "type": "object",
            "properties": {item: {"type": "string"} for item in required},
            "required": list(required),
        },
        intent_tags=("invoice", "find"),
        auth_requirements=(AuthRequirement(kind="oauth2", slot="billing"),)
        if auth_required
        else (),
        freshness=freshness,
        verifier=verifier,
        availability=availability,
    )
    return ExecutableCapability(
        descriptor=descriptor,
        binding=binding,
        auth_handles=auth_handles,
    )


def test_planner_hard_filters_each_ineligible_candidate_with_a_typed_reason() -> None:
    valid = _entry("valid")
    unavailable = _entry("unavailable", availability=AvailabilityState.UNAVAILABLE)
    stale = _entry(
        "stale",
        freshness=FreshnessPolicy(observed_at=10.0, max_age_seconds=5),
    )
    untrusted = _entry("untrusted", trust=TrustLevel.UNTRUSTED)
    out_of_scope = _entry("scope", origin="https://other.example")
    missing_arguments = _entry("arguments", required=("account_id",))
    missing_auth = _entry("auth", auth_required=True)
    policy_denied = _entry("denied")
    irrelevant = _entry(
        "weather",
        description="Read a weather forecast",
    )
    irrelevant = ExecutableCapability(
        descriptor=irrelevant.descriptor.model_copy(update={"intent_tags": ("weather",)}),
        binding=irrelevant.binding,
    )
    low_confidence = _entry("uncertain", confidence=0.1)
    unverifiable = _entry(
        "write",
        side_effect=SideEffect.MUTATING,
        verifier=VerifierDescriptor(type="none"),
    )
    entries = (
        valid,
        unavailable,
        stale,
        untrusted,
        out_of_scope,
        missing_arguments,
        missing_auth,
        policy_denied,
        irrelevant,
        low_confidence,
        unverifiable,
    )

    plan = plan_execution(
        CapabilityRegistry.build(entries),
        "find invoices Authorization: Bearer super-secret token=abc123",
        allowed_origins=("https://example.com",),
        provided_arguments=(),
        enforce_arguments=True,
        available_auth_handles=(),
        policy_denied_ids=(policy_denied.descriptor.capability_id,),
        now=20.0,
    )

    assert plan.primary is not None
    assert plan.primary.capability_id == valid.descriptor.capability_id
    assert plan.fallbacks == ()
    reasons = {
        item.route.capability_id: item.reason
        for item in plan.rejections
    }
    assert reasons == {
        unavailable.descriptor.capability_id: FallbackReason.RUNTIME_UNAVAILABLE,
        stale.descriptor.capability_id: FallbackReason.STALE_CAPABILITY,
        untrusted.descriptor.capability_id: FallbackReason.UNTRUSTED,
        out_of_scope.descriptor.capability_id: FallbackReason.OUT_OF_SCOPE,
        missing_arguments.descriptor.capability_id: FallbackReason.MISSING_ARGUMENTS,
        missing_auth.descriptor.capability_id: FallbackReason.AUTH_REQUIRED,
        policy_denied.descriptor.capability_id: FallbackReason.POLICY_DENIED,
        irrelevant.descriptor.capability_id: FallbackReason.GOAL_MISMATCH,
        low_confidence.descriptor.capability_id: FallbackReason.LOW_CONFIDENCE,
        unverifiable.descriptor.capability_id: FallbackReason.VERIFIER_UNAVAILABLE,
    }
    encoded = json.dumps(asdict(plan), default=str, sort_keys=True)
    assert "super-secret" not in encoded
    assert "abc123" not in encoded
    assert "Authorization" not in encoded


def test_argument_and_auth_enforcement_are_explicit() -> None:
    protected = _entry(
        "protected",
        required=("account_id",),
        auth_required=True,
        auth_handles=("h6:billing",),
    )
    registry = CapabilityRegistry.build((protected,))

    permissive = plan_execution(registry, "find invoices")
    enforced = plan_execution(
        registry,
        "find invoices",
        provided_arguments=("account_id",),
        enforce_arguments=True,
        available_auth_handles=("h6:billing",),
    )

    assert permissive.primary is not None
    assert enforced.primary is not None
    assert enforced.auth_requirements[0].kind == "oauth2"
    assert "h6:billing" not in json.dumps(asdict(enforced), default=str)


def test_empty_registry_returns_a_typed_no_surface_plan() -> None:
    plan = plan_execution(CapabilityRegistry.empty(), "find invoices")

    assert plan.primary is None
    assert plan.fallbacks == ()
    assert plan.rejections == ()
    assert plan.terminal_reason is FallbackReason.NO_SURFACE


def test_single_blocking_reason_becomes_the_terminal_reason() -> None:
    protected = _entry("protected", auth_required=True)

    plan = plan_execution(
        CapabilityRegistry.build((protected,)),
        "find invoices",
    )

    assert plan.primary is None
    assert plan.terminal_reason is FallbackReason.AUTH_REQUIRED


def test_credential_looking_values_are_excluded_from_relevance_scoring() -> None:
    invoice = _entry("invoice_route", description="invoice")
    credential = _entry(
        "credential_route",
        description="sk proj abc123456789",
    )
    credential = ExecutableCapability(
        descriptor=credential.descriptor.model_copy(
            update={"intent_tags": ("sk", "proj", "abc123456789")}
        ),
        binding=credential.binding,
    )

    plan = plan_execution(
        CapabilityRegistry.build((credential, invoice)),
        "invoice sk-proj-abc123456789",
    )

    assert plan.primary is not None
    assert plan.primary.capability_id == invoice.descriptor.capability_id
    assert plan.rejections[0].route.capability_id == credential.descriptor.capability_id
    assert plan.rejections[0].reason is FallbackReason.GOAL_MISMATCH


def test_stopword_overlap_does_not_make_an_irrelevant_capability_eligible() -> None:
    products = _entry(
        "products",
        description="List products from the public catalog",
    )
    products = ExecutableCapability(
        descriptor=products.descriptor.model_copy(update={"intent_tags": ()}),
        binding=products.binding,
    )

    plan = plan_execution(
        CapabilityRegistry.build((products,)),
        "submit the contact form",
    )

    assert plan.primary is None
    assert plan.rejections[0].reason is FallbackReason.GOAL_MISMATCH


def test_candidate_and_fallback_counts_are_bounded() -> None:
    registry = CapabilityRegistry.build(tuple(_entry(f"route-{index}") for index in range(6)))
    budget = PlanBudget(max_candidates=3, max_fallbacks=1, max_attempts=2)

    plan = plan_execution(registry, "find invoices", budget=budget)

    assert len(plan.ordered_routes) == 2
    assert len(plan.rejections) == 1
    assert plan.rejections[0].reason is FallbackReason.BUDGET_EXHAUSTED
    assert len(plan.ordered_routes) + len(plan.rejections) == budget.max_candidates


def test_read_web_page_always_survives_the_relevance_filter() -> None:
    """The universal read_web_page primitive must always be visible to the policy
    even when term-overlap ranks it below the site tools (its description is
    generic). Otherwise the agent can never reach for it to read a second source
    (the C6 multi-source-synth loop-on-primary regression).

    Uses the REAL descriptor from `_helper_tools()` rather than a hand-built dict.
    The bespoke `web_read`-only rescue this once relied on was generalised to the
    rule it was a special case of -- always-available capabilities are reserved
    instead of ranked (live C11: every helper but this one was evicted on a
    tool-rich page, so the driver could click but never read). Reservation keys on
    `meta.always_available`, which production stamps in `_helper_tools()`, so
    asserting against the production object proves the real guarantee; a synthetic
    dict would only prove a fixture's own premise.

    Note the mechanism that drops it here is the `relevance_threshold` cut
    (`ranked = confident`), not the `limit` slice -- 3 tools always fit in 20.
    """
    from hydra_aci.heads.head4_schema import _helper_tools
    from hydra_aci.runtime.planner import filter_tools_by_relevance

    real_read_web_page = next(
        t for t in _helper_tools() if t["name"] == "read_web_page"
    )
    tools = [
        {"name": "direct_fetch_data", "description": "Read python.org to find the latest version",
         "meta": {"action": "static_data_query"}},
        {"name": "app_data_json_ld", "description": "Query embedded JSON-LD",
         "meta": {"action": "static_data_query"}},
        real_read_web_page,
    ]
    goal = "find the latest python version"  # does NOT term-match read_web_page
    filtered = filter_tools_by_relevance(tools, goal)
    actions = {(t.get("meta") or {}).get("action") for t in filtered}
    assert "web_read" in actions, f"read_web_page must always be present, got {[t['name'] for t in filtered]}"
    # ...and the relevant site tool is still there (not displaced).
    assert any(t["name"] == "direct_fetch_data" for t in filtered)
