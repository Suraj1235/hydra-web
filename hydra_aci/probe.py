"""Browser-as-probe orchestration primitives.

This module is deliberately not a Head. It composes mounted-session artifacts
from Heads 1-8 and decides whether the governed browser should keep probing.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from .auth import LoginOrchestrator
from .capabilities import normalize_output_schema
from .heads.head3_sniffer import NetworkSniffer, auth_header_names
from .heads.head5_camouflage import is_probe_action_permitted
from .runtime.probe_types import ProbeObservation, ProbeStepResult, PromotionCandidate
from .runtime.runtime_selector import select_engine
from .side_effects import SideEffect, classify_http_operation
from .verifier import _run_maybe_async

#: Deadline for the probe's OWN best-effort bridge calls.
#:
#: PROVEN BY STACK DUMP on a live mount of bbc.com/news -- the `hydra-probe`
#: worker, still alive at t=48s, sat in:
#:
#:     probe.py    _bridge_challenge_events(session, page)
#:     probe.py    <bridge>(detect(page))
#:     verifier.py return asyncio.run(...)
#:                 -> run_forever -> select -> GetQueuedCompletionStatus
#:
#: `_run_maybe_async` calls `asyncio.run()` on a coroutine touching a Playwright
#: page owned by the MAIN thread's event loop, so the fresh loop it creates waits
#: on I/O completions that will never arrive there. It is the FIRST thing
#: `run_probe_loop` does -- which is why every real mount reported `trace=[]`,
#: `actions_attempted=0`, and burned the full 30s budget before returning the
#: `probe="off"` result.
#:
#: The call sites already sat inside `try/except Exception`. A HANG IS NOT AN
#: EXCEPTION, so those guards never saw it: the code believed it was protected.
_PROBE_BRIDGE_DEADLINE_SECONDS = 5.0

#: The probe's REAL WORK -- logging in and navigating -- is not best-effort
#: enrichment and does not fit the deadline above. MEASURED: the login
#: contract test drives a real form flow and takes ~5.8s, so a 5s bound CUT IT
#: and the failing test caught that before the gate did. 20s sits above the
#: legitimate duration and below the 30s probe budget, so a hang is still caught
#: with time left for the run to report honestly rather than be abandoned.
_PROBE_ACTION_DEADLINE_SECONDS = 20.0

#: Session key set when a bounded bridge call hits its DEADLINE.
#:
#: The first timeout already answers the question. A bridge that cannot run one
#: coroutine in this thread cannot run the next -- that is a property of the
#: ENVIRONMENT, not of the call -- so continuing costs the remaining budget to
#: rediscover it. MEASURED after the calls were bounded: detection failed at 5s,
#: was swallowed, and the loop went on to NAVIGATE, which failed at 20s. ~25s per
#: mount to learn the same fact five times.
#:
#: ⚠ SET ONLY ON A TIMEOUT. A detector that RAISES is a broken detector on a
#: WORKING bridge -- a case the probe has always tolerated and must keep
#: tolerating. Conflating the two would abort probes that function.
_PROBE_BRIDGE_UNAVAILABLE = "_probe_bridge_unavailable"


def _bounded(awaitable: Any, seconds: float = _PROBE_BRIDGE_DEADLINE_SECONDS) -> Any:
    """Wrap *awaitable* in a deadline before it reaches `_run_maybe_async`.

    The timer belongs to the SAME fresh loop `_run_maybe_async` will create, so it
    fires even while the inner coroutine waits on another loop's I/O -- precisely
    the state the stack dump caught (an infinite `GetQueuedCompletionStatus`,
    because that loop had no timers of its own to wake it).

    SCOPED TO THIS MODULE DELIBERATELY. `verifier._run_maybe_async` is shared with
    `head8_archive.py` (`check_liveness`) and `verifier.py` (`executor.execute`),
    which can legitimately run long; bounding the shared bridge would risk
    breaking real work. These calls are best-effort enrichment during a mount and
    are not worth hanging for.

    This does NOT make the probe work -- all five page-touching sites hang the
    same way, so bounding them makes each FAIL rather than succeed. It makes a
    dead subsystem fail FAST and VISIBLY instead of silently claiming a budget it
    never used.
    """
    if not inspect.isawaitable(awaitable):
        return awaitable
    return asyncio.wait_for(awaitable, timeout=seconds)


__all__ = [
    "ProbeBudget",
    "ProbeResult",
    "ProbeObservation",
    "PromotionCandidate",
    "ProbeStepResult",
    "ProbeNavigationRefused",
    "probe_site",
    "run_probe_loop",
    "promotion_gate",
]


class ProbeNavigationRefused(Exception):
    """Raised by :func:`_perform_navigate` when Head 5 cannot safely perform
    the requested navigation (absent/malformed camouflage). Head 5 is the
    ONLY owner of browser navigation (plan.md boundary invariant) -- this is
    a fail-closed refusal, never a raw ``page.goto`` fallback."""

DIRECT_SOURCE_TYPES = {
    "mcp",
    "api",
    "openapi",
    "graphql",
    "ai_plugin_manifest",
    "llms_txt",
    "llms_full_txt",
    "embedded_app_data",
    "embedded_next",
    "embedded_nuxt",
    "embedded_remix",
    "embedded_svelte",
    "embedded_apollo",
    "embedded_relay",
    "json_ld",
    "sitemap",
    "observed_xhr",
    "static_extract",
}

BROWSER_SOURCE_TYPES = {"browser_dom", "browser_action", "html_form"}
STABLE_ACTION_SOURCE_TYPES = {"html_link", "download", "route_transition"}


@dataclass(frozen=True)
class ProbeBudget:
    """Probe stopping budget for time, browser actions, and observed requests.

    The ``max_policy_denials``, ``max_origin_escapes``, ``max_stalled_steps``,
    and ``min_info_gain_ratio`` fields back the Task 8 Wave-2 probe loop's
    additional stop conditions (policy-denied, origin-escape, and
    info-gain-stall) alongside the existing time/action/request/challenge/
    structured-match conditions. They are additive and default to values
    that never change ``probe_site``'s existing decision-only behavior.
    """

    seconds: float = 30.0
    max_actions: int = 20
    max_requests: int = 200
    stop_on_structured_match: bool = True
    min_goal_confidence: float = 0.65
    min_structured_caps_to_skip: int = 3
    # --- Task 8 Wave 2 stop-condition budgets (consumed by run_probe_loop) ---
    max_policy_denials: int = 1
    """Stop the loop after this many policy-denied probe actions."""
    max_origin_escapes: int = 0
    """Stop the loop after this many attempts to leave the allowed origin
    set. Defaults to zero: any origin escape stops the probe immediately."""
    max_stalled_steps: int = 3
    """Stop the loop after this many consecutive steps with no info gain
    (see ``ProbeStepResult.info_gained``)."""
    min_info_gain_ratio: float = 0.0
    """Minimum fraction of new-vs-repeated observations for a step to count
    as having gained information."""


@dataclass
class ProbeResult:
    """Result of a browser-as-probe decision pass."""

    discovered_capabilities: List[Dict[str, Any]]
    direct_capabilities: List[Dict[str, Any]]
    browser_action_capabilities: List[Dict[str, Any]]
    route_map: Dict[str, Any]
    observed_endpoints: List[Dict[str, Any]]
    should_continue_browser: bool
    stop_reason: str
    replay_trace_id: str
    actions_attempted: int = 0
    requests_observed: int = 0
    trace: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON-serializable result dictionary."""

        return {
            "discovered_capabilities": self.discovered_capabilities,
            "direct_capabilities": self.direct_capabilities,
            "browser_action_capabilities": self.browser_action_capabilities,
            "route_map": self.route_map,
            "observed_endpoints": self.observed_endpoints,
            "should_continue_browser": self.should_continue_browser,
            "stop_reason": self.stop_reason,
            "replay_trace_id": self.replay_trace_id,
            "actions_attempted": self.actions_attempted,
            "requests_observed": self.requests_observed,
            "trace": self.trace,
        }


def probe_site(
    url: str,
    session: Dict[str, Any],
    budget: ProbeBudget,
    *,
    elapsed_seconds: float = 0.0,
    actions_attempted: int = 0,
    requests_observed: Optional[int] = None,
) -> ProbeResult:
    """Decide whether a mounted session should continue browser probing.

    Args:
        url: Target URL or domain. Only hashed target metadata is emitted.
        session: Mounted Hydra session dictionary containing capabilities,
            route plan, optional H3 sniffer, and optional H7 challenge events.
        budget: Probe budget and stop-condition thresholds.
        elapsed_seconds: Caller-measured elapsed probe time.
        actions_attempted: Number of H5-governed stable probe actions tried.
        requests_observed: Optional request count override; defaults to H3
            endpoint count when a sniffer is present.

    Returns:
        ProbeResult with redaction-safe trace metadata and stop reason.
    """

    capabilities = _mark_discovered_by_probe(session.get("capabilities", []) or [])
    direct_capabilities = [cap for cap in capabilities if _is_direct_capability(cap)]
    browser_action_capabilities = [
        cap for cap in capabilities if _is_browser_action_capability(cap)
    ]
    stable_action_candidates = [
        _candidate_summary(cap)
        for cap in capabilities
        if str(cap.get("source_type") or "") in STABLE_ACTION_SOURCE_TYPES
    ]
    observed_endpoints = _observed_endpoints(session)
    request_count = len(observed_endpoints) if requests_observed is None else int(requests_observed)
    route = session.get("route_plan", {}).get("route") if isinstance(session.get("route_plan"), dict) else None
    stop_reason = _stop_reason(
        route=route,
        budget=budget,
        elapsed_seconds=elapsed_seconds,
        actions_attempted=actions_attempted,
        requests_observed=request_count,
        challenge_detected=_challenge_detected(session),
    )
    should_continue = stop_reason == "continue_browser_probe"
    target_hash = _hash_text(str(url or ""))
    replay_trace_id = f"probe_{target_hash[:16]}"
    route_map = {
        "route": _candidate_summary(route) if isinstance(route, dict) else None,
        "stable_action_candidates": stable_action_candidates,
        "direct_capability_count": len(direct_capabilities),
        "browser_action_capability_count": len(browser_action_capabilities),
    }
    trace = [
        {
            "event": "probe_decision",
            "target_hash": target_hash,
            "target_length": len(str(url or "")),
            "stop_reason": stop_reason,
            "actions_attempted": actions_attempted,
            "requests_observed": request_count,
        }
    ]
    return ProbeResult(
        discovered_capabilities=capabilities,
        direct_capabilities=direct_capabilities,
        browser_action_capabilities=browser_action_capabilities,
        route_map=route_map,
        observed_endpoints=observed_endpoints,
        should_continue_browser=should_continue,
        stop_reason=stop_reason,
        replay_trace_id=replay_trace_id,
        actions_attempted=actions_attempted,
        requests_observed=request_count,
        trace=trace,
    )


def _stop_reason(
    *,
    route: Any,
    budget: ProbeBudget,
    elapsed_seconds: float,
    actions_attempted: int,
    requests_observed: int,
    challenge_detected: bool,
) -> str:
    if challenge_detected:
        return "challenge_detected"
    if elapsed_seconds >= budget.seconds:
        return "time_budget_exhausted"
    if actions_attempted >= budget.max_actions:
        return "action_budget_exhausted"
    if requests_observed >= budget.max_requests:
        return "request_budget_exhausted"
    if budget.stop_on_structured_match and _route_is_structured_match(route, budget):
        return "structured_match"
    return "continue_browser_probe"


def _route_is_structured_match(route: Any, budget: ProbeBudget) -> bool:
    if not isinstance(route, dict):
        return False
    if not _is_direct_capability(route):
        return False
    return float(route.get("confidence") or 0.0) >= float(budget.min_goal_confidence)


def _mark_discovered_by_probe(capabilities: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    marked: List[Dict[str, Any]] = []
    for capability in capabilities:
        if not isinstance(capability, dict):
            continue
        cloned = dict(capability)
        meta = dict(cloned.get("meta") or {})
        meta["discovered_by"] = "probe"
        cloned["meta"] = meta
        marked.append(cloned)
    return marked


def _is_direct_capability(capability: Dict[str, Any]) -> bool:
    source_type = str(capability.get("source_type") or "")
    if source_type in DIRECT_SOURCE_TYPES:
        return True
    side_effect = str(capability.get("side_effect") or "")
    return source_type in {"html_link", "download", "route_transition"} and side_effect == "read"


def _is_browser_action_capability(capability: Dict[str, Any]) -> bool:
    source_type = str(capability.get("source_type") or "")
    side_effect = str(capability.get("side_effect") or "")
    return (
        source_type in BROWSER_SOURCE_TYPES
        or source_type.startswith("browser_")
        or side_effect in {"browser_mutation", "capture"}
        or side_effect.startswith("browser_")
    )


def _candidate_summary(capability: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(capability, dict):
        return None
    return {
        "id": capability.get("id"),
        "tool_name": capability.get("tool_name"),
        "source_type": capability.get("source_type"),
        "side_effect": capability.get("side_effect"),
        "confidence": capability.get("confidence"),
    }


def _observed_endpoints(session: Dict[str, Any]) -> List[Dict[str, Any]]:
    sniffer = session.get("sniffer") if isinstance(session, dict) else None
    get_endpoints = getattr(sniffer, "get_endpoints", None)
    if callable(get_endpoints):
        try:
            endpoints = get_endpoints()
            return [endpoint for endpoint in endpoints or [] if isinstance(endpoint, dict)]
        except Exception:
            return []
    endpoints = session.get("observed_endpoints") if isinstance(session, dict) else None
    return [endpoint for endpoint in endpoints or [] if isinstance(endpoint, dict)]


def _challenge_detected(session: Dict[str, Any]) -> bool:
    if bool(session.get("challenge_detected")):
        return True
    events = session.get("challenge_events") or []
    if not isinstance(events, list):
        return False
    return any(
        isinstance(event, dict)
        and str(event.get("status") or event.get("outcome") or "").lower()
        in {"blocked", "detected", "pending"}
        for event in events
    )


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Task 8 Wave 2 — the real observe -> compile -> verify -> promote -> stop loop.
# ---------------------------------------------------------------------------


def _origin_of(url: str) -> str:
    """Return ``scheme://host[:port]`` for *url*, or ``""`` if unparseable."""
    parsed = urllib.parse.urlparse(str(url or ""))
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}"


def _allowed_origins(url: str, session: Dict[str, Any]) -> Set[str]:
    """Origins the probe loop is permitted to promote capabilities from."""
    origins: Set[str] = set()
    primary = _origin_of(url)
    if primary:
        origins.add(primary)
    target = session.get("target") if isinstance(session, dict) else None
    if target:
        target_origin = _origin_of(str(target))
        if target_origin:
            origins.add(target_origin)
    explicit = session.get("allowed_origins") if isinstance(session, dict) else None
    if isinstance(explicit, (list, tuple, set)):
        origins.update(str(origin) for origin in explicit if origin)
    return origins


def _observation_from_endpoint(call: Dict[str, Any]) -> Optional[ProbeObservation]:
    """Build a :class:`ProbeObservation` from one of H3's ``get_endpoints()`` entries."""
    if not isinstance(call, dict):
        return None
    url = str(call.get("url") or "")
    if not url:
        return None
    response = call.get("response") if isinstance(call.get("response"), dict) else None
    status_code: Optional[int] = None
    response_schema = None
    if response is not None:
        raw_status = response.get("status")
        status_code = raw_status if isinstance(raw_status, int) else None
        raw_schema = response.get("body_schema")
        if raw_schema not in (None, "non-json"):
            response_schema = normalize_output_schema(raw_schema)
    request_schema = None
    raw_request_schema = call.get("request_body_schema")
    if raw_request_schema is not None:
        request_schema = normalize_output_schema(raw_request_schema)
    return ProbeObservation(
        method=str(call.get("method") or "GET").upper(),
        url=url,
        origin=_origin_of(url),
        request_schema=request_schema,
        response_schema=response_schema,
        status_code=status_code,
        source_head="H3",
    )


def _obs_key(call: Dict[str, Any]) -> str:
    url = str(call.get("url") or "")
    parsed = urllib.parse.urlparse(url)
    method = str(call.get("method") or "GET").upper()
    return f"{method}:{parsed.netloc}{parsed.path}"


def _resolve_auth_handle(
    session: Dict[str, Any],
    observation: ProbeObservation,
    header_names: List[str],
) -> Optional[Dict[str, str]]:
    """Resolve an H6 opaque handle for *header_names*, never an inline value.

    Returns ``None`` when no vault is attached to the session, or no vault
    entry is scoped to this observation's domain -- in which case the
    candidate stays ``auth_required`` and unbound, and :func:`promotion_gate`
    must refuse to promote it (fail-closed; never falls back to a literal
    secret default).
    """
    if not header_names:
        return None
    vault = session.get("vault") if isinstance(session, dict) else None
    if vault is None:
        return None
    domain = urllib.parse.urlparse(observation.origin or observation.url).netloc
    is_allowed = getattr(vault, "is_secret_allowed", None)
    if not callable(is_allowed):
        return None
    for header_name in header_names:
        key_name = f"probe_auth::{domain}::{header_name.lower()}"
        try:
            if is_allowed(key_name, url=observation.url):
                return {"header": header_name, "vault_key": key_name}
        except Exception:
            continue
    return None


def _build_candidate(
    call: Dict[str, Any],
    observation: ProbeObservation,
    session: Dict[str, Any],
) -> PromotionCandidate:
    headers = call.get("headers") if isinstance(call.get("headers"), dict) else {}
    header_names = auth_header_names(headers)
    auth_handle = _resolve_auth_handle(session, observation, header_names)
    parsed = urllib.parse.urlparse(observation.url)
    inferred_binding: Dict[str, Any] = {
        "method": observation.method,
        "url": observation.url,
        "url_template": parsed.path or "/",
        "header_params": header_names,
        "auth_handle": auth_handle,
    }
    return PromotionCandidate(
        observation=observation,
        inferred_binding=inferred_binding,
        auth_required=bool(header_names),
        confidence=0.9,
    )


def _capability_from_candidate(
    candidate: PromotionCandidate,
    verifier_result: Any,
) -> Dict[str, Any]:
    observation = candidate.observation
    parsed = urllib.parse.urlparse(observation.url)
    slug = parsed.path.strip("/").replace("/", "_") or "root"
    tool_name = f"probe_{observation.method.lower()}_{slug}"[:64]
    verifier_status = getattr(verifier_result, "status", None) if verifier_result is not None else None
    return {
        "id": f"cap_{_hash_text(observation.method + observation.url)[:16]}",
        "tool_name": tool_name,
        "source_type": "observed_xhr",
        "side_effect": "read",
        "confidence": candidate.confidence,
        "input_schema": {"type": "object", "properties": {}, "required": []},
        "output_schema": observation.response_schema,
        "meta": {
            "action": "api_call",
            "method": observation.method,
            "url": observation.url,
            "source_head": "H3",
            "source_type": "observed_xhr",
            "header_params": candidate.inferred_binding.get("header_params", []),
            "auth_required": candidate.auth_required,
            "auth_handle": candidate.inferred_binding.get("auth_handle"),
            "response_schema": observation.response_schema,
            "verifier_status": verifier_status,
            "discovered_by": "probe",
        },
    }


def _select_next_action_candidate(
    session: Dict[str, Any],
    attempted: Set[str],
) -> Optional[Dict[str, Any]]:
    """Pick the next not-yet-attempted bounded action candidate, if any.

    Considers both stable navigation candidates (links/downloads/route
    transitions) and browser-action candidates (forms, buttons, ...) -- the
    latter so :func:`is_probe_action_permitted` gets a chance to refuse a
    mutating one (see ``_action_permitted`` in ``run_probe_loop``) rather
    than the probe loop silently ignoring it.
    """
    for capability in session.get("capabilities") or []:
        if not isinstance(capability, dict):
            continue
        candidate_id = str(capability.get("id") or capability.get("tool_name") or "")
        if not candidate_id or candidate_id in attempted:
            continue
        source_type = str(capability.get("source_type") or "")
        if source_type in STABLE_ACTION_SOURCE_TYPES or _is_browser_action_capability(capability):
            return capability
    return None


def _apply_probe_event(session: Dict[str, Any]) -> None:
    """Best-effort ``LifecycleEvent.PROBE`` application for the PROBING state.

    ``run_probe_loop`` is synchronous and has no kernel handle, so this only
    applies the event when the session already carries a live
    ``RuntimeStateMachine`` under ``session["runtime"]`` (as
    ``hydra_aci.kernel`` sessions do). Any transition error (event not valid
    from the current state) is swallowed -- the loop still runs; FSM
    bookkeeping is best-effort, never a hard requirement to probe.
    """
    runtime = session.get("runtime") if isinstance(session, dict) else None
    apply_event = getattr(runtime, "apply", None)
    if not callable(apply_event):
        return
    try:
        from .runtime.fsm import LifecycleEvent

        _run_maybe_async(_bounded(apply_event(LifecycleEvent.PROBE)))
    except Exception:
        pass


def _apply_challenge_event(session: Dict[str, Any]) -> None:
    """Best-effort ``LifecycleEvent.CHALLENGE`` application -- the production
    call site for the CHALLENGE lifecycle state, invoked from
    :func:`_bridge_challenge_events` the moment H7 detects a challenge during
    the probe loop (mirrors :func:`_apply_probe_event`). Applied only when the
    session carries a live ``RuntimeStateMachine`` under ``session["runtime"]``;
    any invalid transition is swallowed -- FSM bookkeeping is best-effort and
    never blocks the loop, which stops on the challenge regardless.
    """
    runtime = session.get("runtime") if isinstance(session, dict) else None
    apply_event = getattr(runtime, "apply", None)
    if not callable(apply_event):
        return
    try:
        from .runtime.fsm import LifecycleEvent

        _run_maybe_async(_bounded(apply_event(LifecycleEvent.CHALLENGE)))
    except Exception:
        pass


def _bridge_challenge_events(session: Dict[str, Any], page: Any) -> None:
    """Bridge H7's ``detect_challenge(page) -> Optional[str]`` into
    ``session["challenge_events"]`` -- the list :func:`_challenge_detected`
    already consumes. Without this bridge H7's detection never reaches the
    probe loop's stop-condition check. On detection this also applies
    ``LifecycleEvent.CHALLENGE`` (via :func:`_apply_challenge_event`) so the
    session FSM transitions into the CHALLENGE state in production, not only in
    tests that call ``enter_challenge`` directly.
    """
    if page is None:
        return
    router = session.get("challenge_router") if isinstance(session, dict) else None
    detect = getattr(router, "detect_challenge", None)
    if not callable(detect):
        return
    try:
        challenge_type = _run_maybe_async(_bounded(detect(page)))
    except (asyncio.TimeoutError, TimeoutError):
        # THE BRIDGE, not the detector. Recorded so the loop can stop instead of
        # spending its remaining budget failing the same way at every other site.
        if isinstance(session, dict):
            session[_PROBE_BRIDGE_UNAVAILABLE] = True
        return
    except Exception:
        # A detector that merely raised: best-effort, tolerated, bridge is fine.
        return
    if not challenge_type:
        return
    events = session.setdefault("challenge_events", [])
    if isinstance(events, list):
        events.append({"type": challenge_type, "status": "detected", "source_head": "H7"})
        _apply_challenge_event(session)


def _maybe_login_and_promote_auth(session: Dict[str, Any], page: Any, url: str) -> None:
    """Best-effort: drive a login flow and promote its cookies into the
    exact vault-key convention :func:`_resolve_auth_handle` already knows how
    to look up, so an ``auth_required`` promotion candidate observed later in
    this same probe loop (e.g. an XHR carrying a ``Cookie`` header) can be
    satisfied by the freshly promoted signer instead of staying permanently
    unbound (Task 9 Wave 2: ties :class:`~hydra_aci.auth.sessions.
    LoginOrchestrator` into the Task 8 auth-required promotion gate).

    Gated on ``session["login_credentials"]`` (a mapping of field role to
    either a plaintext non-secret value or an opaque
    :class:`~hydra_aci.heads.head6_vault.SecretHandle`) plus a live
    ``session["vault"]``/``session["camouflage"]``/*page* — absent any of
    these this is a no-op. Runs at most once per session
    (``session["_login_promote_attempted"]``). Never raises and never
    inlines a plaintext secret into ``session["events"]`` -- only a
    redaction-safe outcome shape, matching :meth:`LoginOrchestrator.login`'s
    own contract.
    """
    if not isinstance(session, dict) or session.get("_login_promote_attempted"):
        return
    session["_login_promote_attempted"] = True

    credentials = session.get("login_credentials")
    vault = session.get("vault")
    camouflage = session.get("camouflage")
    if page is None or not credentials or vault is None or camouflage is None:
        return

    domain = urllib.parse.urlparse(str(url or "")).netloc
    session_id = str(session.get("session_id") or session.get("id") or "")

    try:
        orchestrator = LoginOrchestrator()
        result = _run_maybe_async(
            _bounded(
                orchestrator.login(
                    session, page, domain, credentials, camouflage, vault, session_id
                ),
                _PROBE_ACTION_DEADLINE_SECONDS,
            )
        )
    except Exception as exc:
        session.setdefault("events", []).append(
            {"source": "auth", "event": "login_failed", "reason": exc.__class__.__name__}
        )
        return

    session["login_result"] = {k: v for k, v in (result or {}).items() if k != "promoted_signer"}
    if not isinstance(result, dict) or not result.get("success") or result.get("promoted_signer") is None:
        return

    # Bridge the promoted cookie into the probe_auth::{domain}::cookie vault
    # key _resolve_auth_handle looks up -- reading it back from the vault
    # (never invented here) only for the instant it takes to re-scope it
    # under this convention; never logged, returned, or held beyond this
    # call frame.
    cookie_value: Optional[str] = None
    try:
        promoted_key = f"__promoted_cookie__:{session_id}"
        cookie_value = vault.get_secret(promoted_key, domain=domain, session=session_id)
        vault.set_secret(f"probe_auth::{domain}::cookie", cookie_value, domain=domain)
    except Exception:
        pass
    finally:
        del cookie_value


def _perform_navigate(session: Dict[str, Any], page: Any, url: str) -> None:
    """Take one bounded navigate action through H5, or a test-injected hook.

    ``session["_probe_navigate"]`` is a TEST-ONLY integration seam: a
    zero-arg callable (sync or async) that performs (or simulates) the
    navigation -- e.g. a hermetic ``FakePage.fire_xhr`` call standing in for
    the traffic a real navigation would produce. It must never be treated as
    -- or become -- a production H5 bypass.

    In production, navigation is driven EXCLUSIVELY through Head 5's
    ``BiometricCamouflage.human_navigate`` (``session["camouflage"]``). When
    H5 is absent or malformed (``human_navigate`` missing/not callable) this
    raises :class:`ProbeNavigationRefused` -- fail closed. There is no raw
    ``page.goto`` fallback: H5 is the only owner of browser navigation.
    """
    hook = session.get("_probe_navigate") if isinstance(session, dict) else None
    if callable(hook):
        _run_maybe_async(_bounded(hook(), _PROBE_ACTION_DEADLINE_SECONDS))
        return
    camouflage = session.get("camouflage") if isinstance(session, dict) else None
    human_navigate = getattr(camouflage, "human_navigate", None)
    if callable(human_navigate):
        _run_maybe_async(_bounded(human_navigate(page, url), _PROBE_ACTION_DEADLINE_SECONDS))
        return
    raise ProbeNavigationRefused(
        "H5 camouflage.human_navigate is absent or not callable; refusing "
        "to navigate (fail closed)."
    )


def _suspend_browser(session: Dict[str, Any]) -> None:
    """Best-effort close/suspend once a direct route has been verified."""
    enclave = session.get("enclave") if isinstance(session, dict) else None
    stop = getattr(enclave, "stop", None) or getattr(enclave, "close", None)
    if callable(stop):
        try:
            _run_maybe_async(_bounded(stop()))
        except Exception:
            pass
    if isinstance(session, dict):
        session["_probe_browser_suspended"] = True


def _engine_context(session: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "goal_complexity": session.get("goal_complexity", "probe_compatible"),
        "hostile": bool(session.get("hostile", False)),
        "remote_scale": bool(session.get("remote_scale", False)),
        "config": session.get("config"),
        "lightpanda_url": session.get("lightpanda_url"),
        "cdp_url": session.get("cdp_url"),
        "browserbase_api_key": session.get("browserbase_api_key"),
        "available_backends": session.get("available_backends"),
    }


def promotion_gate(
    candidate: PromotionCandidate,
    *,
    verifier_result: Any,
    budget: ProbeBudget,
    allowed_origins: Optional[List[str]] = None,
) -> bool:
    """Decide whether an observed request may be promoted to a direct capability.

    This is the single choke point ``run_probe_loop`` must call before adding
    a :class:`~hydra_aci.runtime.probe_types.PromotionCandidate` to
    ``ProbeResult.direct_capabilities``. A candidate may be promoted only
    when all of the following hold:

    * ``candidate.observation.response_schema`` is present (schema
      validation).
    * ``candidate.auth_required`` is either ``False`` or already bound to an
      H6 auth handle (never a literal secret default).
    * ``candidate.observation.origin`` is a member of ``allowed_origins``
      (origin-escape guard).
    * ``verifier_result`` reports a passing
      ``CompiledCapabilityVerifier.verify_compiled`` outcome (out-of-browser
      replay equivalence), not merely a successful in-browser observation.

    Args:
        candidate: The inferred binding plus its source observation.
        verifier_result: The ``VerifierResult`` returned by
            ``CompiledCapabilityVerifier.verify_compiled`` for this
            candidate.
        budget: Active :class:`ProbeBudget`, consulted for
            ``min_goal_confidence`` and the Wave-2 stop-condition fields.
        allowed_origins: Origins the session is permitted to promote
            capabilities from; defaults to the candidate's own observed
            origin when ``None``.

    Returns:
        ``True`` only when the candidate is verified, schema-complete,
        auth-safe, and origin-scoped.
    """

    if candidate.observation.response_schema is None:
        return False
    if candidate.auth_required and not candidate.inferred_binding.get("auth_handle"):
        return False
    origins = set(allowed_origins) if allowed_origins is not None else {candidate.observation.origin}
    if candidate.observation.origin not in origins:
        return False
    if verifier_result is None:
        return False
    if getattr(verifier_result, "status", None) != "verified":
        return False
    if getattr(verifier_result, "passed", None) is not True:
        return False
    return True


def run_probe_loop(
    url: str,
    session: Dict[str, Any],
    budget: ProbeBudget,
    *,
    engine: Any = None,
    verifier: Any = None,
    executor: Any = None,
    step_limit: Optional[int] = None,
    cancel_event: Optional["threading.Event"] = None,
) -> ProbeResult:
    """Run the real observe -> compile -> verify -> promote -> stop probe loop.

    Unlike :func:`probe_site` (a pure decision function evaluated once against
    a mounted session snapshot), ``run_probe_loop`` is the active iteration:
    each step captures H3 observations, compiles a promotion candidate,
    verifies it out-of-browser via ``verifier`` (a
    ``hydra_aci.verifier.CompiledCapabilityVerifier``), and re-evaluates
    :func:`probe_site`'s stop conditions (plus the Wave-2 policy-denied,
    origin-escape, and info-gain-stall conditions on ``budget``) after every
    step. Every browser effect routes through Head 5's
    :func:`~hydra_aci.heads.head5_camouflage.is_probe_action_permitted` gate;
    only bounded read-only/navigation/expand/paginate actions are ever taken
    -- this function never auto-submits a mutating form.

    Assumes H1+H8 discovery already ran (``session`` is a mounted session
    dict, as produced by ``hydra_aci.runtime.orchestrator.HydraOrchestrator
    .mount``); if a sufficient direct route already exists, this returns
    immediately via :func:`probe_site` without touching a browser at all.

    ``cancel_event``, when provided, is checked at the top of every loop
    iteration; once set the loop stops immediately with
    ``stop_reason="cancelled"`` and performs no further session mutation --
    the cooperative-cancellation seam :meth:`HydraSDK._run_probe_loop_bounded`
    uses to stop a timed-out worker from mutating a session its caller has
    already moved on from.
    """

    session_id = str(session.get("session_id") or session.get("id") or "probe-session")
    allowed_origins = _allowed_origins(url, session)

    # (b) A sufficient direct route already exists (or a hard stop condition
    # already applies) -- decide without ever touching a browser.
    initial = probe_site(url, session, budget)
    if not initial.should_continue_browser:
        return initial

    # (c) Engine selection is pure policy; it never launches anything itself.
    resolved_engine = engine or select_engine(_engine_context(session))
    session["_probe_engine"] = resolved_engine

    page = session.get("page")

    # (d) Ensure H3 is attached BEFORE any H5 navigation.
    sniffer = session.get("sniffer")
    if sniffer is None:
        sniffer = NetworkSniffer()
        session["sniffer"] = sniffer
    if page is not None and not session.get("_probe_sniffer_attached"):
        sniffer.attach(page)
        session["_probe_sniffer_attached"] = True

    # (g) Record that this session is actively probing.
    _apply_probe_event(session)

    trace: List[Dict[str, Any]] = []
    seen_keys: Set[str] = set()
    attempted_actions: Set[str] = set()
    stalled_steps = 0
    policy_denials = 0
    origin_escapes = 0
    actions_attempted = 0
    step_index = 0
    stop_reason = "continue_browser_probe"
    max_steps = step_limit if step_limit is not None else budget.max_actions
    navigated = page is None  # nothing to navigate if there is no page at all

    while True:
        # Cooperative cancellation: check FIRST, before any observation or
        # mutation this iteration would otherwise perform.
        if cancel_event is not None and cancel_event.is_set():
            stop_reason = "cancelled"
            break

        # A DEAD BRIDGE ENDS THE PROBE. Checked here, beside cancellation,
        # because both mean "this loop cannot usefully continue" -- and a fact
        # nobody acts on is the shape of three other defects in this project.
        if isinstance(session, dict) and session.get(_PROBE_BRIDGE_UNAVAILABLE):
            stop_reason = "probe_bridge_unavailable"
            break

        # (h) Bridge H7 challenge detection into session["challenge_events"].
        _bridge_challenge_events(session, page)

        # ...AND ACT ON A DEAD BRIDGE IMMEDIATELY. The check at the top of the
        # loop only sees the flag on the NEXT iteration, but the navigate below
        # runs in THIS one -- so a top-only check let the probe spend its action
        # deadline before noticing what the previous line had already proved.
        if isinstance(session, dict) and session.get(_PROBE_BRIDGE_UNAVAILABLE):
            stop_reason = "probe_bridge_unavailable"
            break

        # (i) Once navigated, best-effort drive a configured login flow and
        # promote its cookies so a later auth_required candidate can bind.
        if navigated:
            _maybe_login_and_promote_auth(session, page, url)

        current = probe_site(url, session, budget, actions_attempted=actions_attempted)
        if not current.should_continue_browser:
            stop_reason = current.stop_reason
            break
        if step_index >= max_steps:
            stop_reason = "action_budget_exhausted"
            break

        # (e) One bounded navigate action, taken exactly once, before any
        # observation -- only ever "navigate", never a mutating action.
        if not navigated:
            if not is_probe_action_permitted("navigate"):
                # Fail closed: no capability is promoted, and we stop rather
                # than silently continuing as if navigation had happened.
                trace.append({"step": step_index, "action": "policy_denied"})
                stop_reason = "policy_denied"
                break
            try:
                _perform_navigate(session, page, url)
            except ProbeNavigationRefused:
                # H5 absent/malformed -- fail closed, no capability promoted.
                trace.append({"step": step_index, "action": "navigation_refused"})
                stop_reason = "h5_unavailable"
                break
            actions_attempted += 1
            trace.append({"step": step_index, "action": "navigate"})
            navigated = True
            step_index += 1
            continue

        # Capture H3 observations and run the promotion gate on anything new.
        observed_calls = _collect_observations(sniffer)
        new_calls = [call for call in observed_calls if _obs_key(call) not in seen_keys]
        info_gained = bool(new_calls)
        promoted_this_step = 0

        for call in new_calls:
            seen_keys.add(_obs_key(call))
            observation = _observation_from_endpoint(call)
            if observation is None:
                continue
            side_effect = classify_http_operation(observation.method, observation.url)
            if side_effect not in (SideEffect.READ_ONLY, SideEffect.IDEMPOTENT_WRITE):
                continue
            candidate = _build_candidate(call, observation, session)
            verifier_result = None
            if verifier is not None:
                try:
                    verifier_result = verifier.verify_compiled(
                        observation, candidate.inferred_binding, executor, session_id
                    )
                except Exception:
                    verifier_result = None
            if not promotion_gate(
                candidate,
                verifier_result=verifier_result,
                budget=budget,
                allowed_origins=list(allowed_origins),
            ):
                continue

            capability = _capability_from_candidate(candidate, verifier_result)
            capabilities = session.setdefault("capabilities", [])
            capabilities.append(capability)
            promoted_this_step += 1
            # A verified direct route now exists: recognize it via the same
            # structured-match path probe_site already uses, rather than
            # inventing a second "good enough, stop" rule.
            route_plan = session.setdefault("route_plan", {})
            if not isinstance(route_plan, dict):
                route_plan = {}
                session["route_plan"] = route_plan
            if not route_plan.get("route"):
                route_plan["route"] = capability

        trace.append(
            {
                "step": step_index,
                "action": "observe",
                "info_gained": info_gained,
                "promoted": promoted_this_step,
            }
        )
        stalled_steps = 0 if info_gained else stalled_steps + 1
        step_index += 1
        if stalled_steps >= budget.max_stalled_steps:
            stop_reason = "no_information_gain"
            break

        # (f continued) Pick the next bounded action candidate, if any.
        next_capability = _select_next_action_candidate(session, attempted_actions)
        if next_capability is None:
            if not info_gained:
                stop_reason = "no_information_gain"
                break
            continue

        candidate_id = str(next_capability.get("id") or next_capability.get("tool_name") or "")
        attempted_actions.add(candidate_id)
        candidate_url = str((next_capability.get("meta") or {}).get("url") or "")
        candidate_origin = _origin_of(candidate_url)
        if candidate_origin and allowed_origins and candidate_origin not in allowed_origins:
            origin_escapes += 1
            trace.append({"step": step_index, "action": "origin_escape"})
            if origin_escapes > budget.max_origin_escapes:
                stop_reason = "origin_escape"
                break
            continue

        side_effect_label = str(next_capability.get("side_effect") or "")
        if not is_probe_action_permitted("navigate", side_effect=side_effect_label):
            policy_denials += 1
            trace.append({"step": step_index, "action": "policy_denied"})
            if policy_denials > budget.max_policy_denials:
                stop_reason = "policy_denied"
                break
            continue

        if page is not None:
            try:
                _perform_navigate(session, page, candidate_url or url)
            except ProbeNavigationRefused:
                trace.append({"step": step_index, "action": "navigation_refused"})
                stop_reason = "h5_unavailable"
                break
        actions_attempted += 1
        trace.append({"step": step_index, "action": "navigate"})

    # (j) Close/suspend the browser once a direct route has been verified.
    has_verified_direct = any(
        isinstance(cap, dict) and cap.get("meta", {}).get("verifier_status") == "verified"
        for cap in session.get("capabilities") or []
    )
    if has_verified_direct and page is not None:
        _suspend_browser(session)

    final = probe_site(url, session, budget, actions_attempted=actions_attempted)
    final.stop_reason = stop_reason
    final.should_continue_browser = False
    final.trace = trace
    return final


def _collect_observations(sniffer: Any) -> List[Dict[str, Any]]:
    get_endpoints = getattr(sniffer, "get_endpoints", None)
    if not callable(get_endpoints):
        return []
    try:
        endpoints = get_endpoints()
    except Exception:
        return []
    return [endpoint for endpoint in endpoints or [] if isinstance(endpoint, dict)]
