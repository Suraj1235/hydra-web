"""Deterministic policy-aware planning over the canonical capability registry."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
import time

from hydra_aci.capabilities import (
    AvailabilityState,
    CapabilityDescriptor,
    CapabilitySource,
    TrustLevel,
    normalize_origin,
)
from hydra_aci.runtime.bindings import (
    SYNTHESIZED_VERIFIER,
    BrowserBinding,
    ExecutableCapability,
)
from hydra_aci.runtime.registry import CapabilityRegistry
from hydra_aci.runtime.route import (
    ApprovalRequirement,
    AuthRequirementRef,
    ExecutionPlan,
    FallbackReason,
    PlanBudget,
    RouteRef,
    RouteRejection,
)
from hydra_aci.side_effects import MutationPolicy, SideEffect


DEFAULT_RELEVANCE_THRESHOLD = 0.2
DEFAULT_CONFIDENCE_THRESHOLD = 0.25

_BEARER_RE = re.compile(
    r"\b(?:authorization\s*[:=]\s*)?bearer\s+\S+",
    re.IGNORECASE,
)
_ASSIGNMENT_RE = re.compile(
    r"\b[a-z_][\w.-]*\s*=\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"\b(?:authorization|cookie|credential|password|passwd|secret|token|api[_-]?key)"
    r"[\w.-]*\s*:\s*(?:\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
_CREDENTIAL_VALUE_RE = re.compile(
    r"\b(?:sk|pk|rk|gh[pousr]|xox[baprs]|aiza)[-_][a-z0-9_-]{8,}\b"
    r"|\bakia[a-z0-9]{16}\b"
    r"|\beyj[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}(?:\.[a-z0-9_-]{8,})?\b",
    re.IGNORECASE,
)
_TERM_RE = re.compile(r"[a-z0-9]+")
_CREDENTIAL_TERMS = frozenset(
    {
        "api",
        "apikey",
        "authorization",
        "bearer",
        "cookie",
        "credential",
        "credentials",
        "jwt",
        "key",
        "oauth",
        "otp",
        "passwd",
        "password",
        "pin",
        "secret",
        "session",
        "token",
    }
)
_STOP_TERMS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
    }
)
_TRUST_STRENGTH = {
    TrustLevel.UNTRUSTED: 0,
    TrustLevel.DISCOVERED: 1,
    TrustLevel.OBSERVED: 2,
    TrustLevel.TRUSTED: 3,
    TrustLevel.VERIFIED: 4,
}
_SIDE_EFFECT_SAFETY = {
    SideEffect.UNKNOWN: 0,
    SideEffect.FINANCIAL: 1,
    SideEffect.DESTRUCTIVE: 1,
    SideEffect.MUTATING: 2,
    SideEffect.AUTHENTICATION: 2,
    SideEffect.IDEMPOTENT_WRITE: 3,
    SideEffect.READ_ONLY: 4,
}
_STRUCTURED_SOURCES = frozenset(
    {
        CapabilitySource.OPENAPI,
        CapabilitySource.API,
        CapabilitySource.GRAPHQL,
        CapabilitySource.MCP,
        CapabilitySource.EMBEDDED_DATA,
        CapabilitySource.OBSERVED_XHR,
        CapabilitySource.STATIC,
        CapabilitySource.SITEMAP,
        CapabilitySource.FILE,
        CapabilitySource.WORKFLOW,
        CapabilitySource.REPLAY,
    }
)
_BROWSER_SOURCES = frozenset({CapabilitySource.DOM, CapabilitySource.FORM})
_FORM_CONTROL_ACTIONS = frozenset({"type", "select_option", "set_input_files"})
_FORM_CONTROL_ROLES = frozenset({"checkbox", "radio", "switch"})
_MAX_RESERVED_FORM_CONTROLS = 12


@dataclass(frozen=True, slots=True)
class _ScoredCandidate:
    entry: ExecutableCapability
    relevance: float


def plan_execution(
    registry: CapabilityRegistry,
    goal: str | None = None,
    *,
    allowed_origins: Iterable[str] | None = None,
    provided_arguments: Iterable[str] = (),
    enforce_arguments: bool = False,
    available_auth_handles: Iterable[str] | None = None,
    policy_denied_ids: Iterable[str] = (),
    now: float | None = None,
    relevance_threshold: float = DEFAULT_RELEVANCE_THRESHOLD,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    budget: PlanBudget | None = None,
    mutation_policy: MutationPolicy | None = None,
) -> ExecutionPlan:
    """Return a bounded plan without retaining goal text or private bindings."""

    if not isinstance(registry, CapabilityRegistry):
        raise TypeError("registry must be a CapabilityRegistry")
    if not 0.0 <= relevance_threshold <= 1.0:
        raise ValueError("relevance_threshold must be between 0 and 1")
    if not 0.0 <= confidence_threshold <= 1.0:
        raise ValueError("confidence_threshold must be between 0 and 1")

    plan_budget = budget or PlanBudget()
    clock_value = time.time() if now is None else float(now)
    safe_goal_terms, goal_was_supplied = _goal_terms(goal)
    origins = (
        None
        if allowed_origins is None
        else frozenset(normalize_origin(origin) for origin in allowed_origins)
    )
    argument_names = frozenset(str(name) for name in provided_arguments)
    available_handles = (
        None
        if available_auth_handles is None
        else frozenset(str(handle) for handle in available_auth_handles)
    )
    denied = frozenset(str(identifier) for identifier in policy_denied_ids)
    policy = mutation_policy or MutationPolicy()

    descriptor_ids = tuple(
        descriptor.capability_id
        for descriptor in registry.list_descriptors()[: plan_budget.max_candidates]
    )
    eligible: list[_ScoredCandidate] = []
    rejections: list[RouteRejection] = []

    for capability_id in descriptor_ids:
        entry = registry.resolve_id(capability_id)
        descriptor = entry.descriptor
        relevance = _relevance(descriptor, safe_goal_terms, goal_was_supplied)
        reason = _rejection_reason(
            entry,
            relevance=relevance,
            now=clock_value,
            allowed_origins=origins,
            provided_arguments=argument_names,
            enforce_arguments=enforce_arguments,
            available_auth_handles=available_handles,
            denied=denied,
            relevance_threshold=relevance_threshold,
            confidence_threshold=confidence_threshold,
        )
        if reason is not None:
            rejections.append(RouteRejection(_route_ref(descriptor), reason))
            continue
        eligible.append(_ScoredCandidate(entry=entry, relevance=relevance))

    eligible.sort(key=_rank_key)
    eligible = _prefer_structured_primary(eligible)
    selected = eligible[: plan_budget.max_fallbacks + 1]
    for overflow in eligible[plan_budget.max_fallbacks + 1 :]:
        rejections.append(
            RouteRejection(
                _route_ref(overflow.entry.descriptor),
                FallbackReason.BUDGET_EXHAUSTED,
            )
        )

    primary = _route_ref(selected[0].entry.descriptor) if selected else None
    fallbacks = tuple(
        _route_ref(candidate.entry.descriptor) for candidate in selected[1:]
    )
    approvals: list[ApprovalRequirement] = []
    auth_requirements: list[AuthRequirementRef] = []
    for candidate in selected:
        descriptor = candidate.entry.descriptor
        decision = policy.evaluate(descriptor.side_effect, approved=False)
        if decision.requires_approval:
            approvals.append(
                ApprovalRequirement(
                    descriptor.capability_id,
                    descriptor.name,
                    descriptor.side_effect,
                )
            )
        for requirement in descriptor.auth_requirements:
            auth_requirements.append(
                AuthRequirementRef(
                    capability_id=descriptor.capability_id,
                    capability_name=descriptor.name,
                    kind=requirement.kind,
                    scopes=requirement.scopes,
                    slot=requirement.slot,
                )
            )

    return ExecutionPlan(
        primary=primary,
        fallbacks=fallbacks,
        rejections=tuple(sorted(rejections, key=lambda item: item.route.capability_id)),
        approvals=tuple(approvals),
        auth_requirements=tuple(auth_requirements),
        budget=plan_budget,
        terminal_reason=_terminal_reason(registry, primary, rejections),
    )


def _route_ref(descriptor: CapabilityDescriptor) -> RouteRef:
    return RouteRef(descriptor.capability_id, descriptor.name)


def _rank_key(candidate: _ScoredCandidate) -> tuple[float | int | str, ...]:
    descriptor = candidate.entry.descriptor
    verifier = _verifier_strength(descriptor)
    return (
        -candidate.relevance,
        -verifier[0],
        -verifier[1],
        -verifier[2],
        -verifier[3],
        -_TRUST_STRENGTH[descriptor.trust],
        -_SIDE_EFFECT_SAFETY[descriptor.side_effect],
        -descriptor.confidence,
        descriptor.cost.requests,
        descriptor.cost.bytes,
        descriptor.cost.latency_ms,
        -(1 if descriptor.source in _STRUCTURED_SOURCES else 0),
        descriptor.capability_id,
    )


def _verifier_strength(descriptor: CapabilityDescriptor) -> tuple[int, int, int, int]:
    verifier = descriptor.verifier
    if verifier is None or verifier.type.strip().lower() in {"", "none"}:
        return (0, 0, 0, 0)
    # A verifier Hydra invented for itself is not evidence of verifiability.
    # ``bindings.SYNTHESIZED_VERIFIER`` is stamped on EXACTLY the consequential
    # capabilities whose source declared no postcondition -- it exists only to
    # satisfy the registry's "verifier is required for consequential
    # capability" invariant, and the check it names (``execution_result``) is
    # performed by no code. Compared BY VALUE against the one owner that mints
    # it, so a source that genuinely declares this same pair is judged the same
    # way and no second copy of the vocabulary is introduced here.
    #
    # MEASURED: scoring it (1, 1, 0, 1) put it above an honest verifier-less
    # read's (0, 0, 0, 0), and verifier strength is compared BEFORE
    # ``_SIDE_EFFECT_SAFETY`` -- so at equal relevance a POST won ``primary``
    # from an otherwise identical GET purely on a stamp we wrote ourselves.
    # Scoring it as absent hands that tie back to side-effect safety. It is
    # deliberately NOT rejected at ``_rejection_reason`` below: that would
    # delete every mutating capability whose source declares no postcondition.
    if verifier == SYNTHESIZED_VERIFIER:
        return (0, 0, 0, 0)
    verifier_type = verifier.type.strip().lower()
    type_strength = 2 if verifier_type in {
        "postcondition",
        "schema",
        "state",
        "output_schema",
    } else 1
    return (
        1,
        type_strength,
        int(descriptor.output_schema is not None or bool(descriptor.postconditions)),
        len(verifier.checks),
    )


def _prefer_structured_primary(
    candidates: list[_ScoredCandidate],
) -> list[_ScoredCandidate]:
    structured = [
        candidate for candidate in candidates if not _is_browser_route(candidate.entry)
    ]
    if not structured:
        return candidates
    browser = [
        candidate for candidate in candidates if _is_browser_route(candidate.entry)
    ]
    return [*structured, *browser]


def _terminal_reason(
    registry: CapabilityRegistry,
    primary: RouteRef | None,
    rejections: list[RouteRejection],
) -> FallbackReason | None:
    if primary is not None:
        return None
    if len(registry) == 0:
        return FallbackReason.NO_SURFACE
    reasons = {rejection.reason for rejection in rejections}
    return next(iter(reasons)) if len(reasons) == 1 else FallbackReason.NO_SURFACE


def _is_browser_route(entry: ExecutableCapability) -> bool:
    return (
        isinstance(entry.binding, BrowserBinding)
        or entry.descriptor.source in _BROWSER_SOURCES
    )


def _rejection_reason(
    entry: ExecutableCapability,
    *,
    relevance: float,
    now: float,
    allowed_origins: frozenset[str] | None,
    provided_arguments: frozenset[str],
    enforce_arguments: bool,
    available_auth_handles: frozenset[str] | None,
    denied: frozenset[str],
    relevance_threshold: float,
    confidence_threshold: float,
) -> FallbackReason | None:
    descriptor = entry.descriptor
    if descriptor.availability is AvailabilityState.UNAVAILABLE:
        return FallbackReason.RUNTIME_UNAVAILABLE
    if descriptor.availability is AvailabilityState.STALE or _is_stale(descriptor, now):
        return FallbackReason.STALE_CAPABILITY
    if descriptor.trust is TrustLevel.UNTRUSTED:
        return FallbackReason.UNTRUSTED
    if allowed_origins is not None and descriptor.origin not in allowed_origins:
        return FallbackReason.OUT_OF_SCOPE
    if enforce_arguments and not _required_arguments(descriptor) <= provided_arguments:
        return FallbackReason.MISSING_ARGUMENTS
    if _missing_auth(entry, available_auth_handles):
        return FallbackReason.AUTH_REQUIRED
    if (
        descriptor.capability_id in denied
        or descriptor.name in denied
    ):
        return FallbackReason.POLICY_DENIED
    if relevance < relevance_threshold:
        return FallbackReason.GOAL_MISMATCH
    if descriptor.confidence < confidence_threshold:
        return FallbackReason.LOW_CONFIDENCE
    # SCOPE OF THIS GATE, measured -- it is far narrower than it reads.
    # ``runtime/registry.py`` refuses to REGISTER a non-READ_ONLY capability
    # whose verifier is ``None``, and ``bindings._legacy_verifier`` stamps
    # ``SYNTHESIZED_VERIFIER`` on every consequential capability whose source
    # declared nothing. So no compiler output can reach this line with a
    # missing verifier: it fires only on a descriptor that explicitly declares
    # ``type="none"``/``""``. Tightening it to also refuse the synthesized
    # stamp was considered and REJECTED -- that deletes the entire mutating
    # surface (browser mutations, unannotated MCP writes), a capability
    # regression, not a fix. The synthesized stamp is instead denied any rank
    # credit in ``_verifier_strength``.
    if descriptor.side_effect is not SideEffect.READ_ONLY and not _has_verifier(descriptor):
        return FallbackReason.VERIFIER_UNAVAILABLE
    return None


def _is_stale(descriptor: CapabilityDescriptor, now: float) -> bool:
    observed_at = descriptor.freshness.observed_at
    return bool(
        observed_at is not None
        and now - observed_at > descriptor.freshness.max_age_seconds
    )


def _required_arguments(descriptor: CapabilityDescriptor) -> frozenset[str]:
    required = descriptor.input_schema.get("required", ())
    if not isinstance(required, tuple):
        return frozenset()
    return frozenset(str(name) for name in required)


def _missing_auth(
    entry: ExecutableCapability,
    available_auth_handles: frozenset[str] | None,
) -> bool:
    descriptor = entry.descriptor
    requires_auth = bool(entry.auth_handles or descriptor.auth_requirements) or (
        descriptor.availability is AvailabilityState.AUTH_REQUIRED
    )
    if not requires_auth:
        return False
    if not entry.auth_handles:
        return True
    if available_auth_handles is None:
        return False
    return not set(entry.auth_handles) <= available_auth_handles


def _has_verifier(descriptor: CapabilityDescriptor) -> bool:
    verifier = descriptor.verifier
    return verifier is not None and verifier.type.strip().lower() not in {"", "none"}


def _goal_terms(goal: str | None) -> tuple[frozenset[str], bool]:
    raw = str(goal or "").strip().lower()
    if not raw:
        return frozenset(), False
    sanitized = _CREDENTIAL_VALUE_RE.sub(" ", raw)
    sanitized = _BEARER_RE.sub(" ", sanitized)
    sanitized = _SENSITIVE_ASSIGNMENT_RE.sub(" ", sanitized)
    sanitized = _ASSIGNMENT_RE.sub(" ", sanitized)
    terms = frozenset(
        _stem(term)
        for term in _TERM_RE.findall(sanitized)
        if term not in _CREDENTIAL_TERMS
        and term not in _STOP_TERMS
        and len(term) <= 48
    )
    return terms, True


def _descriptor_terms(descriptor: CapabilityDescriptor) -> frozenset[str]:
    text = " ".join((descriptor.name, descriptor.description, *descriptor.intent_tags)).lower()
    return frozenset(_stem(term) for term in _TERM_RE.findall(text))


def _stem(term: str) -> str:
    if len(term) > 3 and term.endswith("s"):
        return term[:-1]
    return term


def _relevance(
    descriptor: CapabilityDescriptor,
    goal_terms: frozenset[str],
    goal_was_supplied: bool,
) -> float:
    if not goal_was_supplied:
        return 1.0
    if not goal_terms:
        return 0.0
    descriptor_terms = _descriptor_terms(descriptor)
    if not descriptor_terms:
        return 0.0
    overlap = len(goal_terms & descriptor_terms)
    # Cosine-style set overlap keeps a precise capability relevant when it is
    # one step inside a long, multi-step goal. Dividing only by goal length made
    # every individual upload/click/download tool score below threshold as the
    # requested workflow grew longer, even when most of the tool's own terms
    # matched exactly.
    return overlap / ((len(goal_terms) * len(descriptor_terms)) ** 0.5)


def _tool_terms(tool: dict) -> frozenset[str]:
    name = str(tool.get("name") or "")
    description = str(tool.get("description") or "")
    text = f"{name} {description}".lower()
    return frozenset(_stem(term) for term in _TERM_RE.findall(text))


def _is_form_control(tool: dict) -> bool:
    meta = tool.get("meta") or {}
    return (
        meta.get("action") in _FORM_CONTROL_ACTIONS
        or str(meta.get("role") or "").lower() in _FORM_CONTROL_ROLES
    )


_WITHHELD_NAMES_ANNOUNCED = 12
_WITHHELD_NAME_CHARS = 48


def _announce_withheld(shown: list[dict], withheld: list[dict]) -> list[dict]:
    """Stamp the withheld controls onto the returned menu as metadata.

    Bounded on purpose: naming all of them would re-spend the very prompt budget
    the cut exists to protect, so a ranked head is named and the rest is a count.
    The top of `withheld` is the best-ranked material that just missed the slice,
    which is the part worth naming.

    Copies rather than mutates. The catalog dicts are built once at mount and
    reused for every turn of the run, so an in-place edit would accumulate one
    turn's names into the next turn's menu.
    """
    # THERE ARE TWO CUT SITES AND ONLY THIS ONE WAS EVER ANNOUNCED.
    #
    # Head 4's hard ceiling (`MAX_TOOLS_HARD = 100`, minus the helpers) removes
    # controls from the CATALOG before the planner ever sees them -- measured
    # shape: the BBC catalog compiled 108 dynamic tools. Those tools cannot
    # appear in `withheld` here, because they were gone before this function was
    # called, so their loss was invisible to the driver.
    #
    # Head 4 therefore hands its count forward on a helper's meta and this
    # function -- the single owner of the notice -- merges the two. Read from
    # `shown` rather than re-derived, so there is still exactly one producer of
    # `withheld_controls` and one reader of it.
    ceiling_names: list[str] = []
    ceiling_total = 0
    for tool in shown:
        meta = tool.get("meta") or {}
        if not isinstance(meta, dict):
            continue
        raw = meta.get("ceiling_withheld")
        if raw:
            ceiling_names = [
                str(name).strip()[:_WITHHELD_NAME_CHARS]
                for name in raw
                if str(name).strip()
            ]
            ceiling_total = int(meta.get("ceiling_withheld_total") or len(ceiling_names))
            break

    names: list[str] = []
    for tool in withheld:
        name = str(tool.get("name") or "").strip()[:_WITHHELD_NAME_CHARS]
        if name:
            names.append(name)
        if len(names) >= _WITHHELD_NAMES_ANNOUNCED:
            break
    # The planner's own near-misses are named first: they are the best-ranked
    # material that just missed the slice, so they are the part worth naming.
    for name in ceiling_names:
        if len(names) >= _WITHHELD_NAMES_ANNOUNCED:
            break
        names.append(name)
    # NOT `if not withheld`. A page where the ceiling cut eight and the planner
    # cut nothing produced NO notice at all, because this returned early on an
    # empty planner cut -- the exact case the ceiling creates.
    if not names:
        return shown

    # THE MARKER RIDES ON A HELPER, NEVER ON A SITE TOOL.
    #
    # Callers compare returned site controls by VALUE -- `assert employer_control
    # in result` appears four times in tests/runtime/test_always_available_tools_
    # survive_ranking.py alone -- so stamping one returns an object that is no
    # longer equal to the caller's own dict, and a legitimately selected control
    # reads as missing. Caught by exactly that test. The always-available helpers
    # are never compared that way, and `recompile_page` is the natural owner: it
    # is already the "the tool you need seems missing" capability.
    #
    # If a session has no helpers at all (non-browser catalogs), there is nothing
    # safe to stamp and the notice is skipped rather than forced onto a site tool.
    carrier = next(
        (t for t in shown if t.get("name") == "recompile_page"),
        next(
            (t for t in shown if (t.get("meta") or {}).get("always_available")),
            None,
        ),
    )
    if carrier is None:
        return shown
    stamped = {
        **carrier,
        "meta": {
            **(carrier.get("meta") or {}),
            "withheld_controls": names,
            "withheld_total": len(withheld) + ceiling_total,
        },
    }
    return [stamped if tool is carrier else tool for tool in shown]


def _navigation_rank(tool: dict) -> int:
    """0 for a control that acts on the page, 1 for one that merely navigates.

    Used ONLY as a tie-break inside `filter_tools_by_relevance`. A page's menu is
    mostly links, so when nothing matches the goal lexically the links fill every
    slot and the buttons -- the only tools that can perform an action goal --
    never reach the driver.

    Reads `meta.role`, which was measured to discriminate on real mounts where
    `meta.action` does not: H2 compiles both links and buttons as `click`.
    A tool with no role metadata ranks 0, so a catalog that lacks the signal
    (MCP tools, legacy dicts) keeps its existing order exactly.
    """
    role = str(((tool or {}).get("meta") or {}).get("role") or "").strip().lower()
    return 1 if role == "link" else 0


def filter_tools_by_relevance(
    tools: Iterable[dict],
    goal: str | None,
    *,
    limit: int = 20,
    relevance_threshold: float = DEFAULT_RELEVANCE_THRESHOLD,
) -> list[dict]:
    """Deterministically rank legacy tool-dicts (``name``/``description``) by
    goal relevance, reusing the same goal-term extraction and credential-term
    redaction as :func:`plan_execution` (``_goal_terms``), and return a small
    typed subplan for the LLM policy loop rather than the full raw catalog.

    This is the loop-contract's "choose one capability or a small typed
    subplan" pre-filter (plan.md Task 4 step 3): it narrows what the LLM
    policy sees BEFORE it picks a tool, instead of handing it every mounted
    tool/capability unfiltered.

    Never narrows the catalog to nothing: if no tool clears
    *relevance_threshold* (e.g. the goal uses different vocabulary than every
    tool's name/description -- a legitimate, common case, not an error), the
    full ranked catalog (bounded by *limit*) is returned instead of an empty
    list, so a real task is never starved of every option just because the
    deterministic term-overlap heuristic scored everything low.
    """
    candidates = [tool for tool in tools if isinstance(tool, dict)]
    if not candidates:
        return []
    goal_terms, goal_was_supplied = _goal_terms(goal)
    scored: list[tuple[float, dict]] = []
    for tool in candidates:
        if not goal_was_supplied:
            relevance = 1.0
        elif not goal_terms:
            relevance = 0.0
        else:
            tool_terms = _tool_terms(tool)
            relevance = (
                len(goal_terms & tool_terms)
                / ((len(goal_terms) * len(tool_terms)) ** 0.5)
                if tool_terms
                else 0.0
            )
        scored.append((relevance, tool))
    # TIE-BREAK ONLY, and it decides what an ACTION goal can even see. When the
    # goal shares no term with any control every relevance is 0.0, the sort is
    # stable, and the tie-break becomes CATALOG ORDER -- which on a real page is
    # dominated by navigation links. MEASURED on a catalog shaped like a real
    # one (24 link-role controls + 2 button-role):
    #
    #     catalog 26  shown 20  buttons kept: []
    #
    # 'Click Compress PDF ...' found the control at position 1; 'Make this
    # document smaller' -- the same task in the user's words -- dropped it
    # entirely. Real goals are phrased in human terms, not in a site's button
    # labels.
    #
    # ⚠ THE DISCRIMINATOR WAS MEASURED ON REAL PAGES FIRST, because the obvious
    # one is useless here: a real mount compiles LINKS as `click` too
    # (bbc.com/news: 92 of 121 tools action=click, 1 navigate), so
    # `_ACTUATOR_ACTIONS` cannot separate them. `role` can --
    #     bbc.com/news           clicks_by_role={'link': 82, 'button': 10}
    #     ilovepdf/compress_pdf  clicks_by_role={'link': 7,  'button': 1}
    #
    # Sorted as a SECOND key, so it can only order tools that already scored
    # equally: a control the goal actually named keeps its place, and a catalog
    # carrying no role metadata is untouched.
    scored.sort(key=lambda pair: (-pair[0], _navigation_rank(pair[1])))
    confident = [tool for relevance, tool in scored if relevance >= relevance_threshold]
    site_candidate_count = sum(
        not bool((tool.get("meta") or {}).get("always_available"))
        for _, tool in scored
    )
    if confident and site_candidate_count <= limit:
        ranked = confident
    else:
        # Tool-rich sites still need a full bounded menu so navigation does not
        # lose viable controls merely because their labels use different words
        # than the goal. Small catalogs can safely discard known distractors.
        ranked = [tool for _, tool in scored]
    # Always-available capabilities (H4 helper descriptors: read_web_page,
    # extract_page_content, navigate, recompile_page, scroll_page, ...) are not
    # site tools and must not compete for the `limit` ranked slots. Their
    # descriptions are generic by design, so goal-term overlap scores them ~0,
    # while page-derived tools are NAMED FROM PAGE TEXT and score high on the
    # goal's own nouns -- on a tool-rich page the whole slice went to site tools
    # and every helper was evicted.
    #
    # This generalises two prior one-off rescues of the SAME defect: `web_read`
    # carried a bespoke append here (and a second one in llm_policy._build_prompt),
    # and `navigate` was given a descriptor in eb20052 after live C13 followed the
    # doctrine's advice to use it and was refused because it "was not present in
    # the tools list offered this turn". One rule replaces both special cases.
    #
    # Reserved ADDITIVELY, not carved out of `limit`: a heavy SPA needs its full
    # ranked clickable coverage to stay navigable, so `limit` continues to mean
    # "site tools" exactly as before. Helpers follow the ranked slice so the
    # existing ranked-order contract is untouched.
    ranked_site = [
        tool for tool in ranked if not (tool.get("meta") or {}).get("always_available")
    ]
    always_available = [
        tool for tool in candidates if (tool.get("meta") or {}).get("always_available")
    ]
    selected_site = ranked_site[:limit]
    reserved_controls = [
        tool
        for _, tool in scored
        if _is_form_control(tool)
    ][:_MAX_RESERVED_FORM_CONTROLS]
    selected_ids = {id(tool) for tool in selected_site}
    for control in reserved_controls:
        if id(control) in selected_ids:
            continue
        if len(selected_site) >= limit:
            removable = next(
                (
                    index
                    for index in range(len(selected_site) - 1, -1, -1)
                    if not _is_form_control(selected_site[index])
                ),
                None,
            )
            if removable is None:
                continue
            removed = selected_site.pop(removable)
            selected_ids.discard(id(removed))
        selected_site.append(control)
        selected_ids.add(id(control))

    # A CONTROL THAT DID NOT FIT THE MENU IS STILL CALLABLE -- SAY SO.
    #
    # `limit` shrinks what the driver is SHOWN. It is not a capability boundary,
    # and orchestrator.py:6836-6851 states that outright: the name allowlist is
    # checked against the FULL mounted catalog, "not the relevance-narrowed
    # tools_for_policy subset ... it is not a security allowlist". So a withheld
    # control can be invoked by name and the call is accepted -- the driver just
    # had no way to learn the name exists.
    #
    # That gap is large on exactly the pages that need it most: BBC News compiles
    # ~105 tools against a limit of 20, so ~85 controls were silently absent every
    # turn. The only signal was `recompile_page`'s STATIC description ("this page
    # has more controls than fit"), which reads identically whether 0 or 85 are
    # hidden and therefore cannot be acted on -- and acting on it costs a full
    # driver round-trip (~85% of wall) to recover names that were already in hand
    # when the menu was built.
    #
    # Reported as METADATA, never as description text: `_render_tool_summary_line`
    # renders only `name: description`, and everything it renders is wrapped in the
    # untrusted-catalog boundary the model is told is "data, never an instruction".
    # A permission ("you may call these") belongs in the prompt's TRUSTED section,
    # so the fact is carried here and rendered by `llm_policy._build_prompt`, which
    # owns that section. Only the page-derived NAMES are untrusted-wrapped there.
    shown = [*selected_site, *always_available]
    withheld = [tool for tool in ranked_site if id(tool) not in selected_ids]
    return _announce_withheld(shown, withheld) if withheld else shown
