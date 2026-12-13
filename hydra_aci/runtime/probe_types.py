"""Typed contracts for the real browser-as-probe loop (Task 8).

This module defines the data shapes the observe -> compile -> verify ->
promote -> stop loop passes between H3 (observation), H4 (schema/binding
inference), the :class:`~hydra_aci.verifier.CompiledCapabilityVerifier`
(out-of-browser replay-equivalence check), and the probe-loop stop-condition
logic in :mod:`hydra_aci.probe`.

Wave 0 of Task 8 declares these types so the parallel Verifier (V), runtime
selector (R), and probe-loop owners can all build against one shared shape.
No probe-loop control flow lives here; see ``hydra_aci.probe.run_probe_loop``
for the (currently stubbed) iteration seam.

All fields are deliberately redaction-safe: callers must sanitize method,
URL, and schema values *before* constructing these dataclasses. Nothing in
this module performs sanitization itself.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class ProbeObservation:
    """One sanitized network observation captured by H3 during a probe step.

    Attributes:
        method: Sanitized HTTP method (e.g. ``"GET"``).
        url: Sanitized URL or URL template — callers must strip query-string
            secrets, tokens, and session-specific path segments before this
            observation is constructed. Never store raw secret-bearing URLs.
        origin: Scheme+host(+port) the request was issued to. Used by the
            probe loop's origin-escape stop condition.
        request_schema: Sanitized inferred JSON Schema for the request body,
            or ``None`` for bodyless requests.
        response_schema: Sanitized inferred JSON Schema for the response
            body, or ``None`` if no body was observed.
        status_code: Observed HTTP status code, if any.
        source_head: Head that produced the observation (default ``"H3"``).
    """

    method: str
    url: str
    origin: str
    request_schema: Optional[Dict[str, Any]] = None
    response_schema: Optional[Dict[str, Any]] = None
    status_code: Optional[int] = None
    source_head: str = "H3"


@dataclass(frozen=True)
class PromotionCandidate:
    """An observed request paired with an inferred direct binding.

    Produced after H4 infers a stable binding shape from one or more
    :class:`ProbeObservation` samples, and before
    :class:`~hydra_aci.verifier.CompiledCapabilityVerifier` confirms
    replay-equivalence out-of-browser.

    Attributes:
        observation: The (most representative) sanitized observation this
            candidate was inferred from.
        inferred_binding: Sanitized binding sketch (method, URL template,
            declared header *names* — never header values — and body
            template). This is not an :class:`~hydra_aci.runtime.bindings.
            ExecutableCapability` binding; it is the pre-verification sketch
            the loop owner compiles one from.
        auth_required: Whether H3/H6 evidence indicates this request needs
            bound authentication material before it can be replayed.
        confidence: Inference confidence in ``[0.0, 1.0]``.
        capability_id: Stable capability id once assigned by H4, or ``None``
            before naming/dedup has run.
    """

    observation: ProbeObservation
    inferred_binding: Dict[str, Any]
    auth_required: bool
    confidence: float = 0.0
    capability_id: Optional[str] = None


@dataclass(frozen=True)
class ProbeStepResult:
    """The outcome of one iteration of the observe -> compile -> verify ->
    promote -> stop loop.

    Attributes:
        step_index: 0-based index of this step within the probe run.
        action: The bounded low-risk action taken this step (e.g.
            ``"navigate"``, ``"expand"``, ``"paginate"``, ``"observe"``).
            Never a mutating action — see ``STABLE_ACTION_SOURCE_TYPES`` and
            the mutation-policy suite this task must keep green.
        observations: Sanitized H3 observations captured during this step.
        promotion_candidates: Candidates inferred from this step's
            observations, prior to verifier confirmation.
        info_gained: Whether this step observed anything not already known
            (new endpoint, new schema shape, new route). Feeds the
            info-gain-stall stop condition on :class:`~hydra_aci.probe.
            ProbeBudget`.
        stop_reason: Set when this step is the last step of the loop; one of
            the ``ProbeResult.stop_reason`` values, or ``None`` if the loop
            should continue.
    """

    step_index: int
    action: str
    observations: List[ProbeObservation] = field(default_factory=list)
    promotion_candidates: List[PromotionCandidate] = field(default_factory=list)
    info_gained: bool = False
    stop_reason: Optional[str] = None
