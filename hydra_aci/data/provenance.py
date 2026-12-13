"""
hydra_aci.data.provenance — provenance tagging for data-plane fetch results.

Every result the structured-first fetch ladder (``fetch_ladder.py``)
produces carries a ``Provenance`` record so callers (and Track C's
independent verifiers) can tell — without guessing from side effects —
which rung of the ladder actually served the content:

    cache   — served from a Head 8 knowledge-archive content snapshot.
    replay  — served via ``HydraSDK._try_replay_fast_path`` (a verified,
              fresh, previously-recorded execution trace).
    api     — served from a discovered structured API endpoint (Head 1
              scout / capability registry), no browser or LLM involved.
    static  — served from a plain HTTP GET (httpx), parsed without a
              browser.
    browser — served by driving a real Playwright page (the last, most
              expensive rung).

Provenance is intentionally a thin, frozen, serializable record: it is
attached to result dicts under the ``"provenance"`` key so existing
call-sites that don't care about it (e.g. legacy dict-shape assertions)
are unaffected — it is a pure addition to the returned dict.
"""

from __future__ import annotations

import time as _time
from dataclasses import dataclass, asdict
from enum import IntEnum
from typing import Any, Callable, Dict, Literal, Optional

#: The four (plus cache) fetch methods a result may have been served by.
# "reader_proxy" is emitted by FetchLadder's rendering-proxy rung
# (data/fetch_ladder.py builds Provenance(method="reader_proxy")). It was absent
# here, so the ladder tagged a method its own contract forbade and any exhaustive
# handling of ProvenanceMethod could not see that rung.
ProvenanceMethod = Literal[
    "cache", "replay", "api", "static", "browser", "reader_proxy"
]


class Tier(IntEnum):
    """Monotonic §2A.1a acquisition-ladder rank (P3.9). Lower = cheaper/more
    trusted and always preferred; escalation only ever moves FORWARD. Makes the
    A1-F ladder -- previously implicit across modules, connected only by prose
    comments -- an explicit, testable artifact mapped from each rung's existing
    provenance ``method`` string."""
    CACHE = 0       # warm H8 snapshot / verified replay
    STRUCTURED = 1  # A1/A2/A3 machine endpoint (method "api")
    STATIC = 2      # tier-D server-rendered HTML -> markdown (method "static")
    PROXY = 3       # reader_proxy render bypass (r.jina.ai)
    BROWSER = 4     # tiers E/F: a real Playwright page (last resort)


_METHOD_TIER = {
    "cache": Tier.CACHE,
    "replay": Tier.CACHE,
    "api": Tier.STRUCTURED,
    "static": Tier.STATIC,
    "reader_proxy": Tier.PROXY,
    "browser": Tier.BROWSER,
}


def tier_for_method(method: str) -> Tier:
    """Map a provenance ``method`` string to its monotonic ladder :class:`Tier`.
    An unknown method conservatively ranks as the most-expensive BROWSER tier so
    it can never be mistaken for a cheaper/more-trusted rung."""
    return _METHOD_TIER.get(str(method or ""), Tier.BROWSER)


@dataclass(frozen=True)
class Provenance:
    """Immutable record of how a data-plane result was obtained.

    Parameters
    ----------
    method:
        One of ``"cache"``, ``"replay"``, ``"api"``, ``"static"``,
        ``"browser"`` — see the module docstring for the meaning of each.
    source_url:
        The fully-qualified URL the content was actually fetched from
        (post-redirect, when known).
    fetched_at:
        A timestamp (as produced by the caller — e.g. ``time.time()``)
        marking when the fetch completed. This module never reads the
        wall clock itself; callers pass it through so behavior stays
        deterministic and testable.
    status:
        The HTTP status code of the fetch, when applicable (``None`` for
        cache/replay rungs that have no live HTTP round-trip).
    engine:
        A short label for the mechanism used within the method, e.g.
        ``"httpx"`` for static, ``"chromium"``/``"cdp"`` for browser,
        ``"h8-archive"`` for cache. Optional / ``None`` when not
        meaningful.
    """

    method: ProvenanceMethod
    source_url: str
    fetched_at: float
    status: Optional[int] = None
    engine: Optional[str] = None
    #: Task 3A: which DependencyMode ("builtin"/"augmented") served this
    #: fetch, so every run/benchmark artifact can be stamped with it.
    #: Optional and appended LAST so existing positional-arg call sites are
    #: unaffected. ``None`` when the caller did not resolve/pass a mode.
    dependency_mode: Optional[str] = None
    #: TRUST-32: True when the bytes this record describes were obtained by
    #: claiming to be a browser Hydra is not, because the host refused the
    #: honest identity (see ``EgressResponse.ua_escalated``). Appended LAST so
    #: existing positional call sites are unaffected. An identity swap has to
    #: reach the run artifact, not die inside the function that performed it.
    ua_escalated: bool = False

    def as_dict(self) -> Dict[str, Any]:
        """Return this record as a plain JSON-serializable dict."""
        return asdict(self)


def attach_provenance(result: Dict[str, Any], provenance: Provenance) -> Dict[str, Any]:
    """Attach *provenance* to *result* under the ``"provenance"`` key.

    Mutates and returns *result* for convenient chaining:

        >>> attach_provenance(result, prov)["provenance"]["method"]
        'static'

    This never overwrites any other key in *result* — it is purely
    additive, so existing dict-shape assertions on scrape/extract/crawl
    results remain valid.
    """
    result["provenance"] = provenance.as_dict()
    return result


def make_provenance(
    method: ProvenanceMethod,
    source_url: str,
    *,
    status: Optional[int] = None,
    engine: Optional[str] = None,
    now: Optional[Callable[[], float]] = None,
    dependency_mode: Optional[str] = None,
) -> Provenance:
    """Factory for :class:`Provenance` with an injected clock.

    *now* is a zero-argument callable returning a timestamp (defaults to
    ``time.time``). Fetch-ladder rungs use this instead of calling
    ``time.time()`` directly so tests can pass a fixed/fake clock and get
    deterministic ``fetched_at`` values.
    """
    clock = now if now is not None else _time.time
    return Provenance(
        method=method,
        source_url=source_url,
        fetched_at=clock(),
        status=status,
        engine=engine,
        dependency_mode=dependency_mode,
    )


def status_is_servable(provenance: Any) -> bool:
    """May a fetched body be served as content, given its HTTP status?

    ONE owner for a rule two paths need. tier A3 accepts a body only on a 2xx
    ("GET it; 2xx + structured content-type -> parse"), so a rate-limit or block
    body -- a GitHub `403 {"message": "API rate limit exceeded"}`, a WMF 403
    block page, a `403` "please verify you are human" interstitial -- never
    masquerades as a goal-sufficient result.

    A MISSING status is servable: the H8 cache rung carries none (it is a
    re-probe-verified snapshot, not a live response) and the reader proxy stamps
    its own 200.

    Measured why the read path needs this too: g2.com answers 403 with 1,704
    bytes and 43 visible chars, which is enough that the SPA check says "real
    page", so the static rung serves it and `read_web_page` used to return the
    interstitial as success.
    """
    status = getattr(provenance, "status", None)
    if status is None:
        return True
    try:
        return 200 <= int(status) < 300
    except (TypeError, ValueError):
        return False
