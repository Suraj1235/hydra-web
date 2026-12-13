"""The goal-first Hydra run contract (plan.md Task 1, S3.1/3.2).

``RunRequest``/``RunResult``/``RunStatus`` are the ONE typed shape every
surface (SDK, CLI, MCP stdio, MCP HTTP, daemon) is meant to converge on.
This module is intentionally dependency-light -- plain dataclasses and an
``Enum`` only -- so importing it (and therefore importing ``hydra_aci`` for a
structured API/MCP task) never pulls in Playwright/Camoufox/NumPy/etc.

``merge_legacy_run_result`` is the additive bridge: it takes the existing
``OrchestrationRuntime._agent_loop`` return dict (unchanged) and layers the
new canonical fields on top under NEW keys, so no existing consumer of the
legacy ``status``/``stop_reason`` strings breaks.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class RunStatus(str, Enum):
    """Canonical run outcome (plan.md L1021-1028)."""

    VERIFIED = "verified"
    PARTIAL = "partial"
    NEEDS_AUTH = "needs_auth"
    NEEDS_CLARIFICATION = "needs_clarification"
    NEEDS_CONFIRMATION = "needs_confirmation"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True)
class RunRequest:
    """Canonical run request (plan.md L995-1006).

    ``credentials`` holds opaque H6 destination-credential handles only --
    never CAPTCHA/proxy/browser/search/extraction or other Hydra-
    infrastructure vendor keys (those are supplied once by the harness/
    provider layer, not repeated per-request).
    """

    goal: str
    target: str | None = None
    output_schema: dict[str, Any] | None = None
    credentials: dict[str, str] | None = None
    max_steps: int = 20
    timeout_seconds: float = 300.0
    side_effect_policy: str = "confirm_consequential"
    browser_policy: str = "adaptive_stealth"
    challenge_policy: str = "automatic_authorized"
    attachments: tuple[str, ...] = ()
    download_dir: str | None = None


@dataclass(frozen=True)
class RunResult:
    """Canonical run result (plan.md L1030-1043)."""

    run_id: str
    status: RunStatus
    answer: str | None
    data: Any
    destinations: tuple[str, ...]
    provenance: tuple[dict[str, Any], ...]
    verification: dict[str, Any]
    route_summary: dict[str, Any]
    recoverable: bool
    resume_token: str | None
    error: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "answer": self.answer,
            "data": self.data,
            "destinations": self.destinations,
            "provenance": self.provenance,
            "verification": self.verification,
            "route_summary": self.route_summary,
            "recoverable": self.recoverable,
            "resume_token": self.resume_token,
            "error": self.error,
        }


def _map_legacy_status(legacy: dict[str, Any]) -> tuple[RunStatus, bool, str | None]:
    """Map a legacy ``_agent_loop`` result dict to (status, recoverable, resume_token).

    Mirrors the exact shapes returned by ``orchestrator.py::_agent_loop``
    (read at orchestrator.py:903-956):

    - ``pending_human`` + ``kind == "mfa"``      -> NEEDS_AUTH (recoverable, resume)
    - ``pending_human`` + any other/missing kind -> NEEDS_CONFIRMATION (recoverable, resume)
    - ``max_steps_reached``                      -> PARTIAL (recoverable, no resume token)
    - ``no_tools_executed``                      -> NEEDS_CLARIFICATION
    - ``completed`` + verification.passed True   -> VERIFIED
    - ``completed`` without verification.passed  -> PARTIAL
    - ``failed``                                 -> FAILED
    - anything unrecognized                      -> BLOCKED (never default to VERIFIED)
    """
    status = legacy.get("status")

    if status == "pending_human":
        pending_action = legacy.get("pending_action")
        resume_token = legacy.get("resume_id")
        if not resume_token and isinstance(pending_action, dict):
            resume_token = pending_action.get("resume_id")
        if legacy.get("kind") == "mfa":
            return RunStatus.NEEDS_AUTH, True, resume_token
        return RunStatus.NEEDS_CONFIRMATION, True, resume_token

    if status == "max_steps_reached":
        return RunStatus.PARTIAL, True, None

    # A run that spent its FALLBACK budget is the same shape of outcome as one
    # that spent its steps: bounded, partial, and worth retrying with more room.
    # It is reported separately because the CAUSE differs -- raising max_steps
    # cannot help a run that never came close to its step budget (measured: 9 of
    # 40) -- but the mapping is deliberately identical, so nothing downstream has
    # to learn a new outcome kind.
    #
    # ⚠ REQUIRED, NOT OPTIONAL: the default below sends anything unrecognised to
    # BLOCKED, which is right for an unknown terminal and would be a lie here --
    # a recoverable partial run reported as "Hydra refused this on policy
    # grounds". Same trap the mount watchdog paid for.
    # ⚠ EVERY BUDGET TERMINAL, not just the new one. MEASURED on a real run
    # against https://example.com/:
    #
    #   status=budget_exhausted stop=corrective_turn_budget_exhausted steps=7
    #   mapped=BLOCKED recoverable=False
    #
    # BLOCKED is what a genuine POLICY REFUSAL produces -- an SSRF denial, a
    # challenge waiting on a human -- and it tells a calling agent "do not retry,
    # a human or a config change is needed". A run that merely spent a budget is
    # none of those: it kept its progress, and more room would help. THREE of the
    # orchestrator's own terminals had no branch here and fell to the defensive
    # default below:
    #
    #   budget_exhausted        the CORRECTION-turn ceiling
    #   wall_budget_exhausted   documented in the loop as "a BOUNDED run that
    #                           kept its partial progress"
    #   fallback_budget_exhausted
    #
    # This is the defect `ac32cf8` fixed for the mount watchdog -- a slow host
    # reported as a refusal -- reached from the other side: there the PRODUCER
    # stamped the wrong status, here the MAP invents one.
    if status in ("fallback_budget_exhausted", "budget_exhausted", "wall_budget_exhausted"):
        return RunStatus.PARTIAL, True, None

    # A driver that named non-existent tools turn after turn executed NOTHING, so
    # there is no partial progress to resume -- but it is a driver failure, not
    # Hydra refusing on policy grounds.
    if status == "driver_made_no_progress":
        return RunStatus.FAILED, False, None
    # A host that answered 429 asked us to come back later; the run failed, and
    # coming back is the right next move -- recoverable, unlike a refusal.
    # (orchestrator `_stamp_rate_limited`; measured on wayfair, 2026-09-02.)
    if legacy.get("stop_reason") == "rate_limited":
        return RunStatus.FAILED, True, None

    if status == "no_tools_executed":
        return RunStatus.NEEDS_CLARIFICATION, False, None

    if status == "completed":
        verification = legacy.get("verification")
        passed = isinstance(verification, dict) and verification.get("passed") is True
        # ...AND THE RUN MUST NOT HAVE DEMOTED ITSELF.
        #
        # The loop computes `succeeded_and_verified` (orchestrator.py:8114-8142)
        # carrying the empty-answer demotion and the grounding demotion, then
        # consumes it at EXACTLY ONE place: `stop_reason` (:8177). `status` stays
        # "completed" (:8163, gated on `succeeded` fixed at :8079 BEFORE any
        # demotion) and `verification` stays the LAST STEP's single-entry block
        # (:8187-8189), so this branch used to certify a run the loop had just
        # refused to certify. MEASURED by execution:
        #
        #   {'status':'completed','stop_reason':'policy_reported_done_unverified',
        #    'verification':{'passed':True}}                     -> VERIFIED
        #   {'status':'completed','stop_reason':'no_answer_found', ...} -> VERIFIED
        #
        # Three demotions were invisible to the caller this way: the empty
        # answer, the grounding check, and `_guard_run_answer`'s no_answer_found.
        # Found by a council whose three seats each hit it independently before
        # answering the question they were convened for.
        #
        # Gated on the run's OWN published terminal rather than re-deriving the
        # verdict here: the loop already decided, and a second opinion in this
        # file is what let the two disagree. Fail-safe by construction -- a future
        # terminal that forgets "verified_success" reads as PARTIAL, never as a
        # false certification.
        self_certified = legacy.get("stop_reason") == "verified_success"
        return (
            (RunStatus.VERIFIED if (passed and self_certified) else RunStatus.PARTIAL),
            False,
            None,
        )

    if status == "failed":
        return RunStatus.FAILED, False, None

    # Defensive: an unrecognized/absent legacy status must never be reported
    # as VERIFIED -- fail closed to BLOCKED instead.
    return RunStatus.BLOCKED, False, None


def _extract_answer(legacy: dict[str, Any]) -> str | None:
    """The run's answer: the LATEST entry that actually carries one.

    This read `results[-1]["answer"]` -- literally the last entry -- and the tail
    of a history is the most likely place for a failure, which makes it the worst
    place to read from. MEASURED on R09 under the board's own conditions:

        [1] direct_fetch_data ok=True   "Static app data query completed ..."
        [2] direct_fetch_data ok=True   "Static app data query completed ..."
        [3] direct_fetch_data ok=False  ''
        [4] direct_fetch_data ok=False  ''
        answer: ''

    The run resolved the right endpoint and retrieved the data, and reported
    nothing, because two failed follow-ups came after the successes. Every
    downstream consumer -- including the empty-answer recovery -- then saw a
    blank. Any run whose final step fails (a timed-out scroll, a refused repeat
    read, a 404 on a follow-up) lost whatever the earlier steps established.

    The test is whether an entry CARRIES an answer, not whether it succeeded.
    Skipping failed entries outright broke eight existing tests, and correctly
    so: the grounding-bounce path deliberately stamps a corrected answer onto an
    entry it marks failed, and the anti-fabrication replacement depends on that
    entry being read. The failing follow-ups in the measurement above carry no
    `answer` key at all, so presence alone separates the two cases without
    touching a mechanism that was working.

    An explicit empty answer is still honoured where one was stamped -- that is a
    statement that there is no answer, not an absence of one.
    """
    last = legacy.get("results")
    if isinstance(last, list) and last:
        for tail in reversed(last):
            if isinstance(tail, dict) and isinstance(tail.get("answer"), str):
                return tail["answer"]
    error = legacy.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str):
            return message
    return None


def _extract_data(legacy: dict[str, Any]) -> Any:
    """The newest payload any step produced -- not whatever the last entry was.

    THE TAIL IS NOT THE PAYLOAD ANY MORE. `_capture_completion_evidence`
    (`orchestrator.py:4301`) appends a readback entry at every completion exit,
    carrying `result` but no `output`. Reading `results[-1]["output"]` therefore
    returned `None` on every run that reached a completion exit. MEASURED live on
    `https://httpbin.org/forms/post`, 7 steps, `verified_success`:

        [6] tool='click_submit_order'    output=dict(1039)
        [7] tool='extract_page_content'  output=NoneType(0)   <- the readback

    The retrieved payload was still in the run; nothing looked at it.

    This is `_extract_answer`'s rule (just above), applied to the field beside
    it: walk backwards for the first entry that CARRIES the key. Its docstring
    already describes this exact shape -- "any run whose final step fails ... lost
    whatever the earlier steps established" -- and a readback appended after the
    work is the same shape as a failed follow-up. Reused, not re-invented.

    PRESENCE, not truthiness: an `output` of `[]` is a statement that the page had
    no rows, and must not be skipped over in favour of an older non-empty one.
    Presence, not success, for the reason `_extract_answer` records: an entry the
    run marked failed may still carry the payload, and skipping failed entries
    outright broke eight tests there.
    """
    last = legacy.get("results")
    if isinstance(last, list) and last:
        for tail in reversed(last):
            if isinstance(tail, dict) and "output" in tail:
                return tail["output"]
    return None


def _extract_provenance(legacy: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    trace = legacy.get("trace")
    if isinstance(trace, list):
        return tuple(entry for entry in trace if isinstance(entry, dict))
    return ()


def restamp_run_status(result: dict[str, Any]) -> dict[str, Any]:
    """Recompute the canonical verdict after a result's legacy ``status`` changed.

    `merge_legacy_run_result` stamps `run_status` ONCE, from the legacy status a
    result carried at the time. A recovery hop then composes its result as
    ``{**walled, "status": "completed", ...}``, which changes the legacy status
    and leaves the canonical stamp behind -- so the two disagree.

    MEASURED live on the DataDome-walled wine.com, through the archived-copy
    last resort:

        status      completed
        run_status  failed        <-- inherited from the mount failure
        answer      490 chars quoting four real prices with their source

    `run_status` is the run contract's own enum and the field callers are told to
    branch on, so the documented thing to do with that result is discard it.

    Deliberately delegates to `_map_legacy_status` rather than deciding anything
    itself: that function is the single owner of "legacy dict -> verdict", and a
    second opinion in a second place is the exact mistake that let a demoted run
    report `verified_success`. In particular a run whose own terminal is not
    `verified_success` can never be promoted to VERIFIED here.

    Mutates and returns *result*, so a caller can restamp in place at the end of
    composing it.
    """
    run_status, recoverable, resume_token = _map_legacy_status(result)
    result["run_status"] = run_status.value
    result["recoverable"] = recoverable
    result["resume_token"] = resume_token
    return result


def merge_legacy_run_result(
    request: RunRequest,
    legacy: dict[str, Any],
    *,
    run_id: str,
) -> dict[str, Any]:
    """Layer the canonical run-contract fields onto a legacy result dict.

    Every original ``legacy`` key/value -- including the pinned literal
    ``status`` string ('completed'/'failed'/'pending_human'/
    'max_steps_reached'/'no_tools_executed') and ``stop_reason`` -- is
    preserved UNCHANGED. The new canonical enum is exposed under the NEW key
    ``run_status``; the legacy ``status`` key is never overwritten.
    """
    run_status, recoverable, resume_token = _map_legacy_status(legacy)

    destinations: tuple[str, ...] = ()
    # A run that visited SEVERAL destinations carries them itself. This key is
    # listed after `**legacy` in the merged dict below, so without this the
    # single-valued derivation would overwrite what such a run reported. Strictly
    # additive -- no legacy dict carries `destinations` on the single path, so the
    # request-target fallback still runs for every existing caller.
    carried = legacy.get("destinations")
    if isinstance(carried, (tuple, list)) and carried:
        destinations = tuple(str(d) for d in carried if isinstance(d, str) and d)
    if not destinations:
        target = request.target or legacy.get("target")
        if isinstance(target, str) and target:
            destinations = (target,)

    error = legacy.get("error")
    if error is not None and not isinstance(error, dict):
        error = {"message": str(error)}

    verification = legacy.get("verification")
    if not isinstance(verification, dict):
        verification = {}

    route_summary = legacy.get("route_plan")
    if not isinstance(route_summary, dict):
        route_summary = {}

    try:
        from .dependency_mode import resolve_mode

        dependency_mode = resolve_mode(None).value
    except Exception:
        dependency_mode = None

    merged: dict[str, Any] = {
        **legacy,
        "run_id": run_id,
        "run_status": run_status.value,
        "answer": _extract_answer(legacy),
        "data": _extract_data(legacy),
        "destinations": destinations,
        "provenance": _extract_provenance(legacy),
        "route_summary": route_summary,
        "recoverable": recoverable,
        "resume_token": resume_token,
        "error": error,
        "dependency_mode": dependency_mode,
    }
    return merged
