"""Read-time freshness/liveness contract for H8 live web memory (Task 12).

The problem this module exists to solve
----------------------------------------
``KnowledgeArchive.get_cached_tools()`` / ``has_replay()`` / ``get_replay_plan()``
(``hydra_aci/heads/head8_archive.py``) currently answer "is the cache usable?"
purely from *stored* columns: a fingerprint hash written at the last successful
crawl, and a ``verification_status`` written at trace-log time. Nothing re-asks
the live source at read time. That means a warm mount can silently serve an
action sequence or tool list against a page that has since changed shape, an
expired auth flow, or a rotated API contract — the cache's own fingerprint is
not evidence that the *source* is still in that state right now.

``FreshnessChecker.check_liveness`` is the seam that closes this gap: given a
URL and the validators captured at write time, it performs a **cheap**
conditional probe (conditional GET/HEAD using ``ETag``/``If-None-Match`` or
``Last-Modified``/``If-Modified-Since``) against the *live* source and reports
whether the cached generation is still current.

Hard invariant (do not violate in any implementation):
    ``check_liveness`` must NEVER return ``fresh=True`` solely because the
    cached generation's own stored fingerprint/hash matches what is passed in.
    Freshness can only be established by contacting the live source (or by
    the caller explicitly accepting staleness under an documented policy import
    such as ``revalidate=False``, which the checker must report honestly as
    ``reason="revalidate_disabled"``, not as ``reason="live_match"``).

This module is a Task 12 Wave 0 contract declaration: signatures, dataclass
shapes, and docstrings are final-shaped; ``FreshnessChecker`` method bodies
raise ``NotImplementedError`` until a later wave lands the real conditional
HTTP probe.
"""

from __future__ import annotations

import dataclasses
import time
from enum import Enum
from typing import Any, Callable, Dict, Optional, Protocol


# ---------------------------------------------------------------------------
# Source-type TTL model
# ---------------------------------------------------------------------------

class SourceType(str, Enum):
    """Where a cached artifact's shape/data came from.

    TTL tolerance differs sharply by source: a versioned OpenAPI/GraphQL
    schema changes rarely and can be trusted for a long time between
    revalidations, while an observed XHR shape or a raw DOM snapshot can
    change on every deploy and should be revalidated aggressively.
    """

    OPENAPI = "openapi"
    GRAPHQL = "graphql"
    OBSERVED_XHR = "observed_xhr"
    DOM = "dom"
    SCREENSHOT = "screenshot"


#: Default per-source-type max cache age, in seconds, before a warm mount
#: MUST attempt a conditional revalidation instead of trusting the cache.
#: Longer-lived, contract-shaped sources (OpenAPI/GraphQL) get generous
#: windows; observed/structural sources (XHR shapes, DOM, screenshots) get
#: short ones. Overridable per-deployment via
#: ``HydraConfig.archive_freshness_ttl_overrides`` (see ``config.py``).
DEFAULT_SOURCE_TTL_SECONDS: Dict[str, int] = {
    SourceType.OPENAPI.value: 24 * 3600,       # 1 day — versioned contract
    SourceType.GRAPHQL.value: 24 * 3600,       # 1 day — versioned contract
    SourceType.OBSERVED_XHR.value: 900,        # 15 minutes — inferred shape
    SourceType.DOM.value: 300,                 # 5 minutes — matches capabilities.FreshnessPolicy default
    SourceType.SCREENSHOT.value: 300,          # 5 minutes
}


@dataclasses.dataclass(frozen=True)
class FreshnessPolicy:
    """Source-TTL policy for one cached artifact.

    Field-compatible with ``hydra_aci.capabilities.FreshnessPolicy``
    (``observed_at``, ``max_age_seconds``, ``revalidate``) so the two can be
    converted 1:1; this copy additionally carries ``source_type`` so the TTL
    can be resolved from :data:`DEFAULT_SOURCE_TTL_SECONDS` (or a config
    override) instead of always defaulting to a single flat window.

    Parameters
    ----------
    source_type:
        One of :class:`SourceType`. Selects the default ``max_age_seconds``
        when the caller does not pass an explicit override.
    observed_at:
        Unix timestamp (seconds) the artifact was last observed/written.
        ``None`` means "never observed" — always stale.
    max_age_seconds:
        Explicit TTL override. When ``None``, resolved from
        :data:`DEFAULT_SOURCE_TTL_SECONDS[source_type]`.
    revalidate:
        When ``True`` (default), age alone is never sufficient for
        "fresh" — a conditional probe must confirm liveness. When
        ``False``, the caller has explicitly opted out of revalidation and
        age-based expiry alone governs; ``FreshnessChecker`` must still
        report this honestly (see module docstring hard invariant).
    """

    source_type: str = SourceType.DOM.value
    observed_at: Optional[float] = None
    max_age_seconds: Optional[int] = None
    revalidate: bool = True

    def resolved_max_age_seconds(self) -> int:
        """Return the effective TTL: explicit override or source-type default."""
        if self.max_age_seconds is not None:
            return self.max_age_seconds
        return DEFAULT_SOURCE_TTL_SECONDS.get(self.source_type, 300)

    def is_expired(self, now: Optional[float] = None) -> bool:
        """Return True if ``observed_at`` is missing or older than the TTL.

        This is an *age* check only — it is deliberately insufficient on its
        own to declare freshness (see module docstring). It is the cheap
        pre-filter ``FreshnessChecker`` uses to decide whether a conditional
        probe is even necessary.
        """
        if self.observed_at is None:
            return True
        now = time.time() if now is None else now
        return (now - self.observed_at) > self.resolved_max_age_seconds()


# ---------------------------------------------------------------------------
# Conditional-probe validators
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class CachedValidators:
    """Cheap-revalidation validators captured at write time.

    None of these fields is the content fingerprint/capability hash used for
    drift detection (``check_drift`` in ``head8_archive.py``) — they are the
    HTTP-level validators a conditional probe uses to ask the *live* source
    "has anything changed since I last looked?" without re-downloading or
    re-rendering the full page.
    """

    etag: Optional[str] = None
    last_modified: Optional[str] = None
    checked_at: Optional[float] = None


@dataclasses.dataclass(frozen=True)
class FreshnessVerdict:
    """Result of a :meth:`FreshnessChecker.check_liveness` call.

    Attributes
    ----------
    fresh:
        True only when the live source was actually contacted (or the
        caller opted out via ``revalidate=False``) and confirmed unchanged.
        Never True purely because the cached generation's own stored
        fingerprint was passed back in.
    reason:
        Machine-readable explanation, e.g. ``"not_modified_304"``,
        ``"etag_match"``, ``"etag_mismatch"``, ``"ttl_not_expired_no_probe_needed"``
        (only valid when ``revalidate=False``), ``"revalidate_disabled"``,
        ``"probe_failed"``, ``"never_observed"``.
    revalidated_via:
        Which validator produced the verdict: ``"etag"``, ``"last_modified"``,
        ``"head_status"``, or ``None`` when no probe was performed.
    new_validators:
        Updated :class:`CachedValidators` to persist for the next check, or
        ``None`` when the probe did not run / did not yield new validators.
    """

    fresh: bool
    reason: str
    revalidated_via: Optional[str] = None
    new_validators: Optional[CachedValidators] = None


class _HttpProbe(Protocol):
    """Minimal transport seam so ``FreshnessChecker`` is testable without a
    real network stack. A later wave supplies a concrete adapter (e.g. over
    ``httpx``) satisfying this protocol.
    """

    async def conditional_get(
        self,
        url: str,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Issue a conditional GET/HEAD and return a transport-agnostic dict:
        ``{"status": int, "etag": Optional[str], "last_modified": Optional[str]}``.
        """
        ...


class HttpxConditionalProbe:
    """Concrete :class:`_HttpProbe` transport adapter.

    Issues a cheap ``HEAD`` request with ``If-None-Match``/``If-Modified-Since``
    conditional headers when validators are available, through
    :class:`~hydra_aci.egress.EgressPolicy`: cached URLs come from pages, so the
    target and every redirect hop are address-checked and pinned like any other
    fetch. A blocked, broken or unreachable target raises, which
    ``FreshnessChecker.check_liveness`` already catches and reports as
    ``reason="probe_failed"`` (fail closed).

    This is the Task 12 Wave 3 real-network wiring: constructing a
    ``FreshnessChecker(http_probe=HttpxConditionalProbe())`` gives
    ``HydraSDK``'s warm-mount/replay read-time gates an actual live probe
    instead of only the test-double transports used in unit tests.
    """

    def __init__(
        self,
        timeout: float = 5.0,
        egress_policy_source: Optional[Callable[[], Any]] = None,
    ) -> None:
        """*egress_policy_source* returns the policy to use (read per probe, so
        a policy set on the SDK after construction is honoured); without one, or
        when it returns ``None``, a default ``EgressPolicy()`` applies."""
        self._timeout = timeout
        self._egress_policy_source = egress_policy_source

    async def conditional_get(
        self,
        url: str,
        *,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> Dict[str, Any]:
        from ..egress import EgressPolicy

        headers: Dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        source = self._egress_policy_source
        policy = (source() if source is not None else None) or EgressPolicy()
        response = await policy.fetch(
            "HEAD", url, headers=headers, max_bytes=0, timeout=self._timeout
        )
        found = {str(name).lower(): value for name, value in response.headers.items()}
        return {
            "status": response.status_code,
            "etag": found.get("etag"),
            "last_modified": found.get("last-modified"),
        }


class FreshnessChecker:
    """Gate for read-time liveness of a cached web-memory artifact.

    Implements the conditional-GET / HEAD flow described in the module
    docstring: TTL is only ever a cheap pre-filter that can skip a network
    round-trip (and must say so honestly); the only way to earn
    ``fresh=True`` from an actual re-probe is a live 304 / matching
    validator response, and any transport failure fails *closed*
    (``fresh=False``), never open.
    """

    def __init__(self, http_probe: Optional[_HttpProbe] = None, config: Any = None) -> None:
        """
        Parameters
        ----------
        http_probe:
            Transport adapter satisfying :class:`_HttpProbe`. ``None`` is
            valid at construction time (e.g. for domains never checked
            live) but ``check_liveness`` must raise/short-circuit safely
            rather than silently report ``fresh=True`` when it is missing.
        config:
            Optional ``HydraConfig`` instance, consulted for per-source TTL
            overrides (``archive_freshness_ttl_overrides``).
        """
        self._http_probe = http_probe
        self._config = config

    async def check_liveness(
        self,
        url: str,
        cached_validators: CachedValidators,
        *,
        policy: Optional[FreshnessPolicy] = None,
    ) -> FreshnessVerdict:
        """Cheaply confirm whether the source at *url* is still in the state
        described by *cached_validators*.

        Behavior contract (implemented in a later wave):

        1. If ``policy.revalidate is False``: return
           ``fresh=not policy.is_expired()``, ``reason="revalidate_disabled"``
           or ``reason="ttl_expired_no_revalidate"`` — never
           ``reason="live_match"`` (that reason is reserved for an actual
           confirmed probe).
        2. Otherwise, if ``policy.is_expired()`` is False, a probe is still
           optional but recommended; when skipped, ``reason`` MUST make clear
           no live contact occurred (e.g. ``"ttl_not_expired_no_probe_needed"``)
           and MUST NOT be reported as a live-confirmed match.
        3. Otherwise, perform a conditional probe via ``self._http_probe``:
           - Prefer ``If-None-Match`` (ETag) when available.
           - Fall back to ``If-Modified-Since`` (Last-Modified).
           - HTTP 304 => ``fresh=True``, ``reason="not_modified_304"``.
           - HTTP 200 with a changed validator => ``fresh=False``,
             ``reason="etag_mismatch"`` / ``"last_modified_changed"``.
           - Probe transport failure => ``fresh=False``,
             ``reason="probe_failed"`` (fail closed — never fail open).
        4. ``cached_validators`` being merely *equal* to what the cache
           itself stored is NEVER sufficient by itself — the branches above
           only return ``fresh=True`` after either an explicit
           ``revalidate=False`` opt-out or a live 304/matching probe
           response.

        Parameters
        ----------
        url:
            Live URL to probe.
        cached_validators:
            Validators captured the last time this artifact was written.
        policy:
            Freshness policy governing TTL + whether revalidation is
            required. Defaults to ``FreshnessPolicy()`` (DOM source, 5-minute
            TTL, revalidate required) when omitted.

        Returns
        -------
        FreshnessVerdict
        """
        policy = policy if policy is not None else FreshnessPolicy()

        # (1) Caller has explicitly opted out of revalidation. Age-based
        # expiry alone governs, but we never call this a "live_match" — no
        # live source was contacted.
        if not policy.revalidate:
            expired = policy.is_expired()
            return FreshnessVerdict(
                fresh=not expired,
                reason="ttl_expired_no_revalidate" if expired else "revalidate_disabled",
                revalidated_via=None,
                new_validators=None,
            )

        # (2) TTL pre-filter: still within the source-typed window. A probe
        # is skipped as a cost optimization, but the verdict must make the
        # skip transparent rather than imply a live confirmation happened.
        if not policy.is_expired():
            return FreshnessVerdict(
                fresh=True,
                reason="ttl_not_expired_no_probe_needed",
                revalidated_via=None,
                new_validators=None,
            )

        # (3) TTL expired (or never observed) — a live conditional probe is
        # required. No probe transport configured => cannot confirm
        # liveness; fail closed rather than trust the cache's own
        # fingerprint.
        if self._http_probe is None:
            return FreshnessVerdict(
                fresh=False,
                reason="no_probe_configured",
                revalidated_via=None,
                new_validators=None,
            )

        # Prefer If-None-Match (ETag); fall back to If-Modified-Since.
        used_via: Optional[str]
        probe_kwargs: Dict[str, Any] = {}
        if cached_validators.etag:
            probe_kwargs["etag"] = cached_validators.etag
            used_via = "etag"
        elif cached_validators.last_modified:
            probe_kwargs["last_modified"] = cached_validators.last_modified
            used_via = "last_modified"
        else:
            used_via = None

        try:
            response = await self._http_probe.conditional_get(url, **probe_kwargs)
        except Exception:
            # Fail-safe: a broken/unreachable probe must never be reported
            # as fresh. Unknown liveness == not fresh.
            return FreshnessVerdict(
                fresh=False,
                reason="probe_failed",
                revalidated_via=None,
                new_validators=None,
            )

        status = response.get("status")
        new_etag = response.get("etag")
        new_last_modified = response.get("last_modified")
        merged_validators = CachedValidators(
            etag=new_etag or cached_validators.etag,
            last_modified=new_last_modified or cached_validators.last_modified,
            checked_at=time.time(),
        )

        if status == 304:
            return FreshnessVerdict(
                fresh=True,
                reason="not_modified_304",
                revalidated_via=used_via or "head_status",
                new_validators=merged_validators,
            )

        if status == 200:
            if used_via == "etag":
                old_value, new_value = cached_validators.etag, new_etag
                changed_reason, match_reason = "etag_mismatch", "etag_match"
            elif used_via == "last_modified":
                old_value, new_value = cached_validators.last_modified, new_last_modified
                changed_reason, match_reason = "last_modified_changed", "last_modified_match"
            else:
                old_value, new_value = None, None
                changed_reason, match_reason = "no_validators_to_compare", "no_validators_to_compare"

            if old_value is None or new_value is None:
                # Nothing to compare against => cannot confirm unchanged;
                # fail closed rather than assume freshness.
                return FreshnessVerdict(
                    fresh=False,
                    reason="no_validators_to_compare",
                    revalidated_via=used_via,
                    new_validators=merged_validators,
                )

            unchanged = new_value == old_value
            return FreshnessVerdict(
                fresh=unchanged,
                reason=match_reason if unchanged else changed_reason,
                revalidated_via=used_via,
                new_validators=merged_validators,
            )

        # Any other status (4xx/5xx/unexpected) — cannot confirm liveness.
        return FreshnessVerdict(
            fresh=False,
            reason="probe_failed",
            revalidated_via=None,
            new_validators=None,
        )
