"""Single lifecycle owner for Hydra's public runtime surfaces."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import inspect
import json
import logging
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
import urllib.parse
import uuid

from ..action_executor import BrowserNavigationError
from ..egress import EgressDenied, egress_denial_hint
from ..execution_context import HydraExecutionContext
from ..side_effects import SideEffect, argument_fingerprint, normalize_side_effect_label
from ..structured_logging import redact_secrets
from ..text_scoring import (
    GROUNDING_STOPWORDS as _GROUNDING_STOPWORDS,
    PROMPT_RENDER_WINDOW,
    goal_seeks_a_value,
    rank_lines,
    retain_value_lines,
    split_lines,
    tokenize_goal,
)
from .bindings import binding_execution_metadata
from .planner import filter_tools_by_relevance, plan_execution
from .registry import CapabilityRegistry, tool_dict_for_entry
from .fsm import LifecycleEvent, LifecycleState
from .route import ExecutionPlan, FallbackReason, PlanBudget, RouteRef
from .run_contract import (
    RunRequest,
    merge_legacy_run_result,
    restamp_run_status,
)

if TYPE_CHECKING:
    from ..sdk import HydraSDK
    from .target_resolver import DestinationCandidate


logger = logging.getLogger("hydra_aci.runtime.orchestrator")


_STRUCTURED_ACTIONS = {
    "api_call",
    "graphql_call",
    "mcp_call",
    "mcp_app_call",
    "static_data_query",
    "verified_workflow",
}

# Browser actions that likely change the current page, so the agent loop must
# recompile the live AXTree afterward to see the new page's tools.
#
# ``evaluate_js`` is included because it runs UNRESTRICTED JavaScript whose
# page-changing effect is unknowable statically -- an expression such as
# ``document.querySelector('a').click()`` follows a link and navigates. Worse,
# ``page.evaluate`` resolves BEFORE that navigation commits, so a synchronous
# post-action URL check cannot detect it; recompiling unconditionally lets the
# recompile's ``settle=True`` wait absorb the pending navigation so the NEXT
# step reasons over the new page's catalog. Without this a long-horizon run
# that clicks through pages via JS keeps choosing from a stale catalog and
# flails (the C19 books.toscrape regression: a JS ``.click()`` into a book
# detail page left the loop re-issuing list-page ``.product_pod`` queries
# against a detail page until it exhausted its step budget). ``scroll`` is
# deliberately NOT here: the loop handles it separately as a bounded discovery
# signal for action goals, rather than recompiling after every feed scroll.
#: Session key holding the agent loop's progress-so-far.
#:
#: `_agent_loop` keeps `history` in a LOCAL, so an outer `asyncio.wait_for` cancellation
#: discarded every completed step -- the run then reported `steps=0, trace=[]`,
#: indistinguishable from "never started". Live: C17d ran ELEVEN steps in one run and
#: recorded 0 in another that was hard-killed at 390s. The graceful wall clamp cannot
#: cover it either, because that check runs BETWEEN turns and a step wedged inside mount
#: or browser teardown blows past it ("Hydra's own wall budget did not stop it").
#:
#: Published into the session, which the caller still holds after a cancellation, so
#: partial progress is recoverable. One assignment per turn; no copying of step payloads.
LOOP_PROGRESS_KEY = "_loop_progress"

_AGENT_LOOP_NAV_ACTIONS = {
    "navigate",
    "click",
    "id_click",
    "submit_form",
    "set_input_files",
    "evaluate_js",
}

# Side effects that must never be blind-retried by the LLM policy loop: a
# non-idempotent write/destroy/money-movement call that already ran once must
# not be re-issued automatically just because the policy proposes the exact
# same tool+arguments again on a later turn. READ_ONLY and IDEMPOTENT_WRITE
# are deliberately excluded -- they are safe (or explicitly contracted-safe)
# to repeat and are governed by the transport-level retry gate instead
# (action_executor.py's mutation_policy.retry_decision/idempotency_contracts).
_MUTATION_REPLAY_GUARD_EFFECTS = {
    SideEffect.MUTATING.value,
    SideEffect.DESTRUCTIVE.value,
    SideEffect.FINANCIAL.value,
}

# The repeated-read guard (in _agent_loop) refuses the 3rd identical READ of an
# unchanged resource, which cannot return anything new. Unlike the mutation-
# replay guard it MUST be scoped by action, not applied to every tool: an
# action-class tool (a click/type, or a heavy-SPA settle-poll that legitimately
# re-runs to wait for late-hydrated content) may correctly be re-issued, and an
# unclassified tool (e.g. a test double with no declared action) must never be
# intercepted. Only declared read/query actions -- whose identical call is
# provably no-progress -- enter the guard. Mirrors the side-effect gate the
# mutation-replay guard already uses (_MUTATION_REPLAY_GUARD_EFFECTS).
_REPEATED_READ_GUARD_ACTIONS = frozenset({
    "static_data_query",   # direct_fetch_data / tier-D page grep (fixed payload)
    "api_call",            # a GET re-issued with identical params returns the same body
    "web_read",            # read_web_page: same URL -> same content
    "extract_content",     # same page -> same extraction
    "semantic_extract",
    "recompile_page",      # same unchanged DOM -> same rebuilt tool list (WS4a)
    # A pure-READ JS inspection of an unchanged page is provably no-progress the
    # same way a re-read is. Only read-only expressions are collapsed (see
    # _js_expression_is_read_only) -- MUTATING JS is a real action and is never
    # intercepted, so this entry cannot block a JS click-through.
    "evaluate_js",
})


# Tokens that make an evaluate_js expression a page-CHANGING action rather than
# an inspection. Compared against the expression with all whitespace removed, so
# both `.value = x` and `.value=x` match. Anything without one of these is
# treated as a read: it only observes the DOM, so re-running it on an unchanged
# page returns the same thing and makes no progress.
#: Challenge families H7 fingerprints. Used only to recognise a WALLED terminal
#: for escalation -- never to change a score.
_CHALLENGE_FAMILY_HINTS = (
    "datadome", "arkose", "geetest", "aws_waf", "cloudflare_managed",
    "turnstile", "hcaptcha", "recaptcha", "captcha",
)


_JS_MUTATION_TOKENS = (
    ".click(", ".submit(", ".focus(", ".blur(", ".dispatchevent(", ".remove(",
    ".value=", ".checked=", ".selectedindex=", ".innerhtml=", ".innertext=",
    ".textcontent=", ".setattribute(", ".removeattribute(", ".classlist.add(",
    ".classlist.remove(", ".classlist.toggle(", ".scrollintoview(",
    # Navigation must match an ASSIGNMENT or a call -- NOT a read. `location.href`
    # bare would classify `location.href + " @@ " + document.title` (a pure probe)
    # as mutating, which let a redundant JS probe dodge the inspection guard on a
    # live C19 run. Require the `=` / `(`.
    "window.location=", "location.href=", "location.assign(", "location.replace(",
    ".requestsubmit(", ".settimeout(", ".setinterval(",
)


def _has_direct_fetch_of(tools: Any, target: Any) -> bool:
    """True when *tools* already carries a full-page direct fetch of *target*.

    The producer (``_a3_direct_fetch_tools``) stamps ``app_data_type="direct_fetch"``
    and ``app_data_url``, which is the only thing distinguishing its full-page
    markdown tool from genuinely-thin embedded app data (JSON-LD / inline state):
    both use action ``static_data_query``. Compared exactly -- a differing url is a
    different page and says nothing about whether *target* was fetched.
    """
    target_url = str(target or "")
    if not target_url or not isinstance(tools, list):
        return False
    return any(
        isinstance(tool, dict)
        and str((tool.get("meta") or {}).get("app_data_type") or "") == "direct_fetch"
        and str((tool.get("meta") or {}).get("app_data_url") or "") == target_url
        for tool in tools
    )


def _permit_resolved_destinations(session: dict, alternate_urls: Any) -> None:
    """Let a session navigate to the OTHER destinations the resolver picked.

    kernel.create_session scopes a session to a single origin
    (``allowed_origins or (_origin_for_target(target),)``), so on a
    compare-across-platforms goal every alternate platform is cross-origin and
    refused. Live: the flight goal finally mounted a browser and then failed four
    navigations in a row (ixigo, cleartrip, yatra, easemytrip) and ended
    pending_human -- Hydra had resolved those exact destinations for this goal and
    then forbade visiting them.

    Deliberately narrow: ONLY the origins of destinations the resolver selected for
    THIS goal are added, and a session that never restricted origins is not given a
    restriction it did not have.
    """
    if not alternate_urls:
        return
    current = session.get("allowed_origins")
    if not current:
        return
    origins = list(current)
    for url in alternate_urls:
        if not isinstance(url, str) or "://" not in url:
            continue
        try:
            parsed = urllib.parse.urlparse(url)
        except ValueError:
            continue
        if not parsed.scheme or not parsed.netloc:
            continue
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in origins:
            origins.append(origin)
    session["allowed_origins"] = tuple(origins)


def _drop_warm_direct_fetch(tools: Any) -> list:
    """Drop warm-cached direct-fetch tools: they are SNAPSHOTS, not capabilities.

    A direct-fetch tool embeds one page's entire text in ``meta.app_data`` (see
    ``_drop_foreign_direct_fetch``). Replaying it from the warm profile serves
    whatever that page looked like when cached, and bypasses every freshness and
    quality check the ladder applies to a live fetch.

    Live: kayak.co.in cached the un-rendered React shell. After the SPA-shell fix
    made ``_looks_like_spa`` reject that shell, mounts STILL returned 1 tool and no
    browser -- the cached snapshot satisfied the structured rung before the SPA
    check was consulted, and because ``mounted`` was then non-None, even
    ``browser_fallback()`` never ran. A fresh archive gave 71 tools and a browser.

    Only ``app_data_type == "direct_fetch"`` entries are dropped; domain-level API
    tools and embedded-app-state tools are legitimately cacheable and are kept. The
    target's own direct fetch is re-acquired live downstream, which the drop site's
    existing comment already depends on.
    """
    kept: list = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        meta = tool.get("meta") or {}
        if str(meta.get("app_data_type") or "") == "direct_fetch":
            continue
        kept.append(tool)
    return kept


def _drop_foreign_direct_fetch(tools: list, target: Any) -> list:
    """Drop direct-fetch tools that carry a DIFFERENT page than *target*.

    The structured profile is keyed by netloc, but a direct-fetch tool is
    url-specific: it embeds one page's entire text in ``meta.app_data``. So a warm
    mount of ``/b`` inherits ``/a``'s cached full-page tool -- under the same
    ``direct_fetch_data`` name. Live: a cold mount of rfc9112.html came back with
    rfc9110.html's 808,003-char payload alongside its own, so the WRONG document
    was offered as this page's content.

    What makes a tool url-specific is that it CARRIES a payload captured from a
    particular page (``meta.app_data`` alongside ``meta.app_data_url``), not the
    label that capture was filed under. The check used to require
    ``app_data_type == "direct_fetch"`` and exempted everything else as
    "legitimately domain-level" -- but Head 1 mints ``app_data_url`` for every
    embedded-app-data tool too, and a page's ``__NEXT_DATA__`` is the most
    page-specific payload there is: /product/123's embedded state describes
    product 123, and a warm mount of /product/456 inherited it under the same
    tool name.

    A tool with no captured payload is never dropped -- an API tool naming an
    ENDPOINT in ``app_data_url`` holds nothing that could belong to the wrong
    page. An empty *target* drops nothing (nothing to compare against).
    """
    target_url = str(target or "")
    if not target_url or not isinstance(tools, list):
        return tools

    def _carries_another_pages_capture(tool: Any) -> bool:
        if not isinstance(tool, dict):
            return False
        meta = tool.get("meta") or {}
        if meta.get("app_data") is None:
            return False
        captured_from = str(meta.get("app_data_url") or "")
        return bool(captured_from) and captured_from != target_url

    return [tool for tool in tools if not _carries_another_pages_capture(tool)]


_ACTUATOR_ACTIONS = frozenset(
    {"click", "type", "submit_form", "select_option", "set_input_files", "press_key"}
)


def _actuator_tool_available(mounted: Any) -> bool:
    """True when the current menu carries a real input actuator (click/type/submit).

    Used to decide whether a MUTATING js expression has a better alternative. If the
    page compiled no actuator at all, JS is the only way through and must not be
    refused.
    """
    tools = (mounted or {}).get("tools") if isinstance(mounted, dict) else None
    if not isinstance(tools, list):
        return False
    return any(
        isinstance(t, dict)
        and str((t.get("meta") or {}).get("action") or "") in _ACTUATOR_ACTIONS
        for t in tools
    )


def _entry_evidence_payload(entry: dict) -> Any:
    """The part of a history entry that carries its retrieved evidence.

    output -> result -> THE ENTRY ITSELF. The last step matters: the
    read_web_page dispatch returns {content, url, ...} directly rather than
    wrapped under "result", so a walker that stops at output/result sees an
    EMPTY payload for every external page a run reads. Live, that made value
    goals answer with the whole page instead of the value in it.
    """
    payload = entry.get("output")
    if payload is None:
        payload = entry.get("result")
    if payload is None:
        payload = entry
    return payload


def _entry_host(entry: dict[str, Any]) -> str | None:
    """The host this history entry names, if it names one."""
    args = entry.get("args") or entry.get("arguments") or {}
    url = args.get("url") if isinstance(args, dict) else None
    if isinstance(url, str) and url.strip():
        return urllib.parse.urlparse(url.strip()).hostname or None
    return None


#: Body text that means "a wall answered, not the site". The reader proxy stamps
#: its OWN 200 on these, so status alone cannot see them: measured, the walled
#: Stack Overflow page came back 200 with 158 bytes reading "Just a moment...".
#: Run statuses that ARE the wall, as against a plain failure. Module-level so
#: `_looks_walled` can share it with the class that used to own it.
_WALLED_STATUSES = frozenset({"pending_human", "blocked"})

#: Terminals that say a run finished having produced NO ANSWER AT ALL.
#:
#: The progress guard in `_looks_walled` used to measure "did real work" by step
#: COUNT, and OB01's single step IS its wall: `read_web_page https://sec.gov` ->
#: "returned HTTP 403", reported `status=completed stop_reason=no_answer_found
#: steps=1`. Counting that as work made the door-block check below unreachable
#: for the very shape it was written for.
#:
#: Step SUCCESS cannot stand in either -- measured, that blocked read is recorded
#: `success=True status='success'`, because the tool worked and the page was a
#: wall. Whether an answer came out is the honest question, and `stop_reason`
#: answers it outright.
_NO_ANSWER_TERMINALS = frozenset({"no_answer_found"})


def _produced_no_answer(result: dict[str, Any]) -> bool:
    """True when *result*'s own terminal says it finished empty-handed."""
    return str(result.get("stop_reason") or "").lower() in _NO_ANSWER_TERMINALS


def _egress_denied_failure(exc: EgressDenied) -> dict[str, Any]:
    """The failure shape for an egress/SSRF denial that reached a public seam.

    NOT a new taxonomy: this is byte-for-byte the shape ``ActionExecutor``
    already returns for the same exception (action_executor.py:2569), plus the
    ``fallback_reason`` the run contract classifies on. ``policy_denied`` is an
    EXISTING member of both ``FallbackReason`` and ``StopCondition`` -- adding an
    enum member here would have to be threaded through every total mapping keyed
    on them, and a previous design died to exactly that.

    ``status="blocked"`` on purpose. It is what ``_browser_nav_error_status_reason``
    reads to classify, and in ``run_contract._map_legacy_status`` an unrecognised
    status already falls closed to ``RunStatus.BLOCKED`` with ``recoverable=False``
    -- which is the honest answer for a refusal Hydra itself issued. Retrying is
    not a way around our own SSRF guard, so the caller must not be told it is.
    """
    decision = exc.decision
    return {
        "status": "blocked",
        "success": False,
        "error": "Egress policy denied the request",
        "policy": {"type": "egress", **decision.to_dict()},
        "hint": egress_denial_hint(decision),
        "fallback_reason": FallbackReason.POLICY_DENIED.value,
    }

_CHALLENGE_MARKERS = (
    "just a moment",
    "verifying you are human",
    "attention required",
    "checking your browser",
    "enable javascript and cookies to continue",
)


def _is_challenge_block(result: Any) -> bool:
    """Is this STEP result the executor's unsolved-challenge refusal?

    `_challenge_block_result` (action_executor) is the one shape a browser step
    returns when H7 found a challenge no unattended run can solve: a FAILED
    action with `error.code == "challenge_unsolved"`. It is the in-loop
    counterpart of `_looks_walled`, which classifies whole run/fetch results;
    a plain failed navigate (404, timeout, bad selector) is not a wall.
    """
    if not isinstance(result, dict) or result.get("success") is not False:
        return False
    error = result.get("error")
    return isinstance(error, dict) and error.get("code") == "challenge_unsolved"


def _is_walled_step(result: Any) -> bool:
    """Was this FAILED STEP stopped by a wall -- a challenge, or a door-level refusal?

    Two shapes, because the edge speaks in two voices. H7 names a challenge it
    could not solve (`_is_challenge_block`). But MEASURED on C18 and on the
    Stack Overflow axis, a door-level block often names no challenge at all and
    arrives as a plain failed navigate whose text reads "Navigation to ...
    returned HTTP 403"; the reader proxy stamps its own 200 on "Just a moment".
    `_looks_walled` already reads whole results that way; this is the same
    reading applied to one step. 403/429 only -- a 404 is missing, not blocked.
    """
    if _is_challenge_block(result):
        return True
    if not isinstance(result, dict) or result.get("success") is not False:
        return False
    try:
        blob = json.dumps(result.get("error"), default=str).lower()
    except Exception:  # noqa: BLE001 - an unserialisable error is not a wall
        return False
    if any(marker in blob for marker in _CHALLENGE_MARKERS):
        return True
    return any(code in blob for code in ("http 403", "http 429", "status 403", "status 429"))


def _is_failure_narrative(text: str, result: Any = None) -> bool:
    """Is this "answer" really the run's own failure, restated?

    A walled result's `answer` is often the navigation error verbatim
    ("Navigation to <url> returned HTTP 403 -- this is an error page ..."), or
    the exact `error.message` the run recorded. A recovery that prefers the run's
    prior answer over raw served content -- correct for a REAL prior answer --
    must not prefer that. Three tells, any one suffices: it equals the recorded
    error message; it carries the door-level or challenge evidence
    `_is_walled_step` reads; or it names itself an error page.
    """
    body = str(text or "").strip()
    if not body:
        return False
    if isinstance(result, dict):
        err = result.get("error")
        message = err.get("message") if isinstance(err, dict) else err
        if isinstance(message, str) and message.strip() and message.strip() == body:
            return True
    if _is_walled_step({"success": False, "error": body}):
        return True
    return "this is an error page" in body.lower()


#: The kinds of wall the edge speaks in, from the specific to the generic. The
#: recovery chain treats them alike today; `wall_kind` exists so that it need
#: not. A RATE LIMIT is the first kind with its own strategy: it is "come back
#: later", not "not you", and every rung that re-asks the same host pays the
#: limiter's wait again for nothing (MEASURED wayfair, 2026-09-02: 68-155 s and
#: no answer across browserless rescue, API guess and archive).
WALL_RATE_LIMIT = "rate_limit"
WALL_CHALLENGE = "challenge"
WALL_FORBIDDEN = "forbidden"
WALL_GENERIC = "wall"
# Not a kind yet: a 401 is not a wall to `_looks_walled` (403/429 only), so no
# recovery rung runs for it -- reuters answers a public page with 401 (measured
# 2026-09-02) and the run ends at 0 steps. Widening that is its own measured
# change, not a side effect of naming the kinds.


def wall_kind(result: Any) -> str | None:
    """Which KIND of wall stopped this run/fetch -- None when it was not a wall.

    Reads the same evidence `_looks_walled` reads and keeps its verdict: this
    returns None exactly when `_looks_walled` is False. The kind comes from the
    HTTP status when the result carries one (`status_code`, `http_status`, or a
    numeric `status`), else from the text, in this order: 429 / "too many
    requests" -> rate_limit; a challenge marker -> challenge; 403 -> forbidden;
    anything else that walled -> wall.
    """
    if not _looks_walled(result):
        return None
    status: Any = None
    if isinstance(result, dict):
        for key in ("status_code", "http_status", "status"):
            value = result.get(key)
            if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
                status = int(value)
                break
    try:
        blob = json.dumps(result, default=str).lower()
    except Exception:  # noqa: BLE001
        blob = str(result).lower()
    if status == 429 or "http 429" in blob or "status 429" in blob or "too many requests" in blob:
        return WALL_RATE_LIMIT
    if any(marker in blob for marker in _CHALLENGE_MARKERS) or "challenge" in blob:
        return WALL_CHALLENGE
    if status == 403 or "http 403" in blob or "status 403" in blob:
        return WALL_FORBIDDEN
    return WALL_GENERIC


def _looks_walled(result: Any) -> bool:
    """True when a run/fetch was stopped BY A WALL rather than by a wrong url.

    Lifted OUT of `_should_escalate_to_profile` so the profile retry and the API
    fallback ask one question once. They are two answers to the same wall and
    were about to hold two opinions of what a wall is -- the "second mechanism"
    mistake this codebase has paid for repeatedly. The profile check keeps its own
    extra condition (a configured profile to escalate INTO); everything about
    recognising the wall lives here.

    Deliberately NOT status-code-only: a door-level block often names no challenge
    and arrives as a plain `failed` whose text reads "Navigation to ... returned
    HTTP 403" (measured live on C18 and again on the Stack Overflow axis), while
    the reader proxy stamps its own 200 on a body reading "Just a moment...".
    403/429 specifically -- a 404 is missing, not blocked, and neither a browser
    nor an API can conjure it.
    """
    if not isinstance(result, dict):
        return False
    try:
        blob = json.dumps(result, default=str).lower()
    except Exception:  # noqa: BLE001 - an unserialisable result is not a wall
        return False

    # A RAW FETCH result: an HTTP status, or a challenge body the proxy stamped
    # its own 200 on ("Just a moment...", 158 bytes, measured).
    http_status = result.get("status_code")
    if http_status is None:
        http_status = result.get("status")
    try:
        if int(http_status) in (403, 429):  # type: ignore[arg-type]
            return True
    except (TypeError, ValueError):
        pass
    if any(marker in blob for marker in _CHALLENGE_MARKERS):
        return True

    # A RUN result: only a challenge terminal, or a `failed` that made ZERO
    # progress. A run that did real work and then failed is not a wall, and
    # retrying it doubles the wall clock for nothing.
    status = str(result.get("status") or "").lower()
    if status not in _WALLED_STATUSES and not _produced_no_answer(result):
        if status != "failed" or int(result.get("steps") or 0) != 0:
            return False
    if "challenge" in blob or any(f in blob for f in _CHALLENGE_FAMILY_HINTS):
        return True
    # A door-level block often names NO challenge at all. Captured live on C18
    # and again on the Stack Overflow axis: "Navigation to ... returned HTTP 403
    # -- this is an error page", with no captcha or datadome token anywhere, so a
    # keyword-only signal misses the very case this exists for.
    return any(
        code in blob for code in ("http 403", "http 429", "status 403", "status 429")
    )


#: Rendered-file views and how to reach the bytes behind them. Mechanical, not
#: guessed: each forge documents these url shapes and they have been stable for
#: years. MEASURED on R14 -- the better-source fallback named
#: `github.com/pallets/flask/blob/main/CHANGES.rst`, whose page is a JS shell
#: that serves navigation chrome, while the file itself is 73,507 chars at
#: `raw.githubusercontent.com/.../main/CHANGES.rst` and carries the answer.
#: The proposer is ASKED to prefer raw urls and does not reliably comply; asking
#: is not a mechanism, so the rewrite happens here.
_RAW_FILE_REWRITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^https://github\.com/([^/]+)/([^/]+)/blob/(.+)$"),
        r"https://raw.githubusercontent.com/\1/\2/\3",
    ),
    (
        re.compile(r"^https://gitlab\.com/(.+?)/-/blob/(.+)$"),
        r"https://gitlab.com/\1/-/raw/\2",
    ),
    (
        re.compile(r"^https://bitbucket\.org/([^/]+)/([^/]+)/src/(.+)$"),
        r"https://bitbucket.org/\1/\2/raw/\3",
    ),
)


def _raw_file_url(url: str) -> str:
    """The raw-bytes url for a RENDERED file view, or *url* unchanged.

    Only the shapes in `_RAW_FILE_REWRITES` are touched. A listing page, a repo
    root, an already-raw url and an unknown host all pass through: rewriting a
    url that has no raw equivalent would invent a 404, which is worse than the
    rendered page it replaced.
    """
    text = str(url or "").strip()
    for pattern, replacement in _RAW_FILE_REWRITES:
        if pattern.match(text):
            return pattern.sub(replacement, text)
    return text


def _api_payload_answers(payload: Any, goal: str) -> bool:
    """True when *payload* actually carries a value of the kind *goal* seeks.

    A JSON blob is not an answer merely by being JSON. Without this check the
    fallback turns a wall into a CONFIDENT WRONG ANSWER -- strictly worse than
    reporting the wall -- because an API root, an error envelope and a rate-limit
    notice are all valid JSON. Reuses `goal_value_types` / `retain_value_lines`,
    the existing owners of "what kind of value is this goal after", rather than
    inventing a second opinion.
    """
    if not payload:
        return False
    from ..text_scoring import goal_value_types

    kinds = goal_value_types(goal)
    text = json.dumps(payload, default=str) if not isinstance(payload, str) else payload
    # NAVIGATION CHROME is not a payload. Measured on R14: 200KB of github menus
    # contains something version-shaped and something year-shaped, so the
    # kind-presence check below accepted it and the fallback swapped one dump for
    # another. Applied to PROSE only -- a JSON api body is legitimately dense and
    # carries no sentences, which is the wall fallback's whole case.
    if isinstance(payload, str) and len(_MARKDOWN_LINK_RE.findall(text)) >= 3:
        return False
    if not kinds:
        return bool(text.strip())
    return bool(retain_value_lines(text.splitlines() or [text], goal))


#: The door's own verdicts. A recovery that served an answer past the wall must
#: not keep announcing one of these as its terminal (see `_run_result_from_api_fallback`).
_WALL_STOP_REASONS = frozenset({"navigation_failed", "rate_limited", "blocked", "challenge_unsolved"})


def _stamp_rate_limited(result: dict[str, Any]) -> None:
    """Mark a walled result as RATE-LIMITED: a retry-later, never a refusal.

    `stop_reason` names it so a caller (and the run contract) can tell it from a
    navigation failure, and `recoverable` says the obvious -- the host asked us
    to come back, so coming back is the right next move. Nothing else changes:
    the status stays what the failure made it."""
    if not isinstance(result, dict):
        return
    result["stop_reason"] = "rate_limited"
    result["recoverable"] = True
    route_plan = result.get("route_plan")
    if isinstance(route_plan, dict):
        route_plan["rate_limited"] = True
    else:
        result["route_plan"] = {"rate_limited": True}


async def _api_fallback_for_wall(
    sdk: Any,
    goal: str,
    walled_url: str,
    *,
    propose_api_url: Any,
    avoid_host: str | None = None,
) -> dict[str, Any] | None:
    """Serve *goal* from the site's own public API when its human page is walled.

    MEASURED live: `stackoverflow.com/questions/tagged/python` answers a
    challenge interstitial and the run ended `status=failed steps=0`, while
    `api.stackexchange.com/2.3/tags/python/info?site=stackoverflow` returned
    `{"items":[{"count":2219381,...}]}` to the very same fetch ladder. The whole
    gap was routing, not retrieval.

    The url comes from the DRIVER, not from a path-walker. `ProtocolScout.scout()`
    probes ~30 well-known paths at the target's own origin, and this API is on a
    different registrable domain with a path and query no walker constructs --
    measured, every well-known path returns 400 or 403. A model knows public APIs
    the way it knows anything else, so it proposes and the result is CHECKED:
    different location from the wall, real payload, and a value of the kind the
    goal seeks. Any failure returns None and the ordinary walled result stands.
    """
    try:
        proposed = await propose_api_url(goal, walled_url)
    except Exception as exc:  # noqa: BLE001 - a fallback must never raise
        logger.info("api fallback: no proposal (%s)", type(exc).__name__)
        return None
    if not isinstance(proposed, str) or not proposed.strip():
        return None
    proposed = proposed.strip()
    if proposed.rstrip("/") == str(walled_url or "").rstrip("/"):
        logger.info("api fallback: proposal is the walled url itself -- refused")
        return None
    if avoid_host:
        proposed_host = (urllib.parse.urlparse(proposed).hostname or "").lower()
        if proposed_host and proposed_host == str(avoid_host).lower():
            # The host just rate-limited us; asking it again under another path
            # is the same request the limiter already answered.
            logger.info("api fallback: %s is on the rate-limited host -- refused", proposed)
            return None
    try:
        # Through the SAME ladder every other fetch uses -- `fetch_structured` is
        # (cache, api), so a proposal that is not really an API endpoint simply
        # produces nothing rather than being scraped into a plausible answer.
        ladder = sdk._get_fetch_ladder()
        result = await ladder.fetch_structured(proposed, sdk=sdk)
    except Exception as exc:  # noqa: BLE001
        logger.info("api fallback: %s did not serve (%s)", proposed, type(exc).__name__)
        return None
    payload = getattr(result, "data", None) if result is not None else None
    if not _api_payload_answers(payload, goal):
        logger.info("api fallback: %s returned nothing the goal seeks -- refused", proposed)
        return None
    if _payload_is_too_stale_for(payload, goal):
        # REAL, ON-TOPIC, RIGHT HOST -- AND YEARS OUT OF DATE. Measured on OB01:
        # the proposed `SalesRevenueNet` concept is labelled "Deprecated
        # 2018-01-31", stops in 2018, and produced "total net sales for the
        # fiscal year 2011" for a goal asking about the most recent one. That is
        # worse than the honest wall it replaced, and nothing above could see it
        # -- `_api_payload_answers` asks only whether a value of the sought KIND
        # appears anywhere.
        logger.info(
            "api fallback: %s carries no data recent enough for this goal -- refused",
            proposed,
        )
        return None
    logger.info("api fallback: %s answered the goal the walled page could not", proposed)
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "executed": True,
        "synthetic": False,
        "args": {"url": proposed},
        "content": json.dumps(payload, default=str),
    }


#: A browserless read shorter than this is another wall, not the page. The
#: Cloudflare interstitial that prompted this is 824 chars; the real Cambridge
#: entry behind it is 36,739. Two orders of magnitude apart, so the floor does
#: not need to be clever -- and it is a LENGTH check, never a word check, so a
#: page that legitimately discusses blocking is still served.
_BROWSERLESS_RESCUE_MIN_CHARS = 1200


#: The public archive's RAW capture form. The `id_` suffix suppresses the
#: archive's own toolbar and link-rewriting, so the body is the page as the
#: crawler saw it rather than a framed copy of it.
_ARCHIVE_CAPTURE_URL = "http://web.archive.org/web/{stamp}id_/{url}"

#: Stamped into the CONTENT HEAD, never into `metadata`. MEASURED: `_snippet_text`
#: reads a fixed key list -- content, text, extracted_data, markdown, data,
#: answer, value, result, details -- which does NOT include `metadata`, and
#: `_web_read` composes its output from content/details/url/tables/links only. A
#: date the driver cannot see is a date that does not exist, and this codebase
#: has shipped that exact mistake twice. The head is also the part every
#: downstream truncation keeps.
_ARCHIVE_BANNER = (
    "[ARCHIVED COPY. The live site refuses automated access, so this is a "
    "snapshot from the public web archive{when}, not the page as it is now. "
    "Anything that changes -- prices, stock, availability, dates -- may be out "
    "of date, and the answer must say which capture it came from.]\n\n"
)


def _archive_capture_date(result: Any) -> str:
    """The capture's real date, read off the url the archive actually SERVED.

    A dated capture url is a REQUEST for the nearest capture, not an assertion
    that one exists at that instant -- the archive redirects to whatever it
    holds, so only the served url names the true capture time.
    """
    provenance = getattr(result, "provenance", None)
    served = str(getattr(provenance, "source_url", "") or "")
    match = re.search(r"/web/(\d{4})(\d{2})(\d{2})\d*(?:[a-z]{2}_)?/", served)
    if not match:
        return ""
    return " captured {}-{}-{}".format(*match.groups())


async def _archived_copy_of(sdk: Any, url: str) -> dict[str, Any] | None:
    """The page as the public archive last saw it, or None.

    THE LAST RESORT IN THE WALLED BRANCH, reached only after every LIVE route
    has refused: the browserless same-site read, the site's own API, and the
    logged-in profile browser. That ORDER is what keeps a live page from ever
    being traded for a stale one -- no freshness threshold is needed to choose
    between them, because live always wins when live exists.

    MEASURED live across an ordinary open-web sample: **6 of 21 sites refuse
    Hydra at the HTTP edge**, and for the walled ones a real capture exists in
    **5 of 8** cases, across TWO different anti-bot vendors:

        etsy           403 DataDome    -> 70,951 chars (captured 2019 -- see below)
        indeed         403 Cloudflare  -> 24,195 chars
        stackoverflow  403 Cloudflare  -> 65,024 chars
        wine.com       403 DataDome    -> 47,428 chars
        g2             403 DataDome    -> 86,762 chars
        reuters / wayfair / ebay       -> the archive refuses too; no route

    NOT A CARVE-OUT: no hostname appears in any condition. The gate is the
    caller's -- a wall that survived every live route -- and the remedy is the
    one the board's own evidence string names, "a different route".

    ⚠ ETSY'S ONLY USABLE CAPTURE IS FROM 2019, which is why the date is not
    decoration. It rides in the CONTENT HEAD so the answer can be dated. A
    snapshot presented as live is silent wrongness -- strictly worse than the
    wall it works around, because the wall at least fails honestly.

    ⚠ A SHORT BODY IS NOT A RESCUE. The archive's own "no capture" page carries
    11,267 chars of real text (measured on ebay), which is exactly the defect
    class this module documents repeatedly -- an upstream's report of its own
    failure accepted as content. `_BROWSERLESS_RESCUE_MIN_CHARS` already owns
    "too thin to be the page", and a Wayback stub falls under it.
    """
    if not url or "web.archive.org" in url:
        return None
    stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    capture_url = _ARCHIVE_CAPTURE_URL.format(stamp=stamp, url=url)
    try:
        captured = await sdk._get_fetch_ladder().fetch_document(
            capture_url, sdk=sdk, skip_cache=True
        )
    except Exception as exc:  # noqa: BLE001 - no route is an answer, not a crash
        logger.info("archived copy: %s did not serve (%s)", url, type(exc).__name__)
        return None
    body = str(getattr(captured, "markdown", "") or "").strip()
    if len(body) < _BROWSERLESS_RESCUE_MIN_CHARS:
        logger.info(
            "archived copy: no usable capture of %s (%d chars) -- refusing",
            url, len(body),
        )
        return None
    when = _archive_capture_date(captured)
    logger.info(
        "archived copy: served %s (%d chars,%s) after every live route refused",
        url, len(body), when or " date unknown",
    )
    # The SAME shape `_api_fallback_for_wall` and the browserless rescue return,
    # so the archive composes, attributes and grounds through exactly the path
    # every other recovery uses.
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "executed": True,
        "synthetic": False,
        "args": {"url": capture_url},
        "content": _ARCHIVE_BANNER.format(when=when) + body,
    }


async def _browserless_read_of_same_site(
    sdk: Any, url: str, *, goal: str = ""
) -> dict[str, Any] | None:
    """Read the site the goal NAMED, after its browser mount was refused.

    MEASURED on the WebVoyager Cambridge Dictionary tasks:

        mount(...serendipity)  -> BrowserNavigationError: HTTP 403
        FetchLadder().fetch(same url) -> 36,739 chars via reader_proxy, status 200

    The browser is refused by Cloudflare; the browserless ladder is not. Yet the
    walled-mount recovery ran alternates -> API-fallback -> profile escalation,
    and none of those reads the requested site plainly -- so a question about
    Cambridge Dictionary was answered from `api.dictionaryapi.dev`, correctly
    attributed and still not what was asked for.

    Tried FIRST because it is both better and cheaper: one ladder call against a
    substitute source or a profile browser launch, and it needs nothing
    configured.

    Returns the same shape `_api_fallback_for_wall` returns, so the caller
    composes, attributes and grounds it through exactly the same path.
    """
    if not url:
        return None
    try:
        ladder = sdk._get_fetch_ladder()
        result = await ladder.fetch_document(url, sdk=sdk)
    except Exception as exc:  # noqa: BLE001 - a walled mount is already degraded
        logger.info(
            "browserless rescue: %s did not serve (%s)", url, type(exc).__name__
        )
        return None
    markdown = str(getattr(result, "markdown", "") or "").strip()
    if len(markdown) < _BROWSERLESS_RESCUE_MIN_CHARS:
        logger.info(
            "browserless rescue: %s returned %d chars -- too short to be the page",
            url, len(markdown),
        )
        return None
    logger.info(
        "browserless rescue: read %s (%d chars) after its browser mount was refused",
        url, len(markdown),
    )

    def _served(at: str, body: str) -> dict[str, Any]:
        return {
            "tool": "read_web_page",
            "status": "success",
            "success": True,
            "executed": True,
            "synthetic": False,
            "args": {"url": at},
            "content": body,
        }

    # ONE HOP, when the page read is plainly not the page wanted. MEASURED live:
    # the rescue read dictionary.cambridge.org's FRONT PAGE (29,591 chars) and
    # answered "the retrieved content does not provide ... 'serendipity'. It only
    # shows links related to pronunciation and definitions in general" -- honest,
    # correct, and one link away from the entry.
    #
    # The condition is deliberately narrow: a goal term PRESENT in a same-site
    # link's url and ABSENT from the page just read. The absence is what makes
    # the hop necessary; the presence is what makes it a good guess. A page that
    # already contains the term is never hopped from, so an ordinary successful
    # rescue is untouched.
    #
    # Bounded to a single hop: this is a walled-mount recovery, not a crawler. If
    # one hop does not find it, "not on this page" is the right answer and stays
    # what the caller gets.
    hop = _hop_url_for_missing_term(getattr(result, "links", None), url, goal, markdown)
    if hop:
        try:
            hopped = await sdk._get_fetch_ladder().fetch_document(hop, sdk=sdk)
        except Exception as exc:  # noqa: BLE001 - a failed hop keeps what we have
            logger.info("browserless rescue: hop to %s failed (%s)", hop, type(exc).__name__)
            return _served(url, markdown)
        hopped_md = str(getattr(hopped, "markdown", "") or "").strip()
        if len(hopped_md) >= _BROWSERLESS_RESCUE_MIN_CHARS:
            logger.info(
                "browserless rescue: hopped to %s (%d chars) -- the term the goal "
                "seeks was in its link and not on the page read first",
                hop, len(hopped_md),
            )
            return _served(hop, hopped_md)
        logger.info("browserless rescue: hop to %s returned too little -- keeping the first page", hop)
    return _served(url, markdown)


def _unread_link_from_history(history: Any) -> str | None:
    """A same-site page the run has NOT read, taken from what it HAS read.

    MEASURED on OB09 and OB05, both dying `corrective_turn_budget_exhausted`:
    the repeated-read refusal tells the driver to "read another URL/source" and
    names none, so it re-proposes the same call and the run ends.

    Naming a url here was tried twice and reverted -- from `_first_unread_goal_url`
    (only returns urls the GOAL names, and these goals name none) and from
    `_next_page_url` (only understands pagination, and an index page has none).
    Neither had a candidate. Reads now carry their page's own links, and OB05's
    history holds 3-12 of them per entry, so the address finally exists.

    Most recent page first -- that is where the driver is -- and never a page
    already read, since suggesting one it has seen IS the loop being broken.
    """
    entries = [entry for entry in (history or []) if isinstance(entry, dict)]

    def _norm(url: Any) -> str:
        return str(url or "").split("#", 1)[0].rstrip("/")

    # SAME BLINDNESS, other reader: a page read via `direct_fetch_data`
    # records its url on the RESULT, not in `args`, so it was missing from
    # the already-read set and could be offered back as the "unread" next
    # hop -- i.e. re-reading the page, which is the loop this breaks.
    already = {_norm(_entry_read_url(entry)) for entry in entries}
    already.discard("")
    for entry in reversed(entries):
        for link in entry.get("links") or []:
            if _norm(link) and _norm(link) not in already:
                return str(link)
    return None


def build_repeated_call_refusal(offered: str, unread: "str | None") -> str:
    """The correction shown when the driver re-proposes an identical call.

    THE ADDRESS LEADS. It used to be appended LAST, and `llm_policy` renders a
    step's guidance as `err[:_STEP_NOTE_RENDER_LIMIT]` (600 chars) -- MEASURED
    by rebuilding this string exactly:

        no tools listed             len= 523   address visible
        typical 3 tools             len= 586   address visible
        realistic mount (7 tools)   len= 710   ADDRESS CUT
        tool list at its 400 cap    len= 966   ADDRESS CUT

    So on any real mount the driver never saw the one actionable item. 92d0ae3
    computes a good address -- live, `https://en.wikipedia.org/wiki/Nginx` for a
    status-499 goal -- and the render boundary discarded it.

    Fixed by ORDERING rather than by raising the cap, so it survives future
    truncation too, and because the leading sentence is also the one a model is
    most likely to act on. The tool list, which is the part that can balloon to
    400 chars, now sits last where losing it costs least.
    """
    lead = f"Read this page next: {unread} -- " if unread else ""
    return (
        f"{lead}You have proposed this identical call again after being told it "
        "makes no progress. Proposing it once more ends the run with no answer. "
        "Do exactly ONE of: (a) reply done with the answer from what you already "
        "read, or (b) call a tool with DIFFERENT arguments. If what you read did "
        "not contain the answer, it may be on a LATER PAGE or a different URL of "
        "the same site (try the next page, an archive/history view, or the site's "
        "public API endpoint) -- read that instead."
        + (f" Tools available: {offered}" if offered else "")
    )


def _hop_url_for_missing_term(
    links: Any, base_url: str, goal: str, page_text: str
) -> str | None:
    """The one same-site link whose url carries a goal term the page lacks.

    Returns None whenever the guess is not clearly worth making -- no goal, no
    links, or the page already discusses the term.
    """
    if not goal or not links:
        return None
    from ..action_executor import ActionExecutor
    from ..text_scoring import GROUNDING_STOPWORDS

    lowered_page = (page_text or "").lower()
    terms = [
        token
        for token in re.split(r"\W+", goal.lower())
        if len(token) > 3 and token not in GROUNDING_STOPWORDS
    ]
    missing = [term for term in terms if term not in lowered_page]
    if not missing:
        return None
    for candidate in ActionExecutor._goal_relevant_links(links, base_url, goal):
        lowered_url = candidate.lower()
        if any(term in lowered_url for term in missing):
            return candidate
    return None


#: Above this, a reply to a VALUE question is a page dump rather than an answer.
#: Generous on purpose -- a stated answer with its attribution and a caveat still
#: fits comfortably, and only a wholesale paste of page text exceeds it.
_STATED_ANSWER_MAX_CHARS = 900


#: Value-carrying lines kept when compressing a dumped page. Enough for a
#: multi-part question (R12 asks about two browsers) without letting a long table
#: become a slightly shorter dump.
_DUMP_VALUE_LINES_MAX = 12


#: HYDRA'S OWN TRUNCATION BANNER, in every shape that produces one. The banner is
#: only ever prefixed to PAGE CONTENT, so an answer carrying one is a page dump by
#: construction -- a fact about the text, not a judgement about its meaning, which
#: is what makes this safe where a relevance test would not be.
#:
#: MEASURED: OB11_ordinal_third_state returned 897 characters that BEGAN with the
#: banner -- three characters under the `_STATED_ANSWER_MAX_CHARS` bar -- so the
#: caller was handed Hydra's own instruction to its driver ("do NOT state a total
#: or a count from it") as the answer to the goal.
#:
#: Matches all three producers, because a marker that catches one misses the
#: others: `action_executor.py:627`, `orchestrator.py:9001`, `sdk.py:4561`. The
#: `N of M characters` shape is what separates the banner from prose that merely
#: mentions truncation.
_TRUNCATION_BANNER_RE = re.compile(
    r"TRUNCATED:.{0,60}?\d[\d,]*\s+of\s+\d[\d,]*\s+characters",
    re.IGNORECASE | re.DOTALL,
)


def _is_dump_answer(answer: Any) -> bool:
    """True when an 'answer' is really page text handed back whole."""
    text = str(answer or "")
    if not text.strip():
        return False
    if _TRUNCATION_BANNER_RE.search(text):
        return True
    return len(_MARKDOWN_LINK_RE.findall(text)) >= 3 or len(text) > _STATED_ANSWER_MAX_CHARS


def _compress_dump_to_values(answer: str, goal: str) -> str | None:
    """The lines of a dumped page that carry the value kinds *goal* sought.

    THE LAST RESORT, and deterministic on purpose. MEASURED on R12 with every
    stage instrumented: the page was found, fetched and retained, synthesis
    declined, no better source existed, and the run handed back the whole
    market-share table with `Chrome 68.22 %` and `Safari 16.47 %` sitting inside
    it. Everything worked except stating the answer.

    Synthesis declining is legitimate -- it is the anti-fabrication design, and
    silence beats invention. Falling all the way back to raw page text is not,
    when the typed values the goal asked for have already been identified.
    `retain_value_lines` knows exactly which lines carry them.

    No model call, so no fabrication surface: every character is copied verbatim
    from evidence the run retrieved. Returns None when the goal implies no typed
    value or the page carries none, so the caller keeps what it had.
    """
    from ..text_scoring import (
        VALUE_PATTERNS,
        goal_value_types,
        rank_lines,
        scale_near_value,
        split_lines,
        tokenize_goal,
    )

    kinds = [k for k in goal_value_types(goal) if k in VALUE_PATTERNS]
    if not kinds:
        return None
    # EVERY line carrying a sought kind, not one per kind. `retain_value_lines`
    # deliberately keeps one line per type, which is right when fitting a prompt
    # window and wrong here: R12 asks about TWO browsers, and one retained line
    # gives Chrome's share and drops Safari's. Bounded so a 500-row table does
    # not simply become a slightly shorter dump.
    lines = split_lines(str(answer or ""))
    kept = [
        line for line in lines
        if any(VALUE_PATTERNS[k].search(line) for k in kinds)
    ]
    if not kept and "price" in kinds:
        # MONEY IN A TABLE IS BARE. "Net sales 383,285" carries no currency
        # symbol because the symbol lives in the column header, so the price
        # pattern -- which needs a symbol or two decimals -- matches nothing and
        # the whole dump survived. A line carrying BOTH a money word and a
        # grouped number is a financial figure.
        #
        # Deliberately not a blanket "keep any line with a number" floor: that
        # trades an obvious failure (a visible dump) for a subtle one (plausible
        # wrong numbers presented as the answer), and a confidently wrong answer
        # is worse than an absent one.
        money_word = re.compile(
            r"\b(?:revenue|sales|income|profit|turnover|earnings|cost|fee|"
            r"price|total|net|gross)\b",
            re.IGNORECASE,
        )
        grouped = re.compile(r"\b\d{1,3}(?:,\d{3})+(?:\.\d+)?\b")
        kept = [
            line for line in lines
            if money_word.search(line) and grouped.search(line)
        ]
    if not kept:
        return None
    # CARRY THE SCALE. A figure under an "in thousands" caption is not that
    # figure: the World Bank cell reads 1,463,865.52 for a population of 1.46
    # BILLION, so stating it bare is wrong by 1000x -- and wrong CONFIDENTLY,
    # since a reader cannot see the omission.
    #
    # Attached as a note, never multiplied in place. `_answer_grounded_in_evidence`
    # grounds by digit-substring match against the retrieved text, so a rewritten
    # 1,463,865,520 is no longer a substring of the page and a now-CORRECT answer
    # would be thrown out as a fabrication. With the scale carried, the composer
    # can write "1,463,865.52 thousand = 1.46 billion" and both operands stay
    # grounded -- which the shown-calculation allowance already accepts.
    def _rendered(index: int) -> str:
        line = kept[index]
        scale = scale_near_value(lines, lines.index(line)) if line in lines else None
        return f"{line}   [figures in {scale}]" if scale else line

    # RANK BEFORE TRUNCATING, AND CHECK THE RESULT.
    #
    # MEASURED live on OB10 with the whole guard chain instrumented: the raw
    # answer was 17,778 chars, this returned 12 lines / 3,911 chars, and
    # `_is_dump_answer` was STILL True on it -- so the suite rejected the run
    # with "answer was a raw page dump" after the compressor had run and
    # reported success. Two reasons, both general:
    #
    #   * `_DUMP_VALUE_LINES_MAX` bounds the LINE COUNT and nothing bounded the
    #     SIZE. Twelve lines of prose is 4.3x the 900-char dump threshold. A
    #     bound on the wrong dimension is not a bound.
    #   * taking the FIRST twelve value lines in reading order has no notion of
    #     what the goal is about. On that page it spent the budget on a
    #     522-char image caption, a fictional "Year 1 | $400" worked example,
    #     and 1790s Revolutionary War debt, while the goal asked for today's
    #     figure.
    #
    # So: relevance decides what survives, the document's own order decides how
    # it reads, and the bound is `_is_dump_answer` ITSELF rather than a
    # re-derivation of its thresholds -- this cannot emit something the caller
    # would still call a dump, and it cannot drift from that predicate either.
    order = list(range(len(kept)))
    tokens = tokenize_goal(goal)
    if tokens and len(kept) > 1:
        ranked = rank_lines(kept, tokens)
        if ranked:
            by_relevance = [i for _, i, _ in ranked]
            seen = set(by_relevance)
            order = by_relevance + [i for i in order if i not in seen]

    chosen: list[int] = []
    for index in order[:_DUMP_VALUE_LINES_MAX]:
        trial = sorted(chosen + [index])
        if _is_dump_answer("\n".join(_rendered(i) for i in trial)):
            continue  # adding this line would hand back a dump again
        chosen.append(index)
    if not chosen:
        return None
    return "\n".join(_rendered(i) for i in sorted(chosen))


def _finalize_answer(answer: Any, goal: str) -> str | None:
    """The compressed form of *answer* when it is a page dump, else None.

    ONE choke point for every path that produces a final answer. There are three,
    and until now only one of them checked: `_run_result_from_api_fallback` ends
    with `answer or served["content"]`, handing back the fetched page verbatim
    when its own synthesis declines, and `_merge_sub_runs` is reached by an early
    return in `run()` that never touches the guarded tail.

    MEASURED: an off-board suite on sites never tuned against scored 3/12 against
    the board's 10/14, and FIVE of the nine failures were raw page text -- SEC
    filing chrome, a Debian changelog header, an Our World in Data credit line, a
    Wikipedia list page. The compressor was working; it was simply not on those
    paths. The board's dump failures happened to exit through the guarded one,
    which is what made a sample-fitted fix look general.

    Returns None when there is nothing to do, so a caller can keep what it had.
    """
    text = str(answer or "")
    if not text.strip() or not _is_dump_answer(text):
        return None
    compressed = _compress_dump_to_values(text, goal)
    # CHECK THE OUTCOME, not merely that something changed. `compressed != text`
    # was the whole test, so a SHORTER DUMP counted as a success -- measured on
    # OB10, where 17,778 chars became 3,911 chars that were still a dump and
    # were accepted as the final answer. Same shape as an action reporting
    # success without looking at the page, and a download verified by its
    # filename rather than its bytes: the work was done and never inspected.
    if compressed and compressed != text and not _is_dump_answer(compressed):
        return compressed
    return None


def _action_readback_answer(result: dict[str, Any]) -> str:
    """The produced page's own words, when an action already observed them.

    THE MEASURED DEFECT. `sdk.run(<fill-and-submit>, https://httpbin.org/forms/post)`,
    k=3: run 1 answered with a dump of the PRE-SUBMIT form, runs 2 and 3 answered
    `''` under `stop_reason=no_answer_found` -- and all three carried, at
    `trace[N]['result']['post_action_evidence']['page_says_after_action']`, 240
    characters of httpbin's own echo:

        { "args": {}, "data": "", "files": {}, "form": { "custname":
          "Ada Lovelace", "custtel": "5551234" }, "url": "https://httpbin.org/post" }

    the literal proof the submission landed, carrying the value that was typed.
    The readback mechanism works. Its result never reached the field a caller
    reads -- the third time in this repo that computing evidence has been
    mistaken for delivering it, and the live guard scored it GREEN because it
    greps the whole result blob rather than the answer.

    NOT `_evidence_payload_text`. That owner reads evidence payloads off live
    `history` entries; this reads a FINISHED run result, where the observation
    sits under a step's `result`/`output`. Different container, so reusing it
    would mean reshaping one to look like the other for no gain.

    Returns "" when nothing was observed -- the caller must not be able to
    invent an answer out of an action that watched nothing.
    """
    segment = ""
    for container in ("trace", "results"):
        for entry in reversed(result.get(container) or []):
            if not isinstance(entry, dict):
                continue
            for slot in ("result", "output"):
                payload = entry.get(slot)
                if not isinstance(payload, dict):
                    continue
                evidence = payload.get("post_action_evidence")
                if not isinstance(evidence, dict):
                    continue
                # BOTH KEYS. A click stores the page's reply under
                # `page_says_after_action`; `submit_form` is deliberately
                # excluded from that writer and stores the SAME
                # `_changed_text_segment` under `page_says_after_submit`
                # instead, so the two do not append it twice. Reading only the
                # click key meant the fill-and-submit path -- the shape a form
                # goal most often takes -- still answered with the pre-submit
                # page. A second key for one fact is invisible to anything that
                # was told about the first.
                text = ""
                for key in ("page_says_after_action", "page_says_after_submit"):
                    text = str(evidence.get(key) or "").strip()
                    if text:
                        break
                if text:
                    segment = text
                    break
            if segment:
                break
        if segment:
            break
    if not segment:
        return ""
    # ATTRIBUTED, because this is the page speaking rather than a conclusion
    # Hydra reached -- and BOUNDED, or the rescue becomes the very page dump the
    # guard around it exists to reject.
    prefix = "After the action, the page reported: "
    room = _STATED_ANSWER_MAX_CHARS - len(prefix) - 1
    if len(segment) > room:
        segment = segment[:room].rstrip() + "\u2026"
    return prefix + segment


def _guard_run_answer(result: dict[str, Any], goal: str) -> dict[str, Any]:
    """Apply the page-dump guard to a finished run result, in place.

    Companion to `_finalize_answer` for the exits that return a whole result
    dict rather than an answer string. `_run_one_destination` has SIX returns,
    not the three I guarded by reading the code -- the two in the
    navigation-error path were unreachable by the guard, which is why an
    off-board re-run came back byte-identical with raw page text while the unit
    tests were green. A structural test now counts the returns so a new one
    cannot be added silently.
    """
    if not isinstance(result, dict):
        return result
    tidied = _finalize_answer(result.get("answer"), goal)
    if tidied:
        result["answer"] = tidied
        for entry in reversed(result.get("results") or []):
            if isinstance(entry, dict) and isinstance(entry.get("answer"), str):
                entry["answer"] = tidied
                break
        return result
    # THE RUN WATCHED THE PAGE AND THEN SAID NOTHING. Before deciding that an
    # answer is missing or unusable, spend what the run already observed: an
    # action that submitted something and read the page back holds the outcome
    # the goal asked for. See `_action_readback_answer` for the k=3 measurement.
    #
    # Placed HERE, above both the dump branch and the empty-answer return,
    # because both shapes were measured on the same goal -- run 1 handed back
    # the pre-submit form, runs 2 and 3 handed back nothing.
    #
    # A real answer never reaches this point: `_finalize_answer` returned above
    # with it. So this is a last resort, not a preference.
    # ONLY THE TWO SHAPES THAT WERE MEASURED. `_finalize_answer` returning
    # falsy does NOT mean the run said nothing usable -- it rejects answers it
    # cannot tidy against the goal too, and the first version of this rescue
    # overwrote one of those (caught by its own bound test). The rescue applies
    # when the answer is ABSENT or is a DUMP, which is exactly runs 2/3 and
    # run 1 of the live measurement, and never to a stated answer.
    current_answer = str(result.get("answer") or "").strip()
    observed = ""
    if not current_answer or _is_dump_answer(result.get("answer")):
        observed = _action_readback_answer(result)
    if observed:
        result["answer"] = observed
        for entry in reversed(result.get("results") or []):
            if isinstance(entry, dict) and isinstance(entry.get("answer"), str):
                entry["answer"] = observed
                break
        # AND THE TERMINAL MUST STOP CONTRADICTING IT. A result carrying an
        # answer beside `no_answer_found` tells a caller branching on the
        # contract's own enum that nothing was found. Cleared rather than
        # renamed: no new terminal is invented, and the call at :6331 runs
        # BEFORE the stamp at :6351, so the existing owner simply never marks a
        # run empty-handed that is not.
        if str(result.get("stop_reason") or "").lower() in _NO_ANSWER_TERMINALS:
            result["stop_reason"] = ""
        return result
    if not _is_dump_answer(result.get("answer")):
        return result
    # PAGE TEXT NOTHING COULD COMPRESS IS NOT AN ANSWER, and a run that ends on
    # it did not succeed. MEASURED live on a counting goal: the run returned
    # "Root Zone Management\n\tThe Domain Name System (DNS) root zone is the
    # highest-level of the naming hierarchy..." -- no number anywhere -- under
    # `stop_reason=verified_success`.
    #
    # Blanking the text ALONE would be worse than leaving it: the run would then
    # claim success over nothing. So the CLAIM is corrected too, exactly as
    # `_run_result_from_api_fallback` already does. `status`/`success` mean "the
    # run executed" and callers branch on them, so they are left alone -- and a
    # run that already reported a more specific terminal (a wall, an exhausted
    # budget) keeps it, because that says more than "no answer".
    result["answer"] = ""
    for entry in reversed(result.get("results") or []):
        if isinstance(entry, dict) and isinstance(entry.get("answer"), str):
            entry["answer"] = ""
            break
    if str(result.get("stop_reason") or "") in ("", "verified_success"):
        result["stop_reason"] = "no_answer_found"
    # ...AND THE CANONICAL VERDICT WITH IT.
    #
    # `run_status` is stamped ONCE, by `merge_legacy_run_result` inside
    # `_agent_loop` -- which has already returned by the time this guard runs on
    # the main tail (:5823). So correcting `stop_reason` alone left
    # `run_status: "verified"` standing beside an EMPTY answer. MEASURED live,
    # k=3 against https://httpbin.org/forms/post: 2 of 3 runs reported
    # `stop_reason=no_answer_found  run_status=verified  answer=""`. A caller
    # doing the documented thing -- branching on the contract's own enum -- is
    # told a run that states nothing was verified, which is the worst outcome
    # available.
    #
    # Restamped whenever the answer was BLANKED, not only when the terminal
    # changed: a run that already carried a more specific terminal (a wall, an
    # exhausted budget) keeps that reason, and its verdict must still follow the
    # fact that it now delivers nothing.
    #
    # Guarded on the field being PRESENT so this cannot invent a canonical
    # verdict on a result that has not been merged yet -- the merge is what owns
    # stamping it the first time. The verdict itself still comes from
    # `_map_legacy_status`, the single owner, so a run the loop demoted can never
    # be promoted here.
    if "run_status" in result:
        restamp_run_status(result)
    return result


def _apply_run_tail_guards(result: dict[str, Any], goal: str) -> dict[str, Any]:
    """Run the tail guards a finished result must pass, whichever path built it.

    THE MEASURED DEFECT. A run leaves the orchestrator by TWO paths and only one
    of them was guarded. The single-destination tail applies the dump guard and
    then demotes a run that came back empty. `_merge_sub_runs` -- the fan-out
    path, which is the one a MULTI-SOURCE goal takes -- ends with

        "stop_reason": "verified_success" if succeeded else "no_route",

    where `succeeded` is computed from each sub-run's STATUS and never from the
    merged ANSWER. So a fan-out whose sources all reported that they found
    nothing was announced as VERIFIED.

    MEASURED, off-board suite at HEAD, cold with `HYDRA_ARCHIVE_DB` pinned --
    OB07_multi_source_standards, 40 steps, `stop_reason=verified_success`:

        'The content does not specify the number of characters defined by the
         current Unicode standard. (source: www.unicode.org)

         The content does not specify the number of top-level domains in the
         official DNS root zone. (source: www.iana.org)'

    Two sentences, both refusals, stamped verified. A caller doing the documented
    thing -- branching on the run contract -- is told that succeeded.

    NOTHING NEW IS INVENTED HERE. It calls the two existing owners in the order
    the single-destination tail already calls them, and reports `no_answer_found`,
    which already exists. The ANSWER is deliberately kept: "I could not find it"
    is worth more to a calling agent than a blank, and it is what the run learned.
    """
    if not isinstance(result, dict):
        return result
    _guard_run_answer(result, goal)
    if _run_came_back_empty(result, goal):
        # A more specific terminal says more than "no answer" and is kept, exactly
        # as `_guard_run_answer` does for the same reason.
        if str(result.get("stop_reason") or "") in ("", "verified_success"):
            result["stop_reason"] = "no_answer_found"
        if "run_status" in result:
            restamp_run_status(result)
    return result


def _run_came_back_empty(result: Any, goal: str) -> bool:
    """True when a finished run states no value of the kind *goal* asked for.

    Reuses `_api_payload_answers`, which already owns "does this text carry what
    the goal is after". A goal implying no typed value is exempt: "carries none"
    would be vacuously true and every prose run would look empty-handed.
    """
    if not isinstance(result, dict):
        return False
    from ..text_scoring import goal_value_types

    answer = str(result.get("answer") or "")
    # NO ANSWER AT ALL is empty-handed whatever the goal seeks. This used to sit
    # BELOW the value-kind check, so a run that produced literally nothing was
    # exempt from every recovery path whenever its goal implied no typed kind --
    # measured on R09: `answer: None`, `came_back_empty: False`, zero fallback
    # calls. Absence of a value KIND is not evidence that an absent answer is
    # acceptable.
    if not answer.strip():
        return True
    # RAW PAGE MARKUP is never an answer, whatever the goal type. Measured on
    # R09 -- "the current UTC time, as HH:MM" -- whose answer was
    # '[](https://timeapi.io/)\n\n[API Docs ](https://timeapi.io/swagger/)...':
    # the page's own link list, pasted whole. That goal implies none of the four
    # value kinds, so every check below exempted it and the run reported a menu
    # as its answer. No stated answer carries three markdown links; a page dump
    # always does.
    if len(_MARKDOWN_LINK_RE.findall(answer)) >= 3:
        return True
    kinds = goal_value_types(goal)
    if not kinds:
        return False
    # EVERY kind must appear, and presence is checked across the WHOLE answer
    # rather than per line. Both halves were measured:
    #
    #   * "any kind" is too lax -- R14's goal seeks a version AND a date, and a
    #     page-dump answer ("We read every piece of feedback...") matched one
    #     kind somewhere in its text, so the run was called answered and the
    #     fallback never fired;
    #   * per-LINE counting is too strict -- `retain_value_lines` claims each
    #     line for one kind, so the correct one-line answer "Flask 0.1 was
    #     released on 16 April 2010." retains ONE line for TWO kinds and looks
    #     incomplete. That rule is right for a page, where the values live on
    #     different lines, and wrong for a sentence.
    from ..text_scoring import VALUE_PATTERNS

    if any(k in VALUE_PATTERNS and not VALUE_PATTERNS[k].search(answer) for k in kinds):
        return True
    # PRESENCE IS NOT RELEVANCE. Everything above asks whether a value of the
    # sought KIND occurs anywhere in the text, never whether it is the value the
    # goal wanted. MEASURED live: OB11 answered a population question with "Page
    # Last Revised - May 26, 2026 255 characters maximum" and OB09 answered a
    # life-expectancy question with "OECD (2023) - with minor processing by Our
    # World in Data"; both reported `verified_success` at ONE step with zero
    # refusals, because a number and a year were present. Correcting the count
    # PATTERN (a year is not a count) did not touch this -- OB11 simply started
    # passing on a different chrome number, which is how we know.
    #
    # THE OBVIOUS RULE IS WRONG: "the answer must share words with the goal"
    # rejects "Paris." and a bare "23,190,000.", both correct and neither
    # sharing a word. ("Paris." is exempt anyway -- that goal implies no kind --
    # but the bare count is not.) So an answer qualifies by naming its SUBJECT
    # or by BEING the value.
    #
    # And a subject term is one the SOURCE does not already supply: echoing the
    # site you just read is not evidence you answered it. That clause is what
    # catches OB09 -- its only overlap with the goal is our/world/data, all of
    # them inside `ourworldindata.org`, and it names neither Japan nor life
    # expectancy.
    #
    # Deliberately strict, having checked what strictness costs: the original
    # answer is preferred over raw served content
    # (`test_a_fallback_never_returns_a_worse_answer`), so a false "empty" buys
    # one more fetch rather than losing the answer.
    from ..text_scoring import GROUNDING_STOPWORDS, tokenize_goal

    goal_tokens = tokenize_goal(goal)
    if goal_tokens:
        lowered = answer.lower()
        source_text = " ".join(
            str((entry.get("args") or {}).get("url") or "")
            for entry in (result.get("results") or [])
            if isinstance(entry, dict)
        ).lower()
        names_subject = any(
            re.search(r"\b" + re.escape(token), lowered) and token not in source_text
            for token in goal_tokens
        )
        if not names_subject:
            # IS the answer simply the value? Strip every sought value and see
            # whether anything MEANINGFUL is left -- "It is 23,190,000." leaves
            # only filler, while the chrome above leaves "page last revised ...
            # characters maximum".
            residue = lowered
            for kind in kinds:
                if kind in VALUE_PATTERNS:
                    residue = VALUE_PATTERNS[kind].sub(" ", residue)
            leftover = {
                word for word in re.findall(r"[a-z]{3,}", residue)
                if word not in GROUNDING_STOPWORDS
            }
            if leftover:
                return True
    # A PAGE DUMP is not an answer, however many values it happens to contain.
    # Measured on R14: the run "answered" with "We read every piece of feedback,
    # and take your input very seriously.\nYou must be signed in to star a
    # repository..." -- github chrome, thousands of characters, and somewhere in
    # it a version-shaped and a year-shaped string, so presence-anywhere called
    # it answered. A question asking for a version and a date is answered in a
    # sentence; at this length the values are incidental to the text rather than
    # its subject.
    return len(answer) > _STATED_ANSWER_MAX_CHARS


def _fixed_proposal(url: str) -> Any:
    """A proposer that always names *url* -- lets an ALREADY-KNOWN alternate go
    through exactly the same checks as an LLM-proposed one (somewhere new,
    readable, carries a value of the kind sought) without a policy call."""

    async def _propose(_goal: str, _tried: list[str]) -> str:
        return url

    return _propose


async def _better_source_fallback(
    sdk: Any,
    goal: str,
    tried_urls: list[str],
    *,
    propose_source_url: Any,
) -> dict[str, Any] | None:
    """Fetch a source that HAS the answer, when the ones tried did not.

    MEASURED live on R14 -- "the very first version of Flask ever released, from
    the project's own repository history":

        releases      len=47,977   has "0.1"? False
        releases?p=8  len=9,136    has "0.1"? False   (past the end, a shell)
        CHANGES.rst   len=73,507   has "0.1"? TRUE, has "2010"? TRUE
        run: max_steps_reached, 26 steps, {"first release": "Not found"}

    Flask's GitHub Releases pages do not contain 0.1 anywhere -- the project
    predates GitHub Releases. Twenty-six steps were spent paginating a list that
    never held the answer, and better retrieval, better pagination and a browser
    all fail equally, because the problem is the SOURCE.

    Same shape as `_api_fallback_for_wall`, and deliberately the same checks:
    somewhere NEW, fetched through the ordinary ladder, and the payload must
    carry a value of the kind the goal seeks -- otherwise a plausible page turns
    "not found" into a confident wrong answer, which is worse.
    """
    try:
        proposed = await propose_source_url(goal, tried_urls)
    except Exception as exc:  # noqa: BLE001 - a fallback must never raise
        logger.info("better-source: no proposal (%s)", type(exc).__name__)
        return None
    if not isinstance(proposed, str) or not proposed.strip():
        return None
    proposed = proposed.strip()
    # A RENDERED file view is not the file. Rewritten before anything else, so
    # the "already tried" check and the fetch both act on the url that actually
    # carries bytes -- measured on R14, where the proposal was a github blob page
    # whose server-side content is navigation chrome.
    proposed = _raw_file_url(proposed)
    already = {str(u or "").rstrip("/") for u in (tried_urls or [])}
    if proposed.rstrip("/") in already:
        logger.info("better-source: %s was already tried -- refused", proposed)
        return None
    # STRUCTURED FIRST, then the document ladder. This fetched documents only,
    # so it could never use a JSON API -- `fetch_document` is (cache, static,
    # reader_proxy) and `_from_static` declines anything that is not HTML.
    # Measured on R09: the run detected its own empty answer and called this,
    # and it came back with nothing, because the answer to "the current UTC time"
    # lives in a JSON endpoint by nature. So do exchange rates, weather, stock
    # prices and every other live quantity -- the whole class was unreachable
    # from here while the walled-page fallback next door reached it fine.
    text = ""
    from_payload = False
    try:
        ladder = sdk._get_fetch_ladder()
        structured = await ladder.fetch_structured(proposed, sdk=sdk)
        payload = getattr(structured, "data", None) if structured else None
        if payload:
            text = json.dumps(payload, default=str)
            from_payload = True
    except Exception as exc:  # noqa: BLE001 - fall through to the document rung
        logger.debug("better-source: no structured rung for %s (%s)", proposed, type(exc).__name__)
    if not text:
        try:
            result = await sdk._fetch_document_via_ladder(proposed)
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "better-source: %s not readable (%s)", proposed, type(exc).__name__
            )
            return None
        if result is not None:
            text = getattr(result, "markdown", "") or getattr(result, "content", "") or ""
    if not str(text or "").strip():
        logger.info("better-source: %s returned nothing -- refused", proposed)
        return None
    # A PAGE IS GRADED AS A PAGE, A PAYLOAD AS A PAYLOAD. `text` comes from
    # either rung above, and `_api_payload_answers` exists for JSON bodies: it
    # rejects any STRING carrying 3+ markdown links as navigation chrome. Nearly
    # every real page has 3+ links, so grading a document read with it threw
    # away almost everything this recovery retrieved.
    #
    # MEASURED from OB07's own log, then confirmed against the live pages:
    #
    #     page             chars     md links   _api_payload_answers
    #     IANA root db     161,109      1,646   False  <- REFUSED
    #     Cambridge         36,986        160   False  <- REFUSED
    #
    # The IANA page is the one holding the answer OB07 needs, and Cambridge is
    # the page a sibling mechanism exists to protect. Same mistake 9cc7205 had
    # already caught next door, surviving one function away.
    if from_payload:
        answers = _api_payload_answers(text, goal)
    else:
        answers = not _read_carries_no_sought_value(
            {"success": True, "content": text, "args": {"url": proposed}}, goal
        )
        if answers and len(text) < _VALUELESS_READ_MIN_CHARS:
            # That predicate ABSTAINS below its floor -- a short read is too
            # little evidence to call a page valueless -- and abstention is not
            # acceptance. Caught by the gate: a 47-char "Contributing guide.
            # Please open a pull request." was let through, which is exactly the
            # confident-wrong-answer this fallback must not manufacture.
            from ..text_scoring import goal_value_types

            if goal_value_types(goal) and not retain_value_lines(text.splitlines(), goal):
                answers = False
    if not answers:
        logger.info("better-source: %s carries nothing the goal seeks -- refused", proposed)
        return None
    logger.info("better-source: %s carries what the pages already read did not", proposed)
    return {
        "tool": "read_web_page",
        "status": "success",
        "success": True,
        "executed": True,
        "synthetic": False,
        "args": {"url": proposed},
        "content": text,
    }


def _stamp_source_host(result: dict[str, Any], target: str | None) -> None:
    """Record which SITE each of a sub-run's evidence entries came from.

    Stamped here, at the sub-run boundary, because this is the only place that
    knows the answer for certain. Inferring it later from neighbouring entries
    fails on exactly the histories that need it: a fan-out CONCATENATES its
    sub-runs, so the entry before a mounted read may belong to a different
    sub-run and a different site. Measured, all three sources of the live
    three-project answer attributed to one of them:

        Python:   "Python 3.14.6"      from www.python.org
        Node.js:  "v24.19.0 Latest LTS" from www.python.org
        Go:       "go1.26.0"            from www.python.org

    Only entries with no url of their own are stamped -- a read that names its
    url keeps it, including one that navigated away from the mount.
    """
    if not isinstance(result, dict) or not target:
        return
    host = urllib.parse.urlparse(str(target)).hostname
    if not host:
        return
    for key in ("results", "trace"):
        for entry in result.get(key) or []:
            if isinstance(entry, dict) and not _entry_host(entry):
                entry.setdefault("source_host", host)


def _evidence_source_label(
    entry: dict[str, Any], fallback_host: str | None = None
) -> str:
    """Name of the source one history entry's evidence came from.

    A read records its URL under ``args["url"]`` (stamped by the agent loop and
    by the proactive multi-source read); anything else is named by its tool.

    The label is the URL's HOST only -- no scheme, no port, no path, no query.
    That is not cosmetic: ``_answer_grounded_in_evidence`` rebuilds the run's
    evidence text WITHOUT these labels, and rejects an answer asserting any
    >=2-digit number absent from it. A full-URL label (``:8080``, ``/p/12345``)
    would put digits in front of the composer that can never be grounded, so an
    otherwise CORRECT answer that cited its source would be thrown away. A host
    is the smallest label a reader can still attribute with.
    """
    host = _entry_host(entry)
    if host:
        return host
    # A MOUNTED tool (direct_fetch_data, a compiled selector read) has no url
    # argument -- the url is the mount's, established once when the session
    # opened and not repeated per call. Falling straight through to the tool name
    # put "from direct_fetch_data" in a live answer whose goal asked "tell me
    # which site you read each from": not a site, not checkable, and the one part
    # of the goal that could not then be answered. `_stamp_source_host` records
    # the mount's host on such an entry at the sub-run boundary, which is the
    # only place that knows it for certain.
    stamped = entry.get("source_host")
    if isinstance(stamped, str) and stamped.strip():
        return stamped.strip()
    if fallback_host:
        return fallback_host
    return str(entry.get("tool") or "source")


#: Link text that means "the next page of this list", in reading order of
#: preference. Kept short and unambiguous -- a mislabelled follow costs a step.
_NEXT_LINK_WORDS = ("next", "older", "more", "›", "»", "→")

#: The same words, matched as WORDS. MEASURED live walking books.toscrape.com:
#: the substring test `"more" in text` fired on the product tile
#: `[Something More Than This](.../something-more-than-this_834/index.html)`,
#: so the walk stepped off the catalogue onto a book detail page. Substring
#: keyword tables are this repository's most-measured defect class
#: (compare/comparison, order/author-order, version/conversion, "fee" matching
#: "feedback"); `nextdoor` and `moreover` are the same trap.
_NEXT_LINK_WORD_RE = re.compile(
    r"(?<![a-z])(?:next|older|more)(?![a-z])|[›»→]", re.IGNORECASE
)

_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]{0,80})\]\((https?://[^\s)]+)\)")
_PAGE_QUERY_RE = re.compile(r"([?&]page=)(\d+)", re.IGNORECASE)
_PAGE_PATH_RE = re.compile(r"(/page/)(\d+)", re.IGNORECASE)
#: `page-9.html`, `page_3/` -- the hyphen/underscore form every shop template
#: uses (books.toscrape, WooCommerce, most blog engines). The segment must BEGIN
#: with `page`, so `homepage-3-reasons.html` is not page 3.
_PAGE_SLUG_RE = re.compile(r"(?:^|[/\-_])page[-_](\d+)(?![0-9a-z])", re.IGNORECASE)


def _page_number(url: str) -> int | None:
    """The page this URL addresses, from ?page=N, /page/N or page-N; else None.

    The hyphenated form was missing, and its absence is not cosmetic: a walk
    that cannot tell it is on page 9 cannot tell that a candidate does not
    advance, which is how a harvest of books.toscrape.com stepped sideways onto
    a product page and reported nine pages of a fifty-page list as a whole set.
    """
    for pattern in (_PAGE_QUERY_RE, _PAGE_PATH_RE):
        match = pattern.search(url or "")
        if match:
            try:
                return int(match.group(2))
            except ValueError:
                return None
    slug = _PAGE_SLUG_RE.search(urllib.parse.urlsplit(url or "").path)
    if slug:
        try:
            return int(slug.group(1))
        except ValueError:
            return None
    return None


#: Words that mean "the earliest one", word-bounded. `first` inside `firstly`,
#: `original` inside `original-equipment` -- the substring trap that produced
#: three separate live failures earlier in this campaign (`compare` not matching
#: `comparison`, `order` inside `author order`, `version` inside `conversion`).
_OLDEST_GOAL_RE = re.compile(
    r"(?<![a-z])(?:very\s+)?(?:first|earliest|oldest|original|initial)(?![a-z-])",
    re.IGNORECASE,
)


#: The goal asks for whatever the value is NOW, not at a stated past moment.
_CURRENT_GOAL_RE = re.compile(
    r"(?<![a-z])(?:current(?:ly)?|latest|most\s+recent|newest|as\s+of\s+today"
    r"|right\s+now|today|up[\s-]?to[\s-]?date|present)(?![a-z-])",
    re.IGNORECASE,
)

#: How far back a source may stop and still be answering "the most recent".
#: Real data lags -- a filing or census figure from two years ago genuinely IS
#: the latest one -- so this is deliberately generous. It exists to catch a
#: source that stopped an ERA ago, not one that is merely behind.
_STALE_AFTER_YEARS = 3

#: Years appear in payloads as plain four-digit tokens far more reliably than in
#: any parseable date field, across every API shape.
_PAYLOAD_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")


def _goal_wants_the_current(goal: str) -> bool:
    """True when *goal* asks for the value as it stands now.

    Counterpart to `_goal_wants_the_oldest`: the direction is in the question.
    A goal naming its own year ("net sales in fiscal year 2011") is asking for
    history and must never be judged against today.
    """
    return bool(_CURRENT_GOAL_RE.search(str(goal or "")))


def _payload_is_too_stale_for(payload: Any, goal: str, now_year: int | None = None) -> bool:
    """True when *goal* wants a current value and *payload* stops years ago.

    MEASURED on OB01. The driver proposes `us-gaap/SalesRevenueNet.json`, whose
    own label reads "Revenue, Net (Deprecated 2018-01-31)" and whose newest row
    is 2018, and the run answered "total net sales for the fiscal year 2011"
    to a goal asking for the most recent one. The payload is real, on-topic and
    from the right host -- and wrong, which no existing check could see:
    `_api_payload_answers` asks only whether a value of the sought KIND appears.

    The prompt route is closed. Asking the driver to "pick the endpoint that is
    still maintained -- not one marked deprecated, superseded or legacy" left it
    proposing the same url 3/3.

    Three properties keep a wrong rejection cheap, since refusing costs the
    answer and returns the run to its honest walled result:

      * only recency-seeking goals are judged, so the same payload still
        answers "net sales in 2011" perfectly;
      * only POSITIVE evidence rejects -- a payload with no year at all, which
        is most of them, can never be refused (checked live against
        api.stackexchange.com);
      * the window is generous, because real data lags and a figure from two
        years ago IS the latest one.
    """
    if not payload or not _goal_wants_the_current(goal):
        return False
    text = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    years = [int(y) for y in _PAYLOAD_YEAR_RE.findall(text)]
    if not years:
        return False
    if now_year is None:
        now_year = time.gmtime().tm_year
    return max(years) < now_year - _STALE_AFTER_YEARS


def _goal_wants_the_oldest(goal: str) -> bool:
    """True when the goal asks for the EARLIEST item of a list.

    The direction is in the question: "the very first version ever released"
    wants the tail of a reverse-chronological list, which every list view puts on
    its highest page number. Measured on R14 -- 26 steps walking forward one page
    at a time and the budget gone before the tail.
    """
    return bool(_OLDEST_GOAL_RE.search(str(goal or "")))


def _last_page_url(content: Any, current_url: str) -> str | None:
    """The HIGHEST-numbered page of the list *current_url* is showing, or None.

    A pager on page one already names its last page, so the tail is one hop away
    rather than N. Same-origin only, exactly as `_next_page_url` requires: a
    "last" link pointing elsewhere is not this list's last page.

    Returns None when no pager is visible or the highest page is the one already
    being read, so a list that numbers nothing falls back to the ordinary walk.
    """
    if not isinstance(content, str) or not content.strip() or not current_url:
        return None
    try:
        current = urllib.parse.urlsplit(current_url)
    except Exception:  # noqa: BLE001
        return None
    if not current.netloc:
        return None
    best_url: str | None = None
    best_page = _page_number(current_url) or 1
    for _text, href in _MARKDOWN_LINK_RE.findall(content):
        try:
            parsed = urllib.parse.urlsplit(href)
        except Exception:  # noqa: BLE001
            continue
        if parsed.netloc and parsed.netloc != current.netloc:
            continue
        page = _page_number(href)
        if page is not None and page > best_page:
            best_page = page
            best_url = urllib.parse.urljoin(current_url, href)
    return best_url


def _next_page_url(content: Any, current_url: str) -> str | None:
    """The next page of the list *current_url* is showing, or None.

    The tail of a list is a real destination -- a project's FIRST release, the
    oldest post, the last row -- and every list view puts it on a later page.
    Live, a driver told in plain words that the value "may be on a LATER PAGE"
    re-proposed the same first-page read until the run ended. Telling a model to
    paginate does not make it paginate, so the repeated-read guard advances the
    read itself, exactly as it already redirects a stuck read to an unread
    goal-named URL.

    Same-origin only: a "Next" link pointing somewhere else is not this list's
    next page, and following it would hand navigation to page content.
    """
    if not isinstance(content, str) or not content.strip() or not current_url:
        return None
    try:
        current = urllib.parse.urlsplit(current_url)
    except Exception:  # noqa: BLE001
        return None
    if not current.netloc:
        return None

    links = _MARKDOWN_LINK_RE.findall(content)
    same_origin = [
        (text.strip().lower(), url)
        for text, url in links
        if urllib.parse.urlsplit(url).netloc == current.netloc
        and url != current_url
    ]
    if not same_origin:
        return None

    here = _page_number(current_url)
    wanted = (here + 1) if here is not None else 2

    # An explicit "next"-ish label wins, but only when it really does ADVANCE.
    #
    # "Advance" is now a mechanism rather than a hope. A list that NUMBERS its
    # pages numbers its next page too, so once we know we are on page 9 an
    # unnumbered candidate is not page 10 -- it is a link to something else on
    # the page. Measured live: without this, walking books.toscrape.com left the
    # catalogue at page 9 for a book detail page, which offers no next link, so
    # the harvest declared nine pages of a fifty-page list to be the whole set.
    # When `here` is None the page we are on is unnumbered, and an unnumbered
    # target (a cursor pager) is still the only candidate there is.
    for text, url in same_origin:
        if _NEXT_LINK_WORD_RE.search(text):
            number = _page_number(url)
            if number == wanted or (number is None and here is None):
                return url
    # Otherwise take the link that addresses exactly the next page number.
    for _text, url in same_origin:
        if _page_number(url) == wanted:
            return url

    # No link to it -- but the CURRENT url already proves the pattern. Measured:
    # github's releases view exposes links to pages 1-4 only, so a value on page 7
    # is unreachable by link-following no matter how many times we advance. This
    # is not "building a URL from a slug" (the thing a driver is rightly told
    # never to do): the page parameter is present in a url that just returned
    # content, and incrementing it is the site's own documented pagination. Only
    # ever from a url that ALREADY carries a page number, so an unpaged url is
    # never guessed at; a page past the end simply returns nothing and the read
    # stops being useful, which the guard's own accounting already bounds.
    if here is not None:
        for pattern in (_PAGE_QUERY_RE, _PAGE_PATH_RE):
            if pattern.search(current_url):
                return pattern.sub(
                    lambda m: f"{m.group(1)}{wanted}", current_url, count=1
                )
    return None


#: How many "could not render" reads prove the browserless path cannot serve a
#: goal. One is ordinary -- a single blocked or robots-disallowed URL says nothing
#: about the rest of the run, and a browser launch is expensive.
_UNRENDERABLE_READS_BEFORE_BROWSER = 2

#: The exact signal `_web_read` emits when the ladder returned nothing usable:
#: blocked, robots-disallowed, or a JS-only page the browserless rungs cannot
#: render. Matching the message rather than inventing a second channel.
_UNRENDERABLE_MARKER = "no readable content for"

#: How many DISTINCT urls answering with byte-identical content prove the
#: browserless path is not actually serving those pages. Two is enough: two
#: different URLs cannot legitimately be the same document.
_DISTINCT_URLS_SAME_CONTENT = 2

#: Below this, identical content is unremarkable -- an empty result, a shared
#: error blurb, a one-line JSON. The shell that triggered this live was 9,134.
_IDENTICAL_CONTENT_MIN_CHARS = 500


_URL_IN_TEXT_RE = re.compile(r"https?://\S+")


def _shell_fingerprint(text: str) -> str:
    """Identify a page by its PROSE, ignoring the urls printed inside it.

    Measured: github's release pages 5, 6 and 7 are all 9,136 chars of identical
    navigation chrome and differ ONLY in their own `?page=N` links -- same
    length, three different sha256s. Fingerprinting the raw text therefore never
    matched, and an earlier version of this check could not fire on the exact
    case it was written for. Two pages that differ only in their own links are
    the same document.
    """
    stripped = _URL_IN_TEXT_RE.sub("", text or "")
    return hashlib.sha256(" ".join(stripped.split()).encode("utf-8", "replace")).hexdigest()


#: A read must carry at least this much text before "it has none of the values
#: the goal seeks" means anything. Below it the read is thin or empty, which is
#: the unrenderable signal's business, not this one's.
_VALUELESS_READ_MIN_CHARS = 400


def _read_carries_no_sought_value(entry: dict[str, Any], goal: str) -> bool:
    """True when a SUCCESSFUL, substantial read is missing a kind of value *goal*
    asks for.

    ANY missing kind, not all of them. Measured on R03 -- "India's total
    population for the most recent year, and which year":

        goal_value_types  ['date', 'count']
        page carries      the year, not the population
        answer            "The most recent year is 2025, but the corresponding
                           population value is missing."

    Requiring EVERY kind to be absent made that page look answered: one type
    matched, the retained list was non-empty, and the read that was missing the
    actual subject of the question passed as content. A goal asking for two kinds
    of value is not served by a page carrying one.

    The single-read signal. The two existing ones both need a second read --
    enough unrenderable failures, or two urls answering with one fingerprint --
    and neither can see the read that succeeds and carries nothing. Measured on
    R14: 26 steps, every read a different url with different bytes, so no
    duplicate fingerprint ever formed and no browser was ever opened.

    NOT link density, which was the first design and measured wrong: the live
    shell had a 0.00 link-to-text ratio while real content pages ran 0.75-0.90.
    Shipping it would have escalated on exactly the pages that were fine.
    """
    from ..text_scoring import goal_value_types

    if entry.get("success") is False or str(entry.get("status") or "") == "failed":
        return False
    kinds = goal_value_types(goal)
    if not kinds:
        # A prose goal implies no kind, so "is missing one" is vacuously true and
        # would fire on every page.
        return False
    text = _evidence_payload_text(_entry_evidence_payload(entry)) or ""
    if len(text) < _VALUELESS_READ_MIN_CHARS:
        return False
    # `retain_value_lines` returns one line PER kind it finds, so a short list
    # means a kind the goal asked for is not on this page.
    #
    # ONE SOURCE OF SEVERAL IS NOT ASKED FOR THE WHOLE GOAL. The rule above
    # assumes a single page is expected to answer everything, which is right
    # for a single-source goal and wrong the moment a goal names two. MEASURED
    # on OB07 ("...according to the Unicode Consortium's own site... And
    # according to IANA's own site..."):
    #
    #     goal_value_types             ['quantity', 'count']   TWO kinds
    #     IANA page retain_value_lines 1                       needs >= 2
    #     -> refused
    #
    # No single page can carry both halves, so every source is refused in turn
    # and the run is left with nothing -- which is how OB07 came to read a
    # third-party statistics blog instead of IANA. Judged against the part it
    # was fetched for, that page carries its count and is a good source.
    #
    # `_goal_is_multisource` is the existing owner; its docstring records that
    # three keyword lists once answered this separately and disagreed, so the
    # resolver's verdict is reused rather than copied into a fourth vocabulary.
    required = 1 if _goal_is_multisource(goal) else len(kinds)
    return len(retain_value_lines(text.splitlines(), goal)) < required


def _next_source_to_try(
    history: Any, goal: str, alternate_urls: Any
) -> str | None:
    """An unread alternate destination, when the page just read lacks the data.

    MEASURED across four off-board failures with one cause: Hydra reached a page
    that MENTIONS the subject rather than one that CONTAINS the value -- an SEC
    filing INDEX instead of the statement, a "List of states" article instead of
    a population ranking.

    When a substantial successful read carries none of the value kinds the goal
    seeks, the only response was `_url_needing_a_browser`: escalate and render.
    That is right for a JS shell whose content never arrived, and useless when
    the page simply does not hold the data -- rendering a filing index harder
    still produces a filing index. The resolver already ranked alternates for
    exactly this and they went unused until the run ended.

    Returns None when there is nothing to try, so the browser escalation keeps
    its turn: a shell is the OTHER cause of a valueless read and this must not
    mask it.
    """
    if not isinstance(history, list) or not alternate_urls:
        return None
    from ..text_scoring import goal_value_types

    if not goal_value_types(goal):
        return None  # no kind, so "carries none of them" is vacuous
    already = set()
    valueless = False
    for entry in history:
        if not isinstance(entry, dict):
            continue
        url = str((entry.get("args") or {}).get("url") or "")
        if url:
            already.add(url.rstrip("/"))
        if _read_carries_no_sought_value(entry, goal):
            valueless = True
    if not valueless:
        return None
    for url in alternate_urls:
        if isinstance(url, str) and url and url.rstrip("/") not in already:
            return url
    return None


def _entry_read_url(entry: Any) -> str:
    """The url a history entry read, whether it was ARGUED or RECORDED.

    `read_web_page` takes `{url}` so its url is in `args`. `direct_fetch_data`
    takes `{path, query}` and has none -- it records the source on its RESULT
    instead. Every recovery mechanism here reads `args["url"]`, so all of them
    were blind to the tool browserless runs actually use.

    MEASURED on OB10, 3 runs with a driver: `_url_needing_a_browser` returned
    None 14/14 because it was handed `tool=direct_fetch_data has_url=False`, so
    the one escape needing no visual tools never fired and the loop could only
    restate advice until the correction budget died.
    """
    if not isinstance(entry, dict):
        return ""
    args = entry.get("args")
    argued = str((args or {}).get("url") or "") if isinstance(args, dict) else ""
    if argued:
        return argued
    for payload in (entry, entry.get("output"), entry.get("result")):
        if isinstance(payload, dict):
            recorded = str(payload.get("url") or "")
            if recorded:
                return recorded
    return ""


def _url_needing_a_browser(history: Any, goal: str = "") -> str | None:
    """The URL to open in a real browser, when browserless reads have given up.

    The promotion exists and works, and a driver still will not choose it: live,
    a run paginated through a JS-rendered list, got the same empty shell every
    time, and kept reading rather than opening the browser it was offered. Same
    lesson as the pagination advance -- telling a model what to do next does not
    make it do it, so the guard does it deterministically.

    Deliberately narrow: only the "could not render" signal counts (an HTTP 429
    is a different problem and a browser will not fix it), and only after enough
    of them to prove it is the PATH failing rather than one bad URL.
    """
    if not isinstance(history, list):
        return None
    failed = 0
    newest_failed: str | None = None
    # DIFFERENT urls answering with IDENTICAL bytes is the other face of the same
    # problem, and the one that actually bit: a JS-rendered list served the SAME
    # 9,134-char shell for pages 5, 6, 7 and 8. Those reads SUCCEED -- the content
    # is non-empty, just not the page -- so the "no readable content" signal never
    # fires and a run can spend its whole budget re-reading one shell.
    by_content: dict[str, set[str]] = {}
    newest_duplicate: str | None = None
    for entry in history:
        if not isinstance(entry, dict):
            continue
        url = _entry_read_url(entry)
        if not url:
            continue
        if entry.get("success") is False:
            if _UNRENDERABLE_MARKER in str(entry.get("error") or ""):
                failed += 1
                newest_failed = url
            continue
        text = _evidence_payload_text(_entry_evidence_payload(entry)) or ""
        if len(text) < _IDENTICAL_CONTENT_MIN_CHARS:
            continue
        fingerprint = _shell_fingerprint(text)
        urls = by_content.setdefault(fingerprint, set())
        urls.add(url)
        if len(urls) >= _DISTINCT_URLS_SAME_CONTENT:
            newest_duplicate = url
    if failed >= _UNRENDERABLE_READS_BEFORE_BROWSER:
        return newest_failed
    if newest_duplicate:
        return newest_duplicate
    # Last, so the two-read signals keep priority: evidence about the PATH (it
    # cannot render, or every url returns one shell) is stronger than evidence
    # about a single page, and both are already proven.
    if goal:
        for entry in reversed(history):
            if not isinstance(entry, dict):
                continue
            url = _entry_read_url(entry)
            if url and _read_carries_no_sought_value(entry, goal):
                return url
    return None


def _unrendered_page_to_open(history: Any) -> str | None:
    """The page a stuck run has been reading but has never actually RENDERED.

    Uses `_entry_read_url`, not `args["url"]`: the tool that OB09 looped on is
    `direct_fetch_data`, which records where it read in its RESULT. Three
    earlier mechanisms keyed on the argument alone and were therefore blind to
    exactly the path that was dying.
    """
    if not isinstance(history, list):
        return None
    for entry in reversed(history):
        if not isinstance(entry, dict) or entry.get("success") is False:
            continue
        url = _entry_read_url(entry)
        if url:
            return url
    return None


def _rescue_by_rendering(
    history: Any, *, browser_launched: bool, already_escalated: bool
) -> str | None:
    """The page to open instead of ending a run that still has budget left.

    MEASURED on OB09: `corrective_turn_budget_exhausted` at 2 steps of 26 with
    `browser_launched=False`, looping on one browserless read of a JS-drawn
    chart. A real render of that same page carries "Japan 84.7" -- the answer
    the run gave up on.

    Bounded on both flags. A browser already open has had its chance at this
    page, and a second escalation inside one run is a loop rather than a
    recovery.
    """
    if browser_launched or already_escalated:
        return None
    return _unrendered_page_to_open(history)


#: Concurrent BROWSER-launching mounts allowed during a fan-out. There is no
#: admission control anywhere else in the codebase, and parallel browser launches
#: are measured to exhaust process creation on this box -- the repo's own board
#: notes say never to run two browser workloads at once. Browserless sub-runs,
#: which is most reads, are not gated at all.
_MAX_CONCURRENT_BROWSER_MOUNTS = 2


def _registrable_site(url: str) -> str:
    """The SITE a url belongs to -- `devguide.python.org` and `www.python.org`
    are one site, `go.dev` is another.

    Deliberately a last-two-labels approximation rather than a public-suffix
    dependency: this only decides whether two destinations are worth separate
    fan-out slots, and over-merging a `.co.uk` pair costs one slot while
    under-merging costs a whole source (measured: two python.org hosts took two
    of three slots and Go never ran).
    """
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return url.lower()
    if not host:
        return url.lower()
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) > 2 else host


def _fanout_destinations(goal: str, selected: Any) -> list[str]:
    """The destinations to run INDEPENDENTLY for *goal*, or [] for the single path.

    Requires BOTH signals, and that is deliberate:

    * the goal's own intent (`wants_multi_destination`) -- because alternates are
      now carried on EVERY run as recovery runway, so their mere presence says
      nothing about whether the goal wants several sources; and
    * more than one distinct-origin destination actually resolved -- because the
      intent classifier is substring-based and fragile (measured: the live R01
      goal parses True only because it contains the phrase "which site"; strip
      that clause and the identical goal parses False). Requiring a real resolved
      set stops a phrasing accident from fanning out a single-source goal.

    Returns [] for anything else, so the one-mount path is untouched.
    """
    if not isinstance(selected, tuple) or len(selected) < 2:
        return []
    # `_goal_is_multisource` is deliberately THE one predicate for this question --
    # it already folds in `parse_goal(goal).wants_multi_destination` behind its own
    # lazy import, so this introduces no fourth vocabulary and inherits the
    # no-module-scope-import guarantee an AST test pins.
    if not _goal_is_multisource(goal):
        return []
    # ONE SLOT PER SITE. `_select_multi` dedups by ORIGIN, which is right for
    # recovery runway -- a second host of the same site is a genuine fallback --
    # but wrong here, where each slot should buy a DIFFERENT source. Measured on
    # the three-project goal: the slots went to devguide.python.org,
    # nodejs.org and www.python.org, so TWO went to Python and Go never ran at
    # all. It was not walled and did not fail; it was never attempted, which is
    # why it appeared in no failure list. Rank order is preserved, so the
    # best-ranked host of a site keeps its slot.
    #
    # A SUBJECT beats a site whenever the goal names several. Site is the wrong
    # key in BOTH directions for a multi-subject goal: `versionlog.com/python`
    # and `/golang` are one site covering two subjects and deserve two slots,
    # while `devguide.python.org` and `www.python.org` are two sites covering
    # one subject and deserve one. `_select_multi` -- which the resolver already
    # runs with the same subjects -- owns that rule, so this reuses its two
    # helpers rather than restating either.
    from .search_backends import _goal_subjects
    from .target_resolver import _candidate_subject, parse_goal

    subjects = _goal_subjects(parse_goal(goal))
    urls: list[str] = []
    seen: set[str] = set()
    for candidate in selected:
        url = str(getattr(candidate, "url", "") or "")
        if not url:
            continue
        subject = _candidate_subject(candidate, subjects) if subjects else None
        key = subject if subject else _registrable_site(url)
        if key in seen:
            continue
        seen.add(key)
        urls.append(url)
    return urls if len(urls) > 1 else []


def _record_executed_step(
    trace: list[dict[str, Any]],
    result: Any,
    *,
    tool: str,
    action: str | None = None,
    args: dict[str, Any] | None = None,
) -> None:
    """Record a step that RAN, whatever shape its result happened to have.

    `call_tool` attaches compact trace records for REGISTRY tools; a tool
    dispatched by a registry bypass (`read_web_page`, `navigate`,
    `recompile_page`) returns none. Keying trace population on the presence of
    that list meant a bypass tool executed, counted against the step budget, and
    left no record: live, `steps=5` with `trace: 0 entries` and a real answer
    composed from what those steps read.

    Visibility must not depend on the result shape. Every consumer -- board
    artifacts, `raw_trace`, post-hoc diagnosis -- reads `trace`, so an invisible
    step makes the run undebuggable exactly when something went wrong.
    """
    if isinstance(result, dict) and isinstance(result.get("trace"), list) and result["trace"]:
        trace.extend(result["trace"])
        return
    entry: dict[str, Any] = {
        "tool": tool,
        "status": str((result or {}).get("status") or "completed")
        if isinstance(result, dict)
        else "completed",
    }
    if action:
        entry["action"] = action
    if args:
        entry["args"] = args
    trace.append(entry)


def _collect_synthesis_evidence(
    history: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """``(source label, text)`` for every successful evidence-producing step, in
    order.

    The source is CARRIED, not dropped: an answer composed from several sources
    can only attribute a value to a source if whatever composes it was told
    which source each piece of evidence came from.

    ONE BLOCK PER SOURCE. The prompt window is divided fairly between blocks, so
    a page read three times used to take three shares while each other source
    took one -- live, a goal naming three projects read one of them three times
    and the answer covered a different single project, because the sources
    carrying the missing facts were squeezed into a fraction of the window. Fair
    sharing between SOURCES is the intent; fair sharing between ENTRIES was the
    implementation. Drivers re-read pages (the repeated-read guards exist because
    they do), so this silently reweighted evidence toward whatever page a run got
    stuck on.

    The RICHEST read of a source wins: a later read may have carried a better
    query and surfaced more of the page. Entries with no identifiable source are
    never merged with each other -- two different tools are two sources.
    """
    parts: list[tuple[str, str]] = []
    by_source: dict[str, int] = {}
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "failed" or entry.get("success") is False:
            continue
        text = _evidence_payload_text(_entry_evidence_payload(entry))
        if not (text and text.strip()):
            continue
        # No neighbour inference here: a fan-out concatenates its sub-runs, so
        # the entry before this one may belong to a different site entirely.
        # `_stamp_source_host` put the mount's host on the entry itself.
        label = _evidence_source_label(entry)
        text = text.strip()
        url = str((entry.get("args") or {}).get("url") or "")
        key = url or f"{label}\x00{len(parts)}"
        seen = by_source.get(key)
        if seen is None:
            by_source[key] = len(parts)
            parts.append((label, text))
        elif len(text) > len(parts[seen][1]):
            parts[seen] = (label, text)
    return parts


def _js_expression_is_read_only(arguments: Any) -> bool:
    """True when an evaluate_js call only OBSERVES the page.

    The C19 live failure was eight consecutive evaluate_javascript calls issuing
    the same `.product_pod` -> {title, rating, href} read, reworded each turn
    only in how it plucked the star-rating class. Textually distinct, so the
    exact-args guard never fired; semantically identical, so none made progress.
    A read-only expression is therefore collapsed to one guard signature, while
    a mutating expression (a JS click / value assignment / navigation) keeps its
    exact args -- re-issuing THAT genuinely changes the page.
    """
    if not isinstance(arguments, dict):
        return False
    expression = arguments.get("expression")
    if not isinstance(expression, str) or not expression.strip():
        return False
    collapsed = "".join(expression.split()).lower()
    return not any(token in collapsed for token in _JS_MUTATION_TOKENS)


# WS4c: synthesized tool that makes a numbered visual mark clickable. Surfaced
# only while session["_last_element_map"] exists (set by a visual_mark call,
# popped on page rebuild/nav). Dispatched via a call_tool registry bypass to the
# id_click action, which resolves the mark by its [data-hydra-mark] DOM attribute.
_CLICK_MARKED_ELEMENT_TOOL = {
    "name": "click_marked_element",
    "description": (
        "Click the numbered element with the given id from the most recent "
        "mark_visual_elements call (the numbered boxes drawn on the page). Use "
        "when the element you need to click has no other listed tool -- e.g. a "
        "canvas/icon control surfaced only as a visual mark. Browser sessions only."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "description": "The number of the marked element to click"},
        },
        "required": ["id"],
    },
    "meta": {"action": "id_click", "always_available": True},
}


def _browserless_navigate_tool() -> dict[str, Any] | None:
    """The `navigate` helper descriptor, re-described for a BROWSERLESS session.

    A structured mount has no edge to a rendered page at all: `read_web_page`
    dispatches to `FetchLadder.fetch_document`, whose rungs are
    `(cache, static, reader_proxy)` BY CONTRACT, and the static rung returns None
    for any JS-only shell. Measured: github's paginated release list serves an
    identical 9,134-char empty shell to that path, and a value that only exists
    after TYPING is unreachable by definition. The enclave already exists
    unstarted on such a session and `RuntimeOrchestrator.navigate` already starts
    it lazily -- the driver was simply never offered the door.

    NAME / PARAMETERS / META come from the ONE place they are defined
    (`head4_schema._helper_tools`) so they cannot fork -- including
    `meta.always_available`, which keeps navigate off the relevance ranking's
    chopping block. Deferred import: head4_schema transitively imports
    runtime.planner, so a module-level import here would be circular.

    Only the DESCRIPTION is session-specific: the shared one ends "Browser
    sessions only", which is exactly backwards on the session that most needs it.
    """
    from ..heads.head4_schema import helper_tools

    for tool in helper_tools():
        if str((tool.get("meta") or {}).get("action") or "") != "navigate":
            continue
        descriptor = dict(tool)
        descriptor["meta"] = dict(tool.get("meta") or {})
        descriptor["description"] = (
            "Open a URL in a REAL BROWSER. This session is browserless: calling "
            "this acquires a browser for it, renders the page, and replaces your "
            "tool list with that page's own tools. Use it when a page will not "
            "render without one (read_web_page returned no readable content) or "
            "when the goal needs to act on the page (click / type / submit)."
        )
        return descriptor
    return None


def _render_evidence_value(value: Any) -> str | None:
    """Deterministic textual rendering of one recognized-evidence value.

    Lists/dicts are serialized with sorted keys so the SAME evidence always
    renders to the SAME string (no dict-ordering non-determinism). Empty
    containers, ``None`` and booleans carry no answer text and return None.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, dict)):
        if not value:
            return None
        try:
            return json.dumps(value, sort_keys=True)
        except (TypeError, ValueError):
            return str(value)
    return None


def _evidence_payload_text(payload: Any) -> str | None:
    """Best-effort deterministic answer text from one step's result payload,
    using ONLY the fields ``TraceVerifier._evidence_for_entry`` counts as
    deterministic evidence: extract_content ``content``, api_call/mcp_call
    response bodies, and semantic_extract/static_data_query
    ``extracted_data``/``data``/``matches``/``value``. Returns None when the
    payload carries none of them (e.g. a query that matched nothing)."""
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload.strip() or None
    if not isinstance(payload, dict):
        return None
    # 1. extract_content-style textual content.
    for key in ("content", "text", "markdown"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    # 2. api_call / mcp_call response body (string or JSON-serializable).
    for key in ("body", "json", "mcp_response", "response"):
        rendered = _render_evidence_value(payload.get(key))
        if rendered:
            return rendered
    # 3. semantic_extract / static_data_query structured evidence.
    for key in ("extracted_data", "data", "matches", "value"):
        rendered = _render_evidence_value(payload.get(key))
        if rendered:
            return rendered
    # 4. evaluate_js computed value (returned under 'result'): a genuine
    # count/string/number IS deterministic evidence, matching
    # TraceVerifier._evidence_for_entry's evaluate_js branch. A navigation/
    # side-effect JS returns undefined/null, which is not. (P1.2)
    js_value = payload.get("result")
    if js_value is not None and not isinstance(js_value, bool) and str(js_value).strip().lower() not in (
        "undefined", "null", "nan", "",
    ):
        rendered = _render_evidence_value(js_value)
        if rendered:
            return rendered
    return None


def _derive_answer_from_evidence(history: list[dict[str, Any]]) -> str | None:
    """Deterministically derive a final answer from the evidence already
    collected in *history*.

    Scans ``history`` backward for the last successful step (``status`` is not
    ``"failed"`` and ``success`` is not ``False``) whose recorded result
    (``output`` preferred, else ``result``) carries verifier-recognized
    content, and returns that content as text. Because the recognized fields
    mirror ``TraceVerifier._evidence_for_entry`` -- and ``call_tool`` stores
    the SAME trace result under the history entry's ``output`` -- a step that
    genuinely verified always yields a non-empty answer here, while a run with
    no deterministic evidence yields None (preserving the honest
    null-answer / policy_reported_done_unverified path). The result is a pure
    function of the collected evidence: same evidence -> same answer, killing
    the LLM-non-determinism flakiness. Imports nothing heavy (JSON only), so
    the structured path stays lazy."""
    def _scan(entries: list[dict[str, Any]]) -> str | None:
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            if entry.get("status") == "failed" or entry.get("success") is False:
                continue
            payload = entry.get("output")
            if payload is None:
                payload = entry.get("result")
            if payload is None:
                # A result whose evidence sits at the ENTRY's top level (e.g. the
                # read_web_page dispatch returns {content, url, ...} directly, not
                # wrapped under "result"). Fall back to the entry itself so its
                # content/data is still recognized.
                payload = entry
            text = _evidence_payload_text(payload)
            if text:
                return text
        return None

    # WHAT THE RUN RETRIEVED BEATS THE PAGE IT ENDED ON. `_capture_completion_evidence`
    # appends a whole-page dump LAST, marked success, so this backward scan returned
    # the chrome of the final page instead of the value the run actually fetched --
    # then `_guard_run_answer` recognised the dump and blanked it, and the run served
    # nothing while holding the answer. MEASURED: with a retrieved "population of
    # France is 68.4 million" one entry earlier, this returned "Skip to main content
    # Home About Contact...".
    #
    # A PREFERENCE, NOT AN EXCLUSION. For a pure action goal the produced page IS the
    # evidence -- "Order confirmed, reference A-4417" is a legitimate answer, and the
    # completion capture exists precisely so a finished checkout carries proof. So
    # real retrieved evidence wins when it exists, and the readback still answers when
    # it is all there is. Grounding is untouched either way: `_grounding_bounce_reason`
    # reads `history` directly, so the readback keeps grounding the run.
    return _scan([e for e in history if not (isinstance(e, dict) and e.get("readback"))]) or _scan(
        history
    )


# Unambiguous markers that a goal requires cross-referencing MULTIPLE sources
# (so the single-source answer derivation is not enough). Kept conservative --
# every marker below explicitly names plurality/comparison, so a normal
# single-page read goal never trips it.
_MULTISOURCE_MARKERS = (
    "cross-reference", "cross reference", "two sources", "both sources",
    "each source", "cite where each", "both facts", "compare ",
)


def _goal_is_multisource(goal: str) -> bool:
    """True when the goal needs MORE THAN ONE source -- an unambiguous
    cross-reference marker, two+ distinct named sources (literal URLs and/or a
    canonical named source such as a Wikipedia article), or the resolver's own
    verdict that the goal wants several destinations.

    That last clause exists because three separate keyword lists were answering
    this one question and disagreeing. Live, for "the latest stable versions of
    Python, Node.js and Go ... get each one from that project's own website":

        parse_goal(goal).wants_multi_destination  True   <- the resolver knew
        _goal_is_multisource(goal)                False  <- the sweep asked this
        _COMPARE_GOAL_RE.search(goal)             False  <- ...and this

    The destinations were resolved and never read: one source, two UNKNOWNs.
    Widening any one list leaves the other consumers blind to the phrasings it
    just learned, so the resolver's answer is reused here rather than copied
    into a fourth vocabulary.
    """
    if not isinstance(goal, str) or not goal.strip():
        return False
    low = goal.lower()
    if any(marker in low for marker in _MULTISOURCE_MARKERS):
        return True
    n_sources = len(re.findall(r"https?://\S+", goal)) + len(_named_source_urls(goal))
    if n_sources >= 2:
        return True
    # Lazy import: orchestrator is imported by sdk at module load and
    # target_resolver must never be pulled into that chain (see its docstring).
    try:
        from .target_resolver import parse_goal

        return bool(parse_goal(goal).wants_multi_destination)
    except Exception:  # noqa: BLE001 - a parse failure must not break the loop
        return False


def _focus_text_on_goal(text: str, goal: str, *, limit: int = 1500) -> str:
    """Return the lines of *text* most relevant to *goal* (token overlap), in
    reading order, bounded to *limit* chars. A fact can sit deep in a long
    source (e.g. python.org's version number is well past the page header), so a
    plain head bound would truncate it away; focusing keeps the answer-bearing
    lines. Falls back to the head when the goal has no usable tokens or nothing
    matched."""
    if not text:
        return ""
    # Shared IDF ranking + typed value-line retention (hydra_aci.text_scoring):
    # a goal token on a large fraction of lines carries ~0 weight, so a generic
    # token (e.g. "python" on python.org) cannot crowd the one distinctive answer
    # line out of the top-N cut (the C6 raw-count failure).
    tokens = tokenize_goal(goal)
    if not tokens:
        return text[:limit]
    lines = split_lines(text)
    scored = rank_lines(lines, tokens)
    if not scored:
        return text[:limit]
    kept = scored[:20]
    kept_idx = {row[1] for row in kept}
    # Value-aware retention: keep a value-shaped answer line VERBATIM even if the
    # top-N cut dropped it. Prefer a TYPED match (version/price/date/count the
    # goal implies, found anywhere -- even with zero token overlap); else, for any
    # value-seeking goal, the best token-matched multi-digit line.
    # One retained line PER implied type: a cross-reference goal ("the version AND
    # the first-release year") needs both, and the singular form could only ever
    # keep the highest-priority type's match (live C6: the version line won and 1991
    # was always dropped, even though the read had genuinely retrieved it).
    retains = [r for r in retain_value_lines(lines, goal) if r[0] not in kept_idx]
    if not retains and goal_seeks_a_value(goal):
        numeric = next((row for row in scored if re.search(r"\d{2,}", row[2])), None)
        if numeric is not None and numeric[1] not in kept_idx:
            retains = [(numeric[1], numeric[2])]
    if retains:
        kept = kept[: max(0, 20 - len(retains))] + [
            (0.0, idx, line) for idx, line in retains
        ]
    top = sorted(kept, key=lambda row: row[1])  # restore reading order
    focused = "\n".join(ln for _, _, ln in top).strip()
    # FOCUS, THEN PAD WITH THE LEAD. Twenty kept lines is a line cap wearing a
    # character budget's clothes: MEASURED 2026-09-02 on a 129,278-char page
    # served from the archive, a 12,000-char window handed synthesis 1,295
    # chars, and the model rightly said the evidence did not answer "the names
    # of the first three items" -- generic words overlap almost nothing, and the
    # first three items are the page's LEAD, which focusing never keeps. The
    # focused lines stay (the deep fact survives); the rest of the budget is
    # filled with the page's opening lines in reading order.
    if len(focused) < limit and len(text) > len(focused):
        kept_indices = {idx for _, idx, _ in top}
        used = len(focused)
        padded: list[tuple[int, str]] = [(idx, ln) for _, idx, ln in top]
        for idx, line in enumerate(lines):
            if idx in kept_indices:
                continue
            if used + len(line) + 1 > limit:
                break
            padded.append((idx, line))
            used += len(line) + 1
        if len(padded) > len(top):
            focused = "\n".join(ln for _, ln in sorted(padded, key=lambda row: row[0])).strip()
    return focused[:limit] or text[:limit]


def _fit_evidence_window(parts: list[str], *, limit: int) -> str:
    """Fit ordered evidence parts into *limit* with fair quota redistribution."""
    nonempty = [part for part in parts if part]
    if not nonempty or limit <= 0:
        return ""
    separator = "\n\n"
    content_budget = max(0, limit - len(separator) * (len(nonempty) - 1))
    allocations = [0] * len(nonempty)
    active = set(range(len(nonempty)))
    remaining = content_budget
    while active and remaining > 0:
        share = max(1, remaining // len(active))
        progressed = False
        for index in tuple(active):
            available = len(nonempty[index]) - allocations[index]
            take = min(available, share, remaining)
            allocations[index] += take
            remaining -= take
            progressed = progressed or take > 0
            if allocations[index] >= len(nonempty[index]):
                active.remove(index)
            if remaining <= 0:
                break
        if not progressed:
            break
    return separator.join(
        part[:allocation]
        for part, allocation in zip(nonempty, allocations, strict=True)
        if allocation > 0
    )[:limit]


def _answered_sub_runs(destinations: list[str], outcomes: list[Any]) -> list[tuple[str, str]]:
    """The (url, answer) pairs of the sub-runs that actually ANSWERED.

    An answered sub-run is one that finished (not failed/blocked) with a stated
    answer that is neither a page dump nor the run's own failure restated. Those
    answers are the merge's evidence of first resort (see `_merge_sub_runs`)."""
    answered: list[tuple[str, str]] = []
    for url, outcome in zip(destinations, outcomes, strict=True):
        if not isinstance(outcome, dict):
            continue
        if str(outcome.get("status") or "") in {"failed", "blocked"}:
            continue
        text = outcome.get("answer")
        if not isinstance(text, str) or not text.strip():
            continue
        if _is_dump_answer(text) or _is_failure_narrative(text, outcome):
            continue
        answered.append((str(url), text.strip()))
    return answered


def _out_of_time(wall_deadline: float | None, *, floor_s: float = 1.0) -> bool:
    """True when less than *floor_s* of the run's absolute wall deadline is left.

    `wall_deadline` is `time.monotonic() + budget`, shared by every sub-run of a
    fan-out. MEASURED 2026-09-02: OB07's fan-out overran a 420 s budget to 474-521 s
    and OB08's recovery chain ran a suite's whole 520 s at 0 steps -- the deadline
    existed and no boundary asked it. A recovery rung that starts with no time
    left cannot finish with any."""
    if wall_deadline is None:
        return False
    return (wall_deadline - time.monotonic()) < floor_s


def _bounded_by_deadline(timeout_s: float, wall_deadline: float | None, *, floor_s: float = 1.0) -> float:
    """*timeout_s*, but never more than the wall deadline has left (at least *floor_s*)."""
    if wall_deadline is None:
        return timeout_s
    return max(floor_s, min(timeout_s, wall_deadline - time.monotonic()))


def _derive_multisource_answer(
    goal: str, history: list[dict[str, Any]]
) -> str | None:
    """Derive a grounded answer that COMBINES the evidence from each distinct
    source read this run, for a cross-reference goal.

    ``_derive_answer_from_evidence`` returns only the last single successful
    step's content, so a multi-source goal ("state BOTH facts and cite where
    each came from") could never yield an answer containing every fetched fact
    even when all of them are in ``history``. This walks the successful reads,
    keeps the last evidence text per DISTINCT source (keyed by read URL, else
    the tool name), and joins them with attribution. Grounded by construction
    (every fact is copied verbatim from a real read) and bounded. Returns None
    unless the goal is genuinely multi-source AND at least two distinct sources
    were actually read -- otherwise the caller falls back to the single-source
    derivation, so single-page goals are unaffected."""
    if not _goal_is_multisource(goal):
        return None
    per_source: "dict[str, str]" = {}
    for entry in history:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "failed" or entry.get("success") is False:
            continue
        payload = entry.get("output")
        if payload is None:
            payload = entry.get("result")
        if payload is None:
            payload = entry  # top-level content/data (read_web_page dispatch)
        text = _evidence_payload_text(payload)
        if not text or not text.strip():
            continue
        args = entry.get("args") or entry.get("arguments") or {}
        url = args.get("url") if isinstance(args, dict) else None
        source_key = str(url) if url else str(entry.get("tool") or "source")
        # keep the LAST successful evidence per source (freshest read)
        per_source[source_key] = text.strip()
    if len(per_source) < 2:
        return None
    parts = []
    for source_key, text in per_source.items():
        label = source_key if source_key.startswith("http") else f"the {source_key} result"
        # Focus each source on the goal so a fact deep in a long page (a version
        # number past the header, a release year in an infobox) survives the
        # per-source bound instead of being truncated to the head.
        parts.append(f"From {label}: {_focus_text_on_goal(text, goal)}")
    # Fair per-source redistribution of the SAME 6000-char total cap, reusing
    # the fit-to-budget helper _synthesize_answer_from_evidence already applies
    # to its own evidence list. A flat join-then-slice kept sources in insertion
    # order and dropped whichever ones did not fit once (per-source limit) x
    # (source count) exceeded the cap -- losing whole sources from the tail
    # instead of giving every source a fair, shrunk share.
    combined = _fit_evidence_window(parts, limit=6000).strip()
    return combined or None


# The grounding stopword list is the canonical one in hydra_aci.text_scoring,
# imported at module scope as _GROUNDING_STOPWORDS (used by the non-numeric
# grounding check below and by the shared tokenizer).


def _to_number(raw: str) -> float | None:
    """Parse an answer token like "1,234.5" into a float, else None."""
    try:
        return float(raw.replace(",", ""))
    except (TypeError, ValueError):
        return None


#: Relative tolerance when checking a shown derivation. Answers round ("18.87"
#: for 18.869..."), so an exact match would reject correct arithmetic; a tight
#: band still refuses a number that merely sits near a plausible result.
_DERIVATION_TOLERANCE = 0.005


#: `41.6 x 0.45359237 = 18.87`, `23 + 7 = 30`, `100/4 = 25`. The operator set
#: covers what a synthesis answer actually writes, including the ASCII and
#: typographic multiplication signs a model mixes freely.
_SHOWN_CALC_RE = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*([x*×+\-/÷])\s*(\d[\d,]*(?:\.\d+)?)\s*=\s*(\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)


def _shown_calculation_terms(answer: str, grounded: list[str]) -> set[str]:
    """Numbers made legitimate by a CHECKED calculation written in the answer.

    A unit conversion needs a constant that appears on no page -- 0.45359237 for
    pounds to kilograms -- and the anti-fabrication rule rejects any >=2-digit
    number absent from the retrieved evidence. That produced a catch-22 measured
    live on R08: omitting the factor left the result underivable from any
    grounded pair, and showing it (which the synthesis prompt demands) added a
    second ungrounded number that failed the same check. Either way a correct
    answer was discarded and the run dumped the page instead.

    The guarantee is kept by VERIFYING rather than trusting. Each `A op B = C`
    written in the answer is evaluated; if the arithmetic actually holds AND at
    least one of its terms is already grounded in the retrieved evidence, that
    expression's terms are accepted. A recalled figure has no such identity, a
    wrong sum fails the evaluation, and an expression whose terms are all
    invented anchors to nothing and is refused.
    """
    ops = {
        "x": lambda a, b: a * b, "*": lambda a, b: a * b, "×": lambda a, b: a * b,
        "+": lambda a, b: a + b, "-": lambda a, b: a - b,
        "/": lambda a, b: a / b if b else None, "÷": lambda a, b: a / b if b else None,
    }
    grounded_values = {
        v for v in (_to_number(g) for g in grounded) if v is not None
    }
    accepted: set[str] = set()
    for left_s, op, right_s, result_s in _SHOWN_CALC_RE.findall(str(answer or "")):
        left, right, stated = (
            _to_number(left_s), _to_number(right_s), _to_number(result_s)
        )
        if left is None or right is None or stated is None:
            continue
        computed = ops[op.lower()](left, right)
        if computed is None:
            continue
        scale = max(abs(stated), abs(computed), 1e-9)
        if abs(computed - stated) / scale > _DERIVATION_TOLERANCE:
            continue  # the identity does not hold -- not a calculation, a claim
        if not any(
            abs(term - g) / max(abs(g), 1e-9) <= _DERIVATION_TOLERANCE
            for term in (left, right)
            for g in grounded_values
        ):
            continue  # anchored to nothing
        accepted.update({left_s, right_s, result_s})
    return accepted


def _derives_from(value: str, grounded: list[str]) -> bool:
    """True when *value* follows arithmetically from two grounded numbers.

    Checks the four operations against every ordered pair of numbers that the
    answer itself quoted AND that appear in the retrieved evidence. This is what
    lets an answer state a computed result -- a converted weight, a total, a
    difference, a per-unit price -- without weakening the anti-fabrication rule:
    an invented figure has no such derivation and is still rejected.
    """
    target = _to_number(value)
    if target is None:
        return False
    numbers = [n for n in (_to_number(g) for g in grounded) if n is not None]
    for left in numbers:
        for right in numbers:
            for result in (
                left * right,
                left + right,
                left - right,
                (left / right) if right else None,
            ):
                if result is None:
                    continue
                scale = max(abs(target), abs(result), 1e-9)
                if abs(result - target) / scale <= _DERIVATION_TOLERANCE:
                    return True
    return False


#: Capitalised words that name NOTHING -- sentence openers, connectives,
#: quantifiers, months and weekdays. Without this the named-entity veto in
#: `_answer_grounded_in_evidence` would read "However" and "According" as
#: fabricated companies and reject essentially every answer that begins with a
#: capital letter.
#:
#: This is a SEPARATE list from `text_scoring.GROUNDING_STOPWORDS` on purpose,
#: and both are consulted. That one is the shared tokenizer vocabulary used in
#: several places; widening it to carry entity-check concerns would change
#: ranking and key-term extraction too. Blast radius of a new local constant: one
#: function.
_NON_ENTITY_CAPITALS = frozenset({
    # openers and connectives
    "however", "according", "although", "though", "also", "while", "after",
    "before", "since", "because", "therefore", "thus", "moreover", "furthermore",
    "additionally", "finally", "first", "second", "third", "next", "note",
    "overall", "given", "unfortunately", "unable", "cannot", "would", "should",
    # quantifiers and determiners
    "both", "some", "several", "many", "most", "each", "every", "another",
    "other", "only", "none", "such", "same", "more", "less", "least", "best",
    "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    # prepositions that open clauses
    "without", "within", "between", "among", "during", "through", "across",
    "against", "beyond", "besides", "despite", "toward", "towards",
    # months and weekdays -- capitalised, and an answer may legitimately
    # reformat a retrieved ISO date into them
    "january", "february", "march", "april", "june", "july", "august",
    "september", "october", "november", "december",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
})


def _answer_grounded_in_evidence(
    answer: str, history: list[dict[str, Any]], goal: str = ""
) -> bool:
    """Anti-fabrication: return False when *answer* asserts a distinctive number
    (version/count/year/price -- a run of >=2 digits like 3.14, 9465, 1991) that
    does NOT appear anywhere in the run's RETRIEVED evidence text.

    A read/reason answer that states such a number absent from what the run
    actually retrieved is a model-knowledge FABRICATION, not a grounded answer
    (e.g. the LLM policy emitting "Python 3.13" while the structured query
    returned no version -- and the true page said 3.14.6). Answers with no
    multi-digit anchor are NOT rejected (nothing checkable); a grounded answer
    (its number present in retrieved evidence, e.g. C1's 9465 from the API body)
    passes unchanged. Pure function of the collected evidence; JSON only."""
    if not isinstance(answer, str) or not answer.strip():
        return False
    # Build the retrieved-evidence text ONCE, shared by both the numeric check
    # and the non-numeric token-overlap check below.
    evidence_parts: list[str] = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "failed" or entry.get("success") is False:
            continue
        text = _evidence_payload_text(_entry_evidence_payload(entry))
        if text:
            evidence_parts.append(text.lower())
    evidence = " ".join(evidence_parts)
    # A number the USER stated in the goal ("my suitcase weighs 41.6 pounds",
    # "the limit is 23 kg") is not something the model invented, and answers
    # legitimately restate it or compute with it. Treating it as ungrounded
    # rejected correct answers to any question that supplies its own inputs.
    # Numeric grounding only -- the goal is deliberately NOT added to `evidence`
    # itself, so the non-numeric overlap check below cannot start accepting an
    # answer merely for echoing the question's words.
    numeric_evidence = evidence
    if isinstance(goal, str) and goal.strip():
        numeric_evidence = f"{evidence} {goal.lower()}"

    nums = [
        n for n in re.findall(r"\d[\d.,]*\d", answer)
        if len(re.sub(r"\D", "", n)) >= 2
    ]
    if nums:
        if not evidence:
            return False  # a numeric claim with zero retrieved evidence is ungrounded
        # Grounded only if EVERY distinctive number in the answer is present in
        # what was retrieved (compare digits-only so "3.14" matches "3.14.6").
        evidence_digits = re.sub(r"\D", "", numeric_evidence)

        def _is_in_evidence(raw: str) -> bool:
            return (
                raw.lower() in numeric_evidence
                or re.sub(r"\D", "", raw) in evidence_digits
            )

        grounded = [n for n in nums if _is_in_evidence(n)]
        # Terms of a calculation the answer SHOWS and that actually checks out.
        # Without this a unit conversion is unanswerable in both directions --
        # see `_shown_calculation_terms`.
        shown = _shown_calculation_terms(answer, grounded)
        for n in nums:
            if _is_in_evidence(n) or n in shown:
                continue
            # Some answers have to be COMPUTED: a unit conversion, a total, a
            # difference, a per-unit price. That value is on no page, so
            # requiring it verbatim made every such question unanswerable --
            # live, "41.6 lb x 0.45359237 = 18.87 kg" was rejected as a
            # fabrication and the run fell back to dumping the page it read.
            #
            # The anti-fabrication guarantee is kept intact by requiring the
            # answer to SHOW its work: the number is accepted only when it
            # follows arithmetically from other numbers in the same answer that
            # ARE present in the retrieved evidence. A figure recalled from model
            # knowledge derives from nothing and still fails.
            if not _derives_from(n, grounded):
                return False
        return True

    # D5 fix -- non-numeric answer: the prior version returned True
    # UNCONDITIONALLY here, so an LLM-hallucinated name/fact/category/yes-no was
    # stamped grounded with zero check. Require SOME evidence-overlap: at least
    # one SIGNIFICANT answer token (>=4 chars, not a stopword) must appear in the
    # retrieved evidence. Deliberately lenient to avoid false rejections -- a
    # short/yes-no answer (no significant token) is not checkable and is NOT
    # rejected; any single overlapping token grounds a paraphrase; only a
    # substantive answer whose EVERY significant token is absent from non-empty
    # retrieved evidence is rejected as a fabrication.
    answer_tokens = [
        t for t in re.findall(r"[a-z][a-z0-9]{3,}", answer.lower())
        if t not in _GROUNDING_STOPWORDS
    ]
    if not answer_tokens:
        return True  # nothing checkable (yes/no/short) -> do not reject
    if not evidence:
        return False  # a substantive answer with zero retrieved evidence is ungrounded
    # THE NAMED-ENTITY VETO, and it is the SAME rule the numeric branch above
    # already applies -- every distinctive number must have been retrieved (or
    # supplied by the user), not merely one of them.
    #
    # Prose asked only for ANY overlapping token, and that is how a fabrication
    # phrased in the page's own vocabulary got through TWICE on the live board:
    #
    #     answer  "Accenture in India is a leading IT services company..."
    #     tokens   accenture=ABSENT  india/leading/services/headquartered=present
    #
    # Four ordinary words carried a company that appeared in no tool output. The
    # any-token rule is deliberately lenient so paraphrases survive, and that
    # leniency is KEPT -- it still decides ordinary prose below. But a proper
    # noun is the one part of prose that does not paraphrase: if the page says
    # "Infosys", a correct answer says "Infosys". So a capitalised token absent
    # from everything retrieved is a claim about the world that nothing read
    # supports, and it vetoes.
    #
    # ⚠ The generic set below is what stops this rejecting every answer that
    # starts with a capital letter. Sentence openers, connectives, months and
    # weekdays are capitalised without naming anything -- and a month matters
    # for a second reason: an answer may legitimately reformat a retrieved
    # "2024-03-15" as "March 15", which the numeric branch already grounds.
    for raw in re.findall(r"\b[A-Za-z][A-Za-z0-9]{3,}\b", answer):
        if raw.islower():
            continue  # ordinary prose -- the any-token rule owns it
        low = raw.lower()
        if low in _GROUNDING_STOPWORDS or low in _NON_ENTITY_CAPITALS:
            continue
        # `numeric_evidence` is the retrieved text PLUS the goal, and it is
        # reused deliberately: a name the USER put in the goal was not invented
        # by the model, exactly as a number the user supplied was not.
        if low not in numeric_evidence:
            return False
    return any(t in evidence for t in answer_tokens)


def _any_tool_executed(history: list[dict[str, Any]]) -> bool:
    """True if the run has SUCCESSFULLY executed at least one real (non-``done``)
    tool. Synthetic bounce entries (tool=="done", status=="failed") don't count.
    Used to tell a premature stop (finished without trying) from an honest
    couldn't-find-it (already read, came up empty)."""
    return any(
        isinstance(h, dict)
        and h.get("success") is not False
        and h.get("status") != "failed"
        and h.get("tool") not in (None, "", "done")
        # HYDRA'S OWN READBACK IS NOT WORK HYDRA DID. `_capture_completion_evidence`
        # appends a success-shaped `extract_page_content` entry at every completion
        # exit, which satisfied all three tests above -- so a run that executed
        # NOTHING counted one step. Keyed on the flag the capture stamps, never on
        # the tool NAME: the driver may legitimately call `extract_page_content`
        # itself, and that read is real work.
        and not h.get("readback")
        for h in history
    )


def _any_evidence_retrieved(history: list[dict[str, Any]]) -> bool:
    """True if some successful step returned SUBSTANTIVE content (not just a
    status line).

    Distinguishes "a read ran and found nothing" -- an honest couldn't-find-it --
    from "a read ran and returned the content, and the run stopped anyway", which
    is a premature stop. Reuses ``_evidence_payload_text``, which already extracts
    only the fields TraceVerifier counts as deterministic evidence and returns
    None for a payload carrying none of them ("e.g. a query that matched
    nothing"), so there is exactly ONE notion of "found something" in the loop.
    """
    for entry in history:
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "failed" or entry.get("success") is False:
            continue
        if entry.get("tool") in (None, "", "done"):
            continue
        payload = entry.get("output")
        if payload is None:
            payload = entry.get("result")
        text = _evidence_payload_text(payload)
        if text and text.strip():
            return True
    return False


# An explicitly NUMBERED sub-step list in the goal, e.g. "(1) open X, (2) ...".
_ENUMERATED_STEP_PATTERN = re.compile(r"\(\s*(\d{1,2})\s*\)")


def _enumerated_subgoal_count(goal: str) -> int:
    """How many numbered sub-steps the goal explicitly lists, or 0 if it is not a
    numbered list at all.

    Requires a CONTIGUOUS run starting at 1 with at least 3 entries, so a stray
    parenthesised number in prose ("flatMap() returns (3) items") is never
    mistaken for a step list. Conservative by construction: when in doubt this
    returns 0 and the coverage gate below stays silent.
    """
    if not isinstance(goal, str) or not goal:
        return 0
    numbers = {int(m.group(1)) for m in _ENUMERATED_STEP_PATTERN.finditer(goal)}
    if len(numbers) < 3:
        return 0
    ordered = sorted(numbers)
    if ordered != list(range(1, len(ordered) + 1)):
        return 0
    return len(ordered)


def _executed_tool_step_count(history: list[dict[str, Any]]) -> int:
    """Count of SUCCESSFUL real (non-``done``) tool steps -- same definition as
    _any_tool_executed, but counting rather than testing existence."""
    return sum(
        1
        for h in history
        if isinstance(h, dict)
        and h.get("success") is not False
        and h.get("status") != "failed"
        and h.get("tool") not in (None, "", "done")
        # Same exclusion as `_any_tool_executed`, for the same reason: this count
        # gates `succeeded` at :7727, and the comment there warns that counting a
        # non-executing run reports "completed with steps=0 -- a false success".
        # The readback made exactly that reachable.
        and not h.get("readback")
    )


def _undercoverage_reason(goal: str, history: list[dict[str, Any]]) -> str | None:
    """Corrective note when a goal that lists N numbered steps is being answered
    after far fewer than N actions.

    Live C19: an (1)..(11) traversal goal answered after 5 tool steps with a page
    fragment. The answer WAS grounded (genuinely retrieved text), so the grounding
    check accepted it -- nothing verified the enumerated work had been done. The
    doctrine says "do not stop early on a MULTI-STEP goal" but that is advisory,
    and the model ignored it; this is the deterministic version, bounded by the
    same _MAX_GROUNDING_BOUNCES budget so it can cost at most a step or two.
    """
    required = _enumerated_subgoal_count(goal)
    if required < 3:
        return None
    executed = _executed_tool_step_count(history)
    if executed >= required:
        return None
    return (
        f"The goal lists {required} numbered steps but you have only completed "
        f"{executed} action(s) so far, so most of them have not been carried out. "
        f"Do NOT answer yet -- continue with step {executed + 1} and work through "
        "the remaining steps, recording each value the goal asks for as you reach it."
    )


def _verified_answer_is_certifiable(goal: str, history: list[dict[str, Any]]) -> bool:
    """False when a value-seeking goal's PRESENT answer is not grounded in what
    the run actually retrieved.

    `TraceVerifier.verify(trace)` never receives the answer (verifier.py:212-250):
    it walks the trace and returns `passed=True, "deterministic evidence found"`
    as soon as ANY entry yields an evidence name. So `verification.passed` means
    "the trace ran cleanly and some step produced evidence" -- it cannot mean
    "the answer is right" -- and `_map_legacy_status` promotes exactly that to
    RunStatus.VERIFIED, the headline capability claim.

    MEASURED LIVE, four runs of one goal ("which PEP is titled 'Adding Android as
    a supported platform'?") against https://example.com/:

        answer='3.13'  passed=True   evidence=['semantic_extract.extracted_data']
        answer='738'   passed=False
        answer='738'   passed=False

    738 is right; 3.13 is a Python version. THE WRONG ANSWER WAS THE ONE STAMPED
    VERIFIED, on the strength of an extraction step having returned something.

    `_answer_grounded_in_evidence` is the named owner and is ALREADY consulted
    in-loop by `_grounding_bounce_reason` for this exact shape. But that is a
    STEER -- it re-prompts, and a driver that repeats itself is eventually
    accepted. Nothing re-checked it when the verdict was written.

    Deliberately narrow, and shaped like the empty-answer demotion it sits beside:
      * an ACTION goal is never consulted -- the verifier recognises non-textual
        evidence (a click's post_action_evidence, a saved screenshot path), and
        gating those on text was already measured as a regression;
      * an EMPTY answer is left alone: it is not an UNGROUNDED one, and the rule
        beside this already owns it.
    """
    if not goal_seeks_a_value(goal):
        return True
    answer = history[-1].get("answer") if history else None
    if not (isinstance(answer, str) and answer.strip()):
        return True
    return _answer_grounded_in_evidence(answer, history, goal)


def _grounding_bounce_reason(
    goal: str, answer: str | None, history: list[dict[str, Any]]
) -> str | None:
    """In-loop completion validator (WS3): return a corrective note if a proposed
    "done" should be bounced back to gather evidence, else None.

    Fires when (a) an answer is PRESENT but not grounded in retrieved evidence (a
    model-knowledge fabrication -- e.g. a version/price/date absent from every
    tool output), or (b) the answer is EMPTY for a value-seeking goal and the run
    either has NOT executed any read yet (a premature stop) or HAS already
    retrieved substantive content (it has the answer in hand and is stopping
    anyway -- live C12). Case (b) deliberately does NOT fire when reads have run
    and all came up empty -- that is an honest couldn't-find-it, and nagging it to
    "go read" is futile thrash. Pure function
    of the collected evidence; the note renders to the model next turn via the
    history entry's ``error`` (llm_policy's ``note:``)."""
    if isinstance(answer, str) and answer.strip():
        if not _answer_grounded_in_evidence(answer, history, goal):
            return (
                "Your answer is not grounded in anything you actually read: a "
                "value it states does not appear in any tool output above. Do NOT "
                "guess -- use a read/fetch tool to get the real value from the "
                "page, then answer with the exact value you read."
            )
        # Grounded, but did the run actually DO the enumerated work? A real
        # retrieved fragment passes the grounding check while still skipping most
        # of a numbered multi-step goal (live C19).
        # (Cross-reference coverage is NOT handled here: the done path already has
        # a multi-source completion gate that redirects to the un-read source --
        # see _first_unread_goal_url's call site in _agent_loop.)
        return _undercoverage_reason(goal, history)
    if goal_seeks_a_value(goal):
        if not _any_tool_executed(history):
            return (
                "The goal asks for a specific value but you are stopping without "
                "having read anything. Use a read/fetch tool to find it on the page, "
                "then answer with the exact value you read."
            )
        # A read HAS run -- but did it come up empty, or did it return the content
        # and the run stop anyway? Only the former is an honest couldn't-find-it.
        # Live C12: `path=items.0.body` returned the top answer's full body, then
        # the run ended with no answer text, so the harness had to grep the needle
        # out of the raw dump (pass_kind dump_grep / answer_kind raw_evidence
        # instead of a genuine synthesized answer). Content in hand and no answer
        # stated is a premature stop, and one the model can fix immediately.
        if _any_evidence_retrieved(history):
            return (
                "You already retrieved the content that answers this, but you are "
                "stopping without stating an answer. Answer the goal's question now "
                "using the exact text or value from the tool output above -- do not "
                "call another tool."
            )
    return None


# Common phrasings that name a Wikipedia article WITHOUT giving its URL. A real
# cross-reference request says "Wikipedia's X article", not the raw wiki URL;
# Wikipedia article titles map 1:1 to en.wikipedia.org/wiki/<Title>, so this is a
# deterministic resolution, not a guess.
_WIKI_TITLE_PATTERNS = (
    re.compile(r"wikipedia'?[’']?s?\s+(.+?)\s+(?:article|page|entry)\b", re.IGNORECASE),
    re.compile(
        r"wikipedia\s+(?:article|page|entry)\s+(?:on|about|for)\s+(?:the\s+)?(.+?)(?:[.,;:]|$)",
        re.IGNORECASE,
    ),
)


def _named_source_urls(goal: str) -> list[str]:
    """Resolve canonical sources NAMED in prose (not given as URLs) to their
    deterministic URLs. A multi-source goal that says "Wikipedia's X article"
    (rather than pasting the URL) must still steer to the right second source --
    the C6 cross-reference case. Deterministic + no I/O; conservative (fires only
    on the explicit named-article phrasings, never on a bare mention)."""
    if not isinstance(goal, str) or "wikipedia" not in goal.lower():
        return []
    for pat in _WIKI_TITLE_PATTERNS:
        m = pat.search(goal)
        if not m:
            continue
        title = m.group(1).strip().strip("'\"“”‘’")
        # A captured "title" that is really a URL is handled as a literal URL
        # elsewhere; an implausibly long capture is a mis-parse -> ignore.
        if not title or "http" in title.lower() or len(title) > 100:
            continue
        slug = re.sub(r"\s+", "_", title)
        return [f"https://en.wikipedia.org/wiki/{slug}"]
    return []


#: How many GOAL-NAMED sources to read before the driver loop. A goal names very
#: few sources in its own words -- the live cross-reference cases name one or two
#: -- and each read still costs a tool step from the same budget the driver
#: spends.
#:
#: _MULTISOURCE_READ_CAP (3) / _COMPARE_READ_CAP (6) / _MIN_DRIVER_TURNS (4) are
#: GONE. They sized the pre-loop read when it also walked the RESOLVED
#: destinations: six reads out of a default max_steps=10 left the driver four
#: turns, and at max_steps<=6 it never ran at all, so a floor had to be reserved
#: for it. Reaching a resolved destination is the fan-out's job now -- each gets
#: a whole run -- so the only thing left to bound is the handful of urls the goal
#: itself names, and one small cap says it.
_NAMED_SOURCE_READ_CAP = 3

_COMPARE_GOAL_RE = re.compile(
    r"\b(compare|cheapest|lowest|best price|across (?:several|multiple|different|at least)"
    r"|more than one (?:site|platform)|each (?:site|platform))\b",
    re.IGNORECASE,
)


def _next_unread_source(
    goal: str, history: list[dict[str, Any]], extra_sources: Any = None
) -> str | None:
    """The next source to read: a goal-NAMED url first, else a resolved alternate.

    Used ONLY by the reactive done-boundary gate, which fires when a driver
    declares victory with a source the user explicitly named still unread.

    It used to also walk the resolver's other destinations, feeding a pre-loop
    sweep. That sweep is gone: it was the sequential version of the fan-out, and
    A4 removed the alternates entirely on the theory that a fan-out sub-run swept
    its SIBLINGS' destinations through here. Measured afterwards, that was wrong:
    `_fan_out` already hands every sub-run `alternate_urls=[]`, so this was never
    the route -- the cross-reading seen live came from the DRIVER choosing those
    urls itself. What the removal DID do was strip the SINGLE-destination path of
    the resolver's other destinations, which are its only recovery runway when a
    primary serves a shell, since the fan-out fires solely for a multi-source
    goal.

    Isolation is therefore preserved by CONSTRUCTION, not by absence: a sub-run
    is handed no alternates, so it still cannot reach a sibling's destination.

    Goal-named urls keep priority: a url the user typed is a stronger signal than
    one discovery guessed.
    """
    named = _first_unread_goal_url(goal, history)
    if named:
        return named
    already: set[str] = set()
    for entry in history or []:
        if not isinstance(entry, dict):
            continue
        args = entry.get("arguments") or entry.get("args") or {}
        if isinstance(args, dict) and args.get("url"):
            already.add(str(args["url"]).rstrip("/"))
    for url in extra_sources or []:
        if isinstance(url, str) and url and url.rstrip("/") not in already:
            return url
    return None


def _first_unread_goal_url(goal: str, history: list[dict[str, Any]]) -> str | None:
    """The first source named in *goal* that has NOT yet been passed to
    read_web_page this run -- either an explicit http(s) URL (trailing
    punctuation trimmed) OR a canonical source named in prose (e.g. "Wikipedia's
    X article", resolved via _named_source_urls).

    Lets the multi-source gate name the EXACT next source to read, so a capable
    driving model does not have to infer which of its tools reads a second source
    -- the deterministic-tool-steering answer to a cross-reference goal (C6:
    'python.org's version AND Wikipedia's Python article's first-release year').
    Pure function; no I/O."""
    if not isinstance(goal, str):
        return None

    def _trim(u: str) -> str:
        u = u.rstrip(".,;'\"")
        # A URL may legitimately END in ')' (e.g. Wikipedia
        # /Python_(programming_language)); only strip trailing ')' that are
        # UNBALANCED (an enclosing paren from the goal text, not the URL's own).
        while u.endswith(")") and u.count(")") > u.count("("):
            u = u[:-1]
        return u

    urls = [_trim(u) for u in re.findall(r"https?://\S+", goal)]
    # Also resolve sources the goal names in prose (no literal URL) -- appended
    # AFTER literal URLs so an explicit URL still wins when both are present.
    urls += _named_source_urls(goal)
    if not urls:
        return None
    read: set[str] = set()
    for h in history:
        if not isinstance(h, dict):
            continue
        args = h.get("arguments") or h.get("args") or {}
        if isinstance(args, dict) and args.get("url"):
            read.add(str(args["url"]).rstrip("/"))
    for u in urls:
        if u.rstrip("/") not in read:
            return u
    return None


# Image-producing actions whose saved .path TraceVerifier._evidence_for_entry
# recognizes as deterministic evidence (verifier.py:330-333). A visual sub-goal
# leaves exactly this kind of evidence -- a captured image with no extractable
# text -- so it is the signal that a visual escalation is warranted.
_IMAGE_EVIDENCE_ACTIONS = frozenset({"screenshot", "pdf"})
_IMAGE_PATH_KEYS = ("path", "file", "screenshot_path", "pdf_path")
_IMAGE_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
}


def _last_image_evidence_path(history: list[dict[str, Any]]) -> str | None:
    """Return the saved local path of the most recent SUCCESSFUL image/
    screenshot evidence in *history*, or None.

    Reuses the exact action names and result keys
    ``TraceVerifier._evidence_for_entry`` recognizes for a screenshot/pdf, so
    this never invents a new evidence contract -- it only locates the image a
    verified step already produced. A pure function of the collected evidence;
    imports nothing heavy."""
    for entry in reversed(history):
        if not isinstance(entry, dict):
            continue
        if entry.get("status") == "failed" or entry.get("success") is False:
            continue
        action = ""
        result: Any = None
        step_trace = entry.get("trace")
        if (
            isinstance(step_trace, list)
            and step_trace
            and isinstance(step_trace[0], dict)
        ):
            action = str(step_trace[0].get("action") or "")
            result = step_trace[0].get("result")
        if action not in _IMAGE_EVIDENCE_ACTIONS:
            continue
        if not isinstance(result, dict):
            candidate = entry.get("output")
            result = candidate if isinstance(candidate, dict) else None
        if not isinstance(result, dict):
            continue
        for key in _IMAGE_PATH_KEYS:
            path = result.get(key)
            if isinstance(path, str) and path.strip():
                return path.strip()
    return None


def archive_state_snapshot(sdk: Any, domain: str) -> dict[str, Any]:
    """Which H8 archive this run is using, and whether it was WARM on entry.

    ITEM 63. Archive warmth is not a detail -- it has been measured flipping a
    benchmark class on its own (board 19 vs board 18: C2 went `dump_grep` ->
    `answered` on warmth alone, with no capability code changed between the two
    boards). Every number this project reports is therefore conditioned on a
    variable that no run result named: `grep -rn "archive_state"` over the whole
    repo returned 0 before this function existed.

    Reuses ``KnowledgeArchive.memory_stats`` -- the existing owner of "does this
    archive already know this domain" (head8_archive.py:2361), which answers over
    site_profiles + execution_traces + the five h8_* memory tables in one
    connection. No second warmth implementation is added here, and nothing is
    written: a snapshot may never perturb the thing it measures.

    CALL IT AT RUN ENTRY, never at exit. A finished run has saved its own domain
    profile (orchestrator.py:9047), so a snapshot taken afterwards reads warm for
    every run that got that far -- tautologically true and worth nothing.

    ``warm`` is a tri-state ON PURPOSE: ``None`` means the archive could not be
    consulted. Reporting an unknown as ``False`` would be exactly the silent
    wrongness this field exists to end.
    """
    state: dict[str, Any] = {
        "db_path": "",
        "domain": domain or "",
        "warm": None,
        "checked": "unavailable",
    }
    archive = getattr(sdk, "archive", None)
    if archive is None:
        return state
    try:
        state["db_path"] = str(
            getattr(archive, "db_path", None)
            or getattr(getattr(sdk, "config", None), "archive_db_path", "")
        )
        tenant_of = getattr(sdk, "_archive_tenant", None)
        tenant = tenant_of() if callable(tenant_of) else "default"
        if domain:
            stats = archive.memory_stats(domain, tenant=tenant)
            state["checked"] = "domain"
        else:
            # A goal-only run has no destination yet -- it is resolved inside
            # the run. Resolving it here would duplicate the resolver AND cost a
            # second discovery, so the honest fallback is archive-wide warmth:
            # a freshly pinned db reports 0 known domains, which is the state
            # every measurement claiming "cold" is claiming.
            stats = archive.memory_stats()
            state["checked"] = "archive"
        state["warm"] = bool(int(stats.get("domains") or 0))
    except Exception as exc:  # noqa: BLE001 - reporting must never break a run
        logger.debug("archive state snapshot unavailable (%s)", type(exc).__name__)
        state["checked"] = "unavailable"
        state["warm"] = None
    return state


def stamp_archive_state(result: Any, state: dict[str, Any]) -> Any:
    """Attach an entry-time :func:`archive_state_snapshot` to a run result.

    Reporting only -- one new key, no existing key touched, no control flow.
    Kept module-level and public so the other paths that mint a run result
    (notably ``sdk._try_replay_fast_path``, which returns without ever entering
    ``orchestrator.run``) can stamp through this same owner rather than growing
    a second vocabulary for the same fact.
    """
    if isinstance(result, dict):
        result["archive_state"] = state
    return result


class HydraOrchestrator:
    """Coordinate discovery, planning, execution, and cleanup once."""

    # Bounded retry budget for `_escalate_dom_registry`: a systemically slow
    # CDP session (page still settling, AXTree read racing page load, ...)
    # deserves more than exactly one recompile attempt per session, but this
    # must stay bounded so a persistently-broken page can't loop forever.
    _MAX_DOM_REGISTRY_ESCALATIONS = 3

    # Largest share of a caller's `wall_budget_seconds` that mount may spend, so
    # a heavy page cannot consume the budget and leave the agent loop no turns.
    # Half: the loop is always guaranteed at least as much time as the mount.
    _MOUNT_BUDGET_SHARE = 0.5

    # In-loop completion validator (WS3): how many times a proposed "done" may be
    # bounced back for more evidence before it is accepted anyway. Small, so a
    # model that genuinely cannot ground the answer still terminates; the
    # post-loop grounding backstop then prevents stamping an ungrounded answer.
    _MAX_GROUNDING_BOUNCES = 2

    # A run of DISTINCT read-class calls on a goal that requires a browser action.
    # The repeated-read guard keys on a per-(tool, args) signature, so N identical
    # reads are caught while a sequence of DIFFERENT read tools trips no counter at
    # all. Live Kimi @ bebfa36: C15 typed both edits correctly then issued
    # evaluate_javascript x6 instead of clicking "Show preview" (ok_browser_steps=0);
    # C24 logged in and added to cart, then wandered into query_semantic_data /
    # extract_page_content instead of finishing checkout.
    #
    # 3 reads, but ONLY while the driver has barely acted. Both numbers come from
    # measuring all 66 saved probe artifacts (max-consecutive-read runs and prior-action
    # counts from `raw_trace`) and comparing how often each candidate rule fires on runs
    # that PASS versus runs that FAIL:
    #     threshold 4, any prior actions      : 10% of passes, 20% of failures  (2.0x)
    #     threshold 3, any prior actions      : 34% of passes, 48% of failures  (1.4x)
    #     threshold 3 AND <=1 prior actions   : 17% of passes, 40% of failures  (2.35x)
    #     threshold 2 AND <=1 prior actions   : 51% of passes, 64% of failures  (1.25x)
    # So the pairing doubles failure coverage (20% -> 40%) for +7pp on passing runs and
    # improves discrimination. A plain threshold of 3 was REJECTED on this same data
    # because it nudges a third of the runs that succeed.
    #
    # The prior-action bound is the part that carries the meaning. C19 and C25 PASS while
    # running 5-7 read-class calls -- but they do it AFTER acting several times, reading to
    # choose the next action. C15's failures read 2-3 times having taken 0 or 1 actions and
    # lose on `ok_browser_steps` (its verifier wants >=2 real actuator steps and refuses
    # evaluate_js). "Still hasn't acted and keeps inspecting" is worth nudging; "acts, then
    # inspects" is not.
    #
    # Earlier history, kept because it is a warning: a keyless C15 failure was once blamed
    # on a threshold-3 nudge and the threshold was raised to 4 on that basis. The
    # attribution was DISPROVEN by disabling the guard (C15 failed identically), so the
    # raise rested on a cost-asymmetry argument, not evidence. This change rests on
    # evidence.
    _MAX_CONSECUTIVE_READS_ON_ACTION_GOAL = 3

    # Fire only while at most this many real action steps have been taken.
    _MAX_PRIOR_ACTIONS_FOR_READ_GUARD = 1
    # Bounded like the grounding bounce: a note the model ignores must not repeat
    # every turn and crowd the prompt.
    _MAX_READ_SUBSTITUTION_NOTES = 2

    # Bounded like every other corrective note: if the driver ignores the
    # actuator redirect twice, let its JS through rather than deadlock the run.
    _MAX_ACTUATOR_REDIRECTS = 2

    # Corrections ask the driver to choose again without executing a web tool.
    # They must not consume max_steps, which is the caller's tool-step budget,
    # but they still need one global ceiling independent of their per-guard caps.
    _MAX_CORRECTIVE_DRIVER_TURNS = 8

    # How many times ONE call may be refused before the loop stops restating
    # itself. A correction that did not change behaviour the first time will not
    # change it the eighth: live, five of fourteen capability scenarios spent
    # eight paid round-trips receiving the SAME sentence verbatim and ended with
    # no answer. The first repeat escalates into a concrete instruction; the
    # second ends the run instead of buying five more copies of it.
    _MAX_IDENTICAL_CORRECTIONS = 3

    # Controls can sit more than one viewport below the current AXTree. Permit
    # three discovery recompiles per action-progress phase, then stop refreshing
    # until an actuator/navigation step advances the page state.
    _MAX_SCROLL_DISCOVERY_REFRESHES = 3

    # Consecutive agent-loop turns that produced NO executed tool before the run
    # is abandoned with a typed reason. A driver can burn the entire wall budget
    # without ever touching the page: the "tool not present in the tools list
    # offered this turn" rejection appends a failed step and continues, with no
    # bound of its own. Observed live on the Kimi board -- C17d spent 26,467
    # prompt / 21,847 completion tokens across its 12 turns and emitted ZERO tool
    # calls before the 300s cut, which the harness then reported as
    # "browser=None, steps=0" (indistinguishable from a mount that never
    # happened). Deliberately generous so it can never pre-empt the 2-bounce
    # grounding budget or a mutation-guard refusal; it only catches a driver that
    # has genuinely stopped making progress.
    _MAX_CONSECUTIVE_NO_EXECUTION = 5

    # WS4a: how many times the driver may invoke recompile_page in one session.
    # Bounded (mirrors _MAX_DOM_REGISTRY_ESCALATIONS) so a model can't spin the
    # rebuild forever; the repeated-read guard additionally blocks IDENTICAL
    # back-to-back recompiles (and resets on a nav-class action).
    _MAX_RECOMPILE_PAGE_CALLS = 3

    #: Ceiling on the completion readback's single page read. It is one
    #: `page.evaluate` -- 50-200ms typically -- so 15s is ~100x headroom and only
    #: a wedged JS context can reach it. Chosen to match `_settle_after_server_work`,
    #: which already spends up to 15.0s per submit, so this is the same order as a
    #: cost the action path already pays. One shot, no retry: a readback that timed
    #: out is a missing observation to report, not a task to attempt again.
    _COMPLETION_READBACK_TIMEOUT_SECONDS = 15.0

    def __init__(self, sdk: HydraSDK) -> None:
        self.sdk = sdk
        # In-process observers of the agent loop (see `add_run_observer`).
        self._run_observers: list[Any] = []

    def add_run_observer(self, observer: Any) -> None:
        """Hear one event at the top of every agent-loop turn and one when it ends.

        Every diagnosis in this project's history was a dig through a FINISHED
        `results.jsonl`; while a run was alive, `executed_tool_steps`,
        `corrective_driver_turns` and the wall deadline were the loop's alone --
        and the corrective-turn budget in particular has never been visible to
        anyone, which is how it came to silently end off-board runs.

        Why a plain callback list and not the kernel's telemetry stream:
        `HydraSessionRuntime.record_event` consumes an events BUDGET and raises
        when it is spent, so a per-turn event there could end a run that was
        otherwise fine. Observers are called synchronously and an observer that
        raises is dropped for that event, never into the loop. The event's
        `trace` and `last_result` are the loop's own objects by reference --
        read them, never mutate them.
        """
        observers = getattr(self, "_run_observers", None)
        if observers is None:
            observers = self._run_observers = []
        if observer not in observers:
            observers.append(observer)

    def remove_run_observer(self, observer: Any) -> None:
        observers = getattr(self, "_run_observers", None) or []
        if observer in observers:
            observers.remove(observer)

    def _notify_run_observers(self, event: dict[str, Any]) -> None:
        """Deliver *event* to every observer; a failing observer costs the loop nothing."""
        for observer in tuple(getattr(self, "_run_observers", None) or ()):
            try:
                observer(event)
            except Exception:  # noqa: BLE001 - an observer bug must never end a run
                logger.debug("run observer %r raised", observer, exc_info=True)

    @staticmethod
    def _loop_turn_event(
        *,
        phase: str,
        session_id: str,
        goal: str,
        steps: int,
        max_steps: int,
        corrective_turns: int,
        max_corrective_turns: int,
        wall_deadline: float | None,
        mounted: dict[str, Any],
        trace: list[dict[str, Any]],
        last_result: dict[str, Any] | None,
        **terminal: Any,
    ) -> dict[str, Any]:
        """The one event shape `add_run_observer` delivers (`phase` is turn|end)."""
        return {
            "event": "agent_loop_turn",
            "phase": phase,
            "session_id": session_id,
            "goal": goal,
            "steps": steps,
            "max_steps": max_steps,
            "corrective_turns": corrective_turns,
            "max_corrective_turns": max_corrective_turns,
            "wall_remaining_s": (
                max(0.0, wall_deadline - time.monotonic())
                if wall_deadline is not None
                else None
            ),
            "browser_launched": bool(mounted.get("browser_launched", False)),
            "trace": trace,
            "last_result": last_result,
            **terminal,
        }

    async def compile(
        self,
        target: str,
        goal: str | None = None,
        credentials: dict[str, str] | None = None,
        mode: str = "stealth",
        cdp_url: str | None = None,
        browserbase_api_key: str | None = None,
        browserbase_project_id: str | None = None,
    ) -> dict[str, Any]:
        mounted = await self.mount(
            target,
            goal=goal or "compile capabilities",
            credentials=credentials,
            probe="off",
            mode=mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            browserbase_project_id=browserbase_project_id,
        )
        session_id = str(mounted["session_id"])
        compiled = {
            **mounted,
            "goal": goal,
            "status": "compiled",
        }
        closed = await self.close(session_id)
        if closed.get("execution_context") is not None:
            compiled["execution_context"] = closed["execution_context"]
        return compiled

    def _mount_timeout(self) -> float:
        """Outer watchdog budget for a whole mount (0 disables)."""
        config = getattr(self.sdk, "config", None)
        try:
            return max(0.0, float(getattr(config, "mount_timeout_seconds", 240.0)))
        except (TypeError, ValueError):
            return 240.0

    async def mount(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Bounded wrapper around the real mount (``_mount_impl``).

        f8b55c9 bounded the camoufox launch and the teardown closes but left an outer
        mount watchdog explicitly deferred ("not built speculatively"). The evidence
        now exists: live board C15 -- a 3-step/194s genuine pass on the baseline --
        hard-timed-out at 598s reporting steps=0, i.e. it never got past mount.

        Neither existing bound reaches that. ``_agent_step_timeout`` wraps only a
        ``call_tool`` await inside the loop, and ``wall_budget_seconds`` is checked
        BETWEEN turns -- a mount that never returns hits neither. Several awaits in the
        launch path are also unbounded individually (``_connect_cdp``,
        ``_configure_tls``, ``add_init_script``), so their internal ceilings can sum
        past any one of them.

        A trip raises ``BrowserNavigationError``, which ``run()`` already classifies
        into a typed blocked result via ``_browser_nav_error_run_result`` -- so callers
        get a typed failure, never a bare hang. Bounding here rather than at each call
        site covers every caller (sdk.mount, run, execute, scrape).
        """
        budget = self._mount_timeout()
        if budget <= 0:
            return await self._mount_impl(*args, **kwargs)
        target_repr = args[0] if args else kwargs.get("target", "<unknown>")
        try:
            return await asyncio.wait_for(
                self._mount_impl(*args, **kwargs), timeout=budget
            )
        except asyncio.TimeoutError:
            from ..action_executor import BrowserNavigationError

            logger.warning(
                "mount watchdog: mount of %s exceeded its %.0fs budget; failing typed "
                "instead of hanging the caller",
                target_repr, budget,
            )
            raise BrowserNavigationError({
                # "failed", NOT "blocked". `_browser_nav_error_status_reason`
                # maps a "blocked" payload to RunStatus.BLOCKED -- the same
                # verdict a genuine POLICY REFUSAL produces (an SSRF denial, an
                # egress block, a challenge waiting on a human). A host that took
                # longer than the budget is none of those.
                #
                # The difference is the whole point of a typed outcome: BLOCKED
                # tells a calling agent "Hydra refused this on policy grounds" --
                # do not retry, a human or a config change is needed. A slow host
                # SHOULD be retried, or reached by another rung, and a caller told
                # BLOCKED will not try. The `fallback_reason` already carried the
                # truth; the status, which is what callers branch on, did not.
                #
                # This docstring's own promise is "callers get a typed FAILURE";
                # `blocked` stays reserved for a refusal, which is why an
                # unrecognised status deliberately falls closed to it.
                "status": "failed",
                "success": False,
                "error": (
                    f"mount of {target_repr} timed out after {budget:.0f}s "
                    "(mount watchdog). Raise HYDRA_MOUNT_TIMEOUT if this host is "
                    "genuinely that slow, or 0 to disable the watchdog."
                ),
                "fallback_reason": "mount_watchdog_timeout",
            }) from None

    async def _mount_impl(
        self,
        target: str,
        goal: str | None = None,
        credentials: dict[str, str] | None = None,
        probe: str = "auto",
        mode: str = "stealth",
        cdp_url: str | None = None,
        browserbase_api_key: str | None = None,
        browserbase_project_id: str | None = None,
        progress_callback: Any = None,
        allow_direct_html: bool = True,
    ) -> dict[str, Any]:
        if probe not in {"off", "auto", "always"}:
            raise ValueError("probe must be one of: off, auto, always")

        async def browser_fallback() -> dict[str, Any]:
            legacy = await self.sdk._mount_legacy(
                target,
                goal=effective_goal,
                credentials=credentials,
                probe=probe,
                mode=mode,
                cdp_url=cdp_url,
                browserbase_api_key=browserbase_api_key,
                browserbase_project_id=browserbase_project_id,
                # Reuse the scout already run below (line ~310) so the browser
                # fallback does not re-probe the same domain for another 18s.
                scout_result=(discovery, cached_profile),
            )
            session_id = str(legacy["session_id"])
            session = self.sdk.kernel.sessions.get(session_id)
            if session is not None:
                # The legacy mount path now rests the runtime at READY itself
                # (sdk._export_dynamic_tools_legacy via _drive_session_to_ready),
                # mirroring _attempt_structured_mount. There is exactly one
                # owner of the browser-path READY transition, so the former
                # post-hoc EXECUTING->READY bump here is dead and removed. Keep
                # the execution-context surface bookkeeping.
                browser_context = session.get("execution_context")
                if browser_context is not None:
                    browser_context.transition("ready")
                    legacy["execution_context"] = browser_context.to_metadata()
            mounted = self._surface(session_id, legacy)
            await self._persist_session(session_id)
            return mounted

        effective_goal = goal or "explore"
        parsed = urllib.parse.urlparse(target)
        domain = parsed.netloc or target
        discovery, cached_profile = await self.sdk._scout(
            target, domain,
            skip_api_probe=not self._scout_worth_attempting(target, effective_goal),
        )
        cached_tools = await self.sdk._check_cache(domain, cached_profile)
        structured_tools = self._structured_tools(
            cached_tools,
            discovery,
            effective_goal,
            target,
        )

        # §2A.1a Layer 2 acquisition precedence -- structured before browser
        # (invariant 13). First the higher tiers A1/A2 the domain-root scout
        # resolved (``structured_tools``). Then -- reached BOTH when the scout
        # found nothing AND when the tools it found do not compile to a usable
        # plan -- the direct browserless fetch of the LITERAL target (tiers
        # A3-D via the one shared fetch ladder). A browser (tiers E-F) is
        # acquired only after every browserless tier fails to yield a usable
        # session. The previous ``if not structured_tools`` gate skipped the
        # direct-fetch rung whenever the domain-root scout coughed up ANY
        # tools (even goal-irrelevant ones that then failed to plan), sending
        # a directly-fetchable target straight to a browser -- the invariant
        # 13 violation this closes.
        # §2A.1a read-goal enrichment. When the ONLY structured tools the
        # domain-root scout compiled are thin embedded app-data
        # (``static_data_query`` -- JSON-LD / inline app state, a schema.org
        # subset that routinely omits the page's own prose answer: the C4
        # "latest version is in the page text, not the JSON-LD" gap), ALSO
        # surface the literal target's full browserless page content (tier-D
        # markdown) alongside them, so the planner can ground the answer in the
        # page prose instead of an app-data payload that lacks it. Gated to the
        # embedded-only case so a real API/spec route (``api_call`` etc.) the
        # scout resolved stays authoritative and un-fetched.
        # ``_direct_structured_fetch`` itself gates on goal-sufficiency (read vs
        # action -> None for an action goal), so an action mount is untouched
        # and no browser is pre-empted. Purely additive: the embedded tool
        # remains; the planner gains the full-page content it was missing.
        # ...but the full-page tool this block ADDS is itself `static_data_query`,
        # so once it lands in the warm cache the next mount of the same target sees
        # "all static_data_query", fires again, re-fetches the SAME url and appends
        # a byte-identical duplicate. Live: 1st mount direct_fetch_data=1, 2nd
        # mount=2 (browser=False both times). Skip when this target is already
        # represented by a direct fetch -- the content is in hand, so there is
        # nothing to enrich. Scoped to THIS url, so a cached direct fetch of some
        # OTHER page still lets a genuinely-unfetched target be enriched.
        if structured_tools and all(
            str((t.get("meta") or {}).get("action") or "") == "static_data_query"
            for t in structured_tools
        ) and not _has_direct_fetch_of(structured_tools, target):
            enrich = await self._a3_direct_fetch_tools(
                target, effective_goal, allow_tier_d_html=allow_direct_html
            )
            if enrich:
                structured_tools = [*structured_tools, *enrich]

        mounted: dict[str, Any] | None = None
        if structured_tools:
            mounted = await self._attempt_structured_mount(
                target,
                effective_goal,
                domain,
                cached_profile,
                structured_tools,
                mode,
                credentials,
                cdp_url,
                browserbase_api_key,
                browserbase_project_id,
                progress_callback,
            )
        if mounted is None:
            direct_tools = await self._a3_direct_fetch_tools(
                target, effective_goal, allow_tier_d_html=allow_direct_html
            )
            if direct_tools:
                mounted = await self._attempt_structured_mount(
                    target,
                    effective_goal,
                    domain,
                    cached_profile,
                    direct_tools,
                    mode,
                    credentials,
                    cdp_url,
                    browserbase_api_key,
                    browserbase_project_id,
                    progress_callback,
                )
        if mounted is None:
            return await browser_fallback()
        return mounted

    async def _attempt_structured_mount(
        self,
        target: str,
        effective_goal: str,
        domain: str,
        cached_profile: Any,
        structured_tools: list[dict[str, Any]],
        mode: str,
        credentials: dict[str, str] | None,
        cdp_url: str | None,
        browserbase_api_key: str | None,
        browserbase_project_id: str | None,
        progress_callback: Any,
    ) -> dict[str, Any] | None:
        """Build one browserless structured session from *structured_tools*.

        Returns the mounted surface dict on success, or ``None`` when the
        compiled tools do not yield a usable ``ExecutionPlan.primary`` -- the
        caller then tries the next §2A.1a acquisition tier, ending at the
        browser fallback. Never launches a browser. Each call is independent:
        it creates its own execution context and kernel session and deletes
        that session on the no-usable-plan path, so a subsequent attempt (e.g.
        the A3-D direct-fetch rung after scout tools failed to plan) starts
        clean. This is the extracted, byte-identical body of the former inline
        structured branch of ``mount()``; only the terminal
        ``browser_fallback()`` call became a ``return None`` so the caller owns
        the escalation decision.
        """
        # Universal "read any URL" tool: a browserless structured mount is
        # filtered to _STRUCTURED_ACTIONS (site capabilities only), which drops
        # the read_web_page helper -- yet that mount most needs it (few tools, may
        # have to read a SECOND source, e.g. multi-source synth). It is a
        # universal capability, not a discovered site tool, so surface it here
        # (after the acquisition tiers), deduped, for every structured mount.
        structured_tools = self._with_universal_read_tool(structured_tools)
        context = HydraExecutionContext(
            session_id=str(uuid.uuid4()),
            target=target,
            goal=effective_goal,
            event_callback=progress_callback,
        )
        context.transition("prepare")
        context.transition("scout")
        session_id = context.session_id
        session = await self.sdk.kernel.create_session(
            session_id,
            target,
            effective_goal,
            mode,
            cdp_url=cdp_url,
            browserbase_api_key=browserbase_api_key,
            # This session may LATER acquire a browser (the navigate promotion
            # below). The engine is fixed at enclave CONSTRUCTION, so it has to
            # be chosen here or the promoted browser silently degrades to plain
            # chromium -- losing the stealth posture exactly when we promote
            # BECAUSE the browserless path was refused. Same single selector
            # `_launch` uses.
            browser_backend=self.sdk._select_browser_backend(
                effective_goal, cdp_url, browserbase_api_key
            ),
        )
        session["execution_context"] = context
        session["browserbase_project_id"] = browserbase_project_id
        session["credential_names"] = self.sdk._load_credentials_into_vault(
            session_id,
            credentials,
            context=context,
        )
        try:
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.DISCOVER)
            context.mark_browser_launched(False)
            context.mark_head("H1", "api_surface_found")
            context.transition("discovering")
            # Seed the registry build from these freshly compiled candidates.
            # ``session["jit_tools"]`` is never written directly -- it is
            # regenerated below (by ``_sync_session_capabilities``) as a pure
            # projection of whatever the registry actually installed.
            session["_registry_seed_tools"] = structured_tools
            self.sdk._hydrate_session_h8_memory(session, domain)
            if cached_profile:
                self.sdk._restore_session_capability_memory(session_id, cached_profile)
            context.mark_head("H4", "tools_compiled")
            if structured_tools:
                self.sdk.archive.vector_store.index_tools(domain, structured_tools)
            # Thread the goal (O4-D6). Without it the admission owner has no
            # relevance signal and every configured upstream server's WHOLE
            # tool catalog joins this session's menu, competing with the page's
            # own controls for the driver's attention.
            await self.sdk._attach_mcp_app_capabilities(session_id, goal=effective_goal)
            self.sdk._sync_session_capabilities(session_id)
            plan = session.get("execution_plan")
            from ..sdk import _goal_requires_browser_action

            if (
                isinstance(plan, ExecutionPlan)
                and plan.primary is None
                and plan.terminal_reason is FallbackReason.GOAL_MISMATCH
                and not _goal_requires_browser_action(effective_goal)
            ):
                registry = session.get("capability_registry")
                if isinstance(registry, CapabilityRegistry):
                    # Lexical relevance is a ranking hint, not evidence that an
                    # acquired structured surface is unusable. If it was the
                    # sole rejection reason, preserve structured-first routing
                    # and rerank the same policy-checked registry without the
                    # relevance floor. All non-relevance gates remain active.
                    plan = plan_execution(
                        registry,
                        effective_goal,
                        allowed_origins=session.get("allowed_origins") or None,
                        relevance_threshold=0.0,
                        mutation_policy=self.sdk.mutation_policy,
                    )
                    session["execution_plan"] = plan
                    session["route_plan"] = (
                        self.sdk._legacy_route_plan_from_execution_plan(
                            registry,
                            session.get("capabilities") or [],
                            plan,
                        )
                    )
            if not isinstance(plan, ExecutionPlan) or plan.primary is None:
                await self.sdk.kernel.delete_session(session_id)
                return None
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
            context.transition("ready")
        except BaseException:
            await self.sdk.kernel.delete_session(session_id)
            raise

        mounted = self._surface(
            session_id,
            {
                "session_id": session_id,
                "target": target,
                "status": "mounted",
                "tools": self._with_browserless_navigate(structured_tools),
                "resources": self.sdk._session_resource_names(session_id),
                "browser_launched": False,
                "execution_context": context.to_metadata(),
            },
        )
        await self._persist_session(session_id)
        return mounted

    async def enter_probe(self, session_id: str) -> LifecycleState:
        """Apply ``LifecycleEvent.PROBE`` so the session enters ``PROBING``.

        This is the Task 8 Wave 0 FSM seam: today nothing calls
        ``LifecycleEvent.PROBE`` directly against a live browser probe pass
        (the only existing path that reaches ``PROBING`` is the legacy
        ``SessionState.INGESTING`` reuse in
        ``hydra_aci.kernel._legacy_transition_events``, which models
        structured-candidate ingestion, not an active browser probe loop).
        The Task 8 Wave 2 owner calls this before iterating
        ``hydra_aci.probe.run_probe_loop`` so the FSM records the session as
        actively probing, then transitions back out via ``READY``,
        ``EXECUTE``, or ``VERIFY`` exactly like every other lifecycle path in
        this orchestrator.

        Args:
            session_id: The mounted session to transition.

        Returns:
            The resulting ``LifecycleState`` (``PROBING`` on success).

        Raises:
            hydra_aci.runtime.fsm.TransitionError: If the session's current
                state does not permit ``PROBE`` (only ``DISCOVERING``,
                ``READY``, and ``CHALLENGE`` do; see ``fsm.py``'s
                ``TRANSITIONS`` table).
        """

        return await self.sdk.kernel.apply_event(session_id, LifecycleEvent.PROBE)

    async def enter_challenge(self, session_id: str) -> LifecycleState:
        """Apply ``LifecycleEvent.CHALLENGE`` so the session enters ``CHALLENGE``.

        This is the Task 9 Wave 0 FSM seam, mirroring :meth:`enter_probe`:
        ``LifecycleState.CHALLENGE`` is already reachable in the transition
        graph (from ``DISCOVERING``, ``READY``, ``PROBING``, ``EXECUTING``,
        and ``VERIFYING`` -- see ``fsm.py``'s ``TRANSITIONS`` table) but
        nothing in production applies ``LifecycleEvent.CHALLENGE`` today: H7's
        ``HitlRouter.detect_challenge``/``resolve_challenge`` run without the
        FSM ever recording that the session is in a challenge state. The
        Task 9 owner who wires H7's challenge-resolution path into the
        runtime calls this before invoking the resolver, then transitions
        back out via ``READY``, ``PROBE``, or ``EXECUTE`` exactly like every
        other lifecycle path in this orchestrator.

        Args:
            session_id: The mounted session to transition.

        Returns:
            The resulting ``LifecycleState`` (``CHALLENGE`` on success).

        Raises:
            hydra_aci.runtime.fsm.TransitionError: If the session's current
                state does not permit ``CHALLENGE`` (see ``fsm.py``'s
                ``TRANSITIONS`` table for the exact set of source states).
        """

        return await self.sdk.kernel.apply_event(session_id, LifecycleEvent.CHALLENGE)

    async def execute(
        self,
        target: str,
        goal: str,
        credentials: dict[str, str] | None = None,
        mode: str = "stealth",
        cdp_url: str | None = None,
        browserbase_api_key: str | None = None,
        browserbase_project_id: str | None = None,
        progress_callback: Any = None,
    ) -> dict[str, Any]:
        try:
            mounted = await self.mount(
                target,
                goal=goal,
                credentials=credentials,
                mode=mode,
                cdp_url=cdp_url,
                browserbase_api_key=browserbase_api_key,
                browserbase_project_id=browserbase_project_id,
                progress_callback=progress_callback,
            )
        except BrowserNavigationError as exc:
            # mount() is outside the deterministic walk's try below and the
            # agent loop's per-call guard, so a browser-mount navigation
            # failure would otherwise crash execute(). Degrade to a typed
            # failed result carrying the ActionExecutor failure shape.
            status, reason, _blocked = self._browser_nav_error_status_reason(exc)
            return {
                "session_id": None,
                "status": status,
                "success": False,
                "browser_launched": True,
                "fallback_reason": reason,
                "error": str(exc),
                "trace": [],
                "results": [],
            }
        except EgressDenied as exc:
            # The same gap `run()` had, at the sibling seam: `EgressDenied` is a
            # plain `RuntimeError`, so the clause above never matched it and it
            # crashed execute() outright. Same typed vocabulary, same reason
            # `browser_launched` is False here -- an in-browser denial is
            # already a BrowserNavigationError by the time it reaches a seam.
            logger.warning(
                "execute: egress policy denied %s (%s) during mount of %s; "
                "failing closed to a typed blocked/policy_denied result",
                exc.decision.url or "<url>", exc.decision.reason.value, target,
            )
            return {
                "session_id": None,
                "browser_launched": False,
                "trace": [],
                "results": [],
                **_egress_denied_failure(exc),
            }
        session_id = str(mounted["session_id"])
        session = self.sdk.kernel.sessions.get(session_id)
        if session is not None:
            session.setdefault("target", target)
            session.setdefault("goal", goal)

        # Autonomous path: when an LLM key is configured, drive the multi-step
        # observe->decide->execute loop (the intended agentic behavior) instead
        # of a single static route walk. With no key, fall through to the
        # deterministic walk below (unchanged; preserves CI byte-identity).
        policy = self._resolve_policy(None)
        if policy is not None:
            return await self._agent_loop(
                session_id,
                mounted,
                goal,
                getattr(self.sdk.config, "autonomous_max_steps", 20),
                policy,
            )

        result: dict[str, Any]
        pending_result: dict[str, Any] | None = None
        try:
            route_plan = mounted.get("route_plan", {})
            primary = route_plan.get("primary")
            if not isinstance(primary, dict) or not primary.get("capability_id"):
                raise RuntimeError("No policy-eligible capability matched the goal")
            routes = [primary]
            routes.extend(
                route
                for route in route_plan.get("fallbacks", [])
                if isinstance(route, dict) and route.get("capability_id")
            )
            runtime_fallbacks: list[dict[str, Any]] = []
            result = {}
            first_success: dict[str, Any] | None = None
            for index, route in enumerate(routes):
                capability_id = self._resolve_route_capability_id(session, route)
                if capability_id is None:
                    # A warm/cached route_plan can carry a capability_id minted
                    # in a PRIOR session -- especially on the browser/legacy
                    # mount path, which restores an archived plan verbatim. If
                    # that id is absent from THIS session's freshly compiled
                    # registry and no same-named capability exists to remap
                    # onto, the route is structurally non-viable in this
                    # session. Record it and move on rather than letting
                    # call_tool raise KeyError("... not registered in session
                    # ...") and crash the whole run (the warm-archive
                    # execute() registry bug).
                    self._record_fallback(
                        session, route, FallbackReason.STALE_CAPABILITY, runtime_fallbacks
                    )
                    if index + 1 < len(routes):
                        continue
                    if first_success is not None:
                        break
                    raise RuntimeError(
                        "No policy-eligible capability matched the goal"
                    )
                arguments = self._bind_arguments(
                    session_id,
                    capability_id,
                    goal,
                    mounted.get("capabilities", []),
                )
                if arguments is None:
                    reason = FallbackReason.MISSING_ARGUMENTS
                    self._record_fallback(session, route, reason, runtime_fallbacks)
                    if index + 1 < len(routes):
                        continue
                    if first_success is not None:
                        break
                    raise RuntimeError(
                        "The selected capability is missing required arguments"
                    )
                try:
                    result = await self.call_tool(
                        session_id,
                        capability_id,
                        arguments,
                    )
                except KeyError:
                    # call_tool could not resolve this capability in the
                    # session registry (a stale/phantom route surviving from a
                    # warm-restored plan whose id no longer exists here).
                    # Structurally non-viable -- skip it like any other
                    # fallback rather than crashing the run with an unhandled
                    # KeyError. Defense-in-depth alongside
                    # _resolve_route_capability_id / _structured_tools.
                    self._record_fallback(
                        session, route, FallbackReason.STALE_CAPABILITY, runtime_fallbacks
                    )
                    if index + 1 < len(routes):
                        continue
                    if first_success is not None:
                        break
                    raise RuntimeError(
                        "No policy-eligible capability matched the goal"
                    )
                except Exception:
                    if self._is_read_only(mounted, capability_id) and index + 1 < len(routes):
                        self._record_fallback(
                            session,
                            route,
                            FallbackReason.STRUCTURED_CALL_FAILED,
                            runtime_fallbacks,
                        )
                        continue
                    # Do not discard an earlier route's real success just because
                    # a later fallback raised (the verifier-fallback bug).
                    if first_success is not None:
                        result = first_success
                        break
                    raise
                # A financial/destructive route paused for a human: keep the
                # session mounted (skip the finally-close) and surface it.
                if result.get("status") == "pending_human":
                    result["fallbacks"] = runtime_fallbacks
                    pending_result = result
                    break
                if first_success is None and self._result_succeeded(result):
                    first_success = result
                verified = result.get("verification", {}).get("passed") is True
                if result.get("status") == "completed" and verified:
                    result["fallbacks"] = runtime_fallbacks
                    break
                self._record_fallback(
                    session,
                    route,
                    FallbackReason.OUTPUT_INVALID,
                    runtime_fallbacks,
                )
                result["fallbacks"] = runtime_fallbacks
                if not self._is_read_only(mounted, capability_id):
                    break
            # Prefer the first genuinely-successful result over a later, worse
            # (unverified/failed) fallback result when nothing verified cleanly.
            if (
                first_success is not None
                and not (result.get("status") == "completed"
                         and result.get("verification", {}).get("passed") is True)
            ):
                first_success["fallbacks"] = runtime_fallbacks
                result = first_success
            if pending_result is None:
                await self._persist_session(session_id, result.get("trace"))
        finally:
            # A paused session must stay alive for HydraSDK.resume().
            closed = (
                {"execution_context": None}
                if pending_result is not None
                else await self.close(session_id)
            )
        if pending_result is not None:
            return pending_result
        if closed.get("execution_context") is not None:
            result["execution_context"] = closed["execution_context"]
        return result

    def _resolve_route_capability_id(
        self, session: dict[str, Any] | None, route: dict[str, Any]
    ) -> str | None:
        """Map a planned route onto a capability actually registered in *session*.

        Returns the CURRENT registry ``capability_id`` for *route*, remapping a
        stale warm/cached ``capability_id`` onto the freshly compiled entry by
        ``capability_name`` when the stored id is absent from this session's
        registry (``CapabilityRegistry.get`` resolves id/name/alias alike).
        Returns ``None`` when the route resolves to nothing in this session --
        a phantom warm route the caller should skip. When no live registry is
        available (e.g. a fully mocked mount in tests) the route's own
        ``capability_id`` is trusted unchanged, preserving existing behavior.
        """
        stored_id = str(route.get("capability_id") or "")
        registry = (
            session.get("capability_registry") if isinstance(session, dict) else None
        )
        if not isinstance(registry, CapabilityRegistry):
            return stored_id or None
        for identifier in (stored_id, str(route.get("capability_name") or "")):
            if not identifier:
                continue
            entry = registry.get(identifier)
            if entry is not None:
                return entry.descriptor.capability_id
        return None

    @staticmethod
    def _is_read_only(mounted: dict[str, Any], capability_id: str) -> bool:
        capability = next(
            (
                item
                for item in mounted.get("capabilities", [])
                if isinstance(item, dict)
                and item.get("capability_id") == capability_id
            ),
            {},
        )
        return str(capability.get("side_effect") or "") in {
            "read",
            "read_only",
            "capture",
        }

    def _forced_readonly_primary_route(
        self,
        mounted: dict[str, Any],
        session_id: str,
        goal: str,
    ) -> tuple[str, dict[str, Any]] | None:
        """The planned READ-ONLY primary route to drive when the LLM policy
        prematurely reports ``done`` before any evidence was gathered, or
        ``None`` when there is no such route.

        A read/question goal answered on the first turn with an empty history,
        while a goal-matched read-only retrieval capability the router already
        chose as ``primary`` sits unused, is the read-goal fabrication pattern:
        the model answered from parametric knowledge without ever consulting the
        page (the C4 "latest Python version" case -- the router correctly ranked
        ``direct_fetch_data`` primary and rejected the versionless JSON-LD, yet
        the policy said done on turn 1 and executed nothing, so the answer could
        only be an ungrounded guess the grounding guard then had to null). We
        drive that primary deterministically -- exactly as the policy-free walk
        does -- to ground the answer in retrieved evidence. Scoped to a
        read-only capability so it has no side effects and so an action /
        mutating / negative-control goal (where a bare done can be legitimate)
        is never force-executed."""
        primary = (mounted.get("route_plan") or {}).get("primary")
        if not isinstance(primary, dict) or not primary.get("capability_id"):
            return None
        capability_id = str(primary["capability_id"])
        if not self._is_read_only(mounted, capability_id):
            return None
        arguments = self._bind_arguments(
            session_id, capability_id, goal, mounted.get("capabilities", [])
        )
        if arguments is None:
            return None
        return capability_id, arguments

    @staticmethod
    def _capability_side_effect(mounted: dict[str, Any], tool_name: str) -> str:
        """Canonical ``SideEffect`` value string for *tool_name*, checked
        against both the catalog ``capabilities`` projection (top-level
        ``side_effect``/``capability_id``/``name``) and the legacy
        ``tools`` (jit_tools) projection (``meta.side_effect`` +
        ``meta.legacy_capability_id``), since the LLM policy is handed
        whichever of the two ``mounted`` carries.

        The raw stored label is normalized through
        :func:`~hydra_aci.side_effects.normalize_side_effect_label` before
        being returned. This matters because compiled capabilities carry
        side-effect labels from more than one vocabulary depending on which
        head produced them -- H2's DOM-derived form/button capabilities are
        stamped ``"browser_mutation"`` and H3/H4 API-derived mutating calls
        are stamped ``"remote_mutation"`` (``capabilities.py``'s
        ``_side_effect()``), neither of which is literally the
        ``SideEffect.MUTATING`` enum value (``"mutating"``) callers compare
        against. Returning the raw unnormalized string here would make a
        real browser-mutation or remote-mutation capability silently never
        match the mutation-replay guard below.
        """
        for source_key in ("capabilities", "tools"):
            for item in mounted.get(source_key, []) or []:
                if not isinstance(item, dict):
                    continue
                meta = item.get("meta")
                candidates = {item.get("capability_id"), item.get("name")}
                if isinstance(meta, dict):
                    candidates.add(meta.get("legacy_capability_id"))
                if tool_name not in candidates:
                    continue
                side_effect = item.get("side_effect")
                if not side_effect and isinstance(meta, dict):
                    side_effect = meta.get("side_effect")
                return normalize_side_effect_label(str(side_effect or "")).value
        return ""

    @staticmethod
    def _mounted_tool_action(mounted: dict[str, Any], tool_name: str) -> str:
        """The ``meta.action`` string for *tool_name* in the mounted catalog
        (``""`` when unknown). Used to tell a fixed-payload ``static_data_query``
        read (whose ``query`` arg is only a FILTER over already-fetched bytes)
        apart from an API/search call whose ``query`` param selects a different
        resource -- so the repeated-read guard can collapse the former's
        query-only variations without penalising the latter."""
        for source_key in ("tools", "capabilities"):
            for item in mounted.get(source_key, []) or []:
                if not isinstance(item, dict):
                    continue
                if (item.get("name") or item.get("tool_name")) != tool_name:
                    continue
                meta = item.get("meta")
                action = ""
                if isinstance(meta, dict):
                    action = str(meta.get("action") or "")
                return action or str(item.get("action") or "")
        return ""

    #: Two marks of one page is a legitimate retry; the third is a loop. C24
    #: managed FIVE mark/click pairs inside its 22-step budget.
    _MAX_MARKS_PER_PAGE = 2

    #: How many times one run will refuse a recompile it has already performed
    #: before letting the driver have it anyway. A refusal spends a CORRECTIVE
    #: TURN, and the corrective budget is what ends most off-board runs -- so
    #: the cost of this guard being wrong is capped here, and past the cap the
    #: run behaves exactly as it does today.

    def _recompile_would_be_redundant(
        self, action: str, *, refreshed: bool, refusals: int
    ) -> bool:
        """Whether this ``recompile_page`` rebuilds a tree the loop just rebuilt.

        NOT a stuck-detector and not a threshold. After every successful
        nav-class action (`_AGENT_LOOP_NAV_ACTIONS`: navigate, click, id_click,
        submit_form, set_input_files, evaluate_js) `_agent_loop` already awaits
        `refresh_schemas(session_id, settle=True)` and re-surfaces
        `mounted["tools"]` from the session's fresh registry seed. When that has
        happened and the driver's very next proposal is `recompile_page`, the
        call is CERTAIN to return what the driver was already handed -- so the
        threshold is one, and there is no legitimate-repetition case to separate
        out.

        MEASURED, C24 at this HEAD: the failing run spent steps 4, 18 and 22 on
        exactly this (after click, after evaluate_js, after evaluate_js) and
        ended `max_steps_reached` at 22 of 22. The passing run of the same class
        spent two of them and finished with four steps in hand.

        `refreshed` is raised by the loop only where its OWN refresh returned --
        a recompile that timed out or threw leaves the menu stale, and the
        driver's rebuild is then real work. C24 step 7 is the same case from the
        other side: it follows `extract_content`, which is not nav-class, so
        nothing refreshed and the recompile goes through.
        """
        if action != "recompile_page":
            return False
        if not refreshed:
            return False
        # `refusals` is NOT consulted. It used to gate this
        # (`refusals < a cap of 3`), which contradicted
        # the paragraph above: after three refusals the predicate reported "not
        # redundant" and the call this function had just certified as CERTAIN to
        # return the same tools executed anyway, spending a step. The cap was a
        # valve against refusing forever, never a claim that the fourth rebuild
        # is useful.
        #
        # MEASURED on board 19 (29 classes): 9 refusals -- 5 reached 1/3, 3
        # reached 2/3, and exactly ONE exhausted the cap. That one was C24,
        # whose trace then carries FOUR executed `recompile_page` steps inside
        # the 22-step budget it failed by; the board that passed C24 finished it
        # in 19.
        #
        # Refusing forever is safe because a bounded valve already exists and
        # says something truer: `_MAX_CORRECTIVE_DRIVER_TURNS` (8) ends the loop
        # with `correction_budget_exhausted`, and `corrective_driver_turns`
        # RESETS after any successful step -- so a driver that adapts keeps its
        # whole step budget, and one that can only propose a useless rebuild
        # ends on a typed terminal instead of quietly burning steps.
        return True

    def _marking_is_stuck(self, seen: dict[str, int], url: Any) -> bool:
        """Whether visual marking has stopped making progress on THIS page.

        MEASURED on C24 right after 71df2e9 moved marking from step 19 to step 6:
        the run reached the checkout fields and then produced FIVE
        `mark_visual_elements -> click_marked_element` pairs and still hit
        `max_steps_reached`. Escalating off the read path had traded a read loop
        for a marking loop.

        `mark_visual_elements` takes NO arguments, so a (tool, args) guard sees
        every call as identical and cannot separate a legitimate re-mark after a
        real navigation from a stuck one. THE PAGE IS THE MISSING PART OF THE
        SIGNATURE: marking a page already marked, unchanged since, redraws the
        same boxes; marking a page just navigated to is progress.

        Counted per url and never reset by leaving and returning -- C24 went back
        and forth, so an allowance that refreshed on return would not bound
        anything. An unknown url is never reported stuck: without a page
        identity, blocking would refuse a legitimate mark, and absence of
        evidence is not evidence of a loop.
        """
        key = str(url or "").split("#", 1)[0].rstrip("/")
        if not key:
            return False
        count = seen.get(key, 0)
        if count >= self._MAX_MARKS_PER_PAGE:
            return True
        seen[key] = count + 1
        return False

    def _visual_marking_available(self, mounted: Any) -> bool:
        """Whether the loop can steer to visual marking as a way OFF the read path.

        MEASURED on board 12's C24 (`max_steps_reached`, 22 steps, six
        `recompile_page` calls): it logged in, filled the cart, then re-read the
        page until the budget died -- and found
        `mark_visual_elements -> click_marked_element` at step 19 of 22, where
        both succeeded. The capability was present; the sequencing was wrong.

        Matched by tool name OR by `meta.action == "visual_mark"`, because the
        catalog names it `mark_visual_elements` while the action classifier uses
        the latter. A browserless direct-fetch mount compiles neither, and
        steering to a tool that does not exist is precisely what the driver is
        already punished for -- so absence must be detectable, not assumed.
        """
        if not isinstance(mounted, dict):
            return False
        for tool in mounted.get("tools") or []:
            if not isinstance(tool, dict):
                continue
            if str(tool.get("name") or "") == "mark_visual_elements":
                return True
            meta = tool.get("meta")
            if isinstance(meta, dict) and str(meta.get("action") or "") == "visual_mark":
                return True
        return False

    def _web_read_available(self, mounted: dict[str, Any]) -> bool:
        """Whether the loop can steer to ``read_web_page`` (action ``web_read``).

        ``read_web_page`` is a UNIVERSAL read primitive: ``call_tool`` dispatches
        it through the ActionExecutor (browserless, via the fetch ladder)
        regardless of whether it is in the per-site catalog. So the multi-source
        gates that steer a cross-reference to a second source must NOT require it
        to be in the mounted catalog -- a ``static_data_query``-only direct-fetch
        mount surfaces only ``direct_fetch_data`` (the C6 live regression: the
        mount had no ``read_web_page``, so the proactive/reactive gates silently
        skipped and the run answered the cross-reference from source #1 alone,
        on BOTH Kimi and Gemini-3.1-pro). It is usable whenever EITHER the catalog
        lists it OR the executor exists to dispatch it."""
        if self._mounted_tool_action(mounted, "read_web_page") == "web_read":
            return True
        return getattr(getattr(self, "sdk", None), "executor", None) is not None

    @staticmethod
    def _scout_worth_attempting(target: str, goal: str) -> bool:
        """Whether the ~18s domain-root scout (fixed well-known API/spec paths
        at the domain root) is worth running for this mount (P1.4).

        Returns ``False`` -- so ``_scout`` skips the slow well-known-path sweep
        (cache lookup preserved) -- whenever the goal signals an in-page DOM action
        (the deterministic ``_goal_requires_browser_action`` verb vocabulary). A
        domain-root API/spec sweep structurally cannot produce a capability for a
        page-specific DOM action, so its ~18s tax has zero chance of changing the
        outcome. Any read/informational goal still always scouts, on any URL, so
        structured-first discovery is untouched where it can actually pay off.

        Previously this ALSO required a deep path, so a bare-domain mount with an
        action goal paid the full tax. Measured: the scout burns 18.1s of a 22.7s
        browserless mount -- 79.7% -- and hits its ceiling, logging
        "Head 1: discovery exceeded the 18.0s wall-clock budget" on essentially every
        target in every board log. Live board classes that paid it for nothing:
        C13 (news.ycombinator.com, "locate the reply control") and C24
        (saucedemo.com, "log in ... check out"). The deep-path condition was never
        load-bearing for the argument -- a DOM action is page-specific whether the
        URL is deep or bare.

        ALSO returns ``False`` for a DEEP url on any goal, including a read. The scout
        fetches the DOMAIN ROOT and probes ``https://host/.well-known/...``, so on a
        deep target every one of its outputs describes a different page. Measured with
        three timed ``sdk._scout`` calls against a fresh archive:

          api.github.com/repos/python/cpython      19.0s -> NOTHING
          linkedin.com/jobs/search?keywords=...    18.7s -> NOTHING
          python.org/            (bare domain)     18.4s -> JSON-LD app_data_sources
                                                            + app_data_json_ld tool

        All three hit the ceiling (discovery_reports status=partial,
        reason=wall_clock_budget_exceeded). For the two deep urls api_found, api_type,
        api_schema, sitemaps, sitemap_urls, link_header_specs, html_spec_refs,
        llms_txt_refs, app_data_sources and fallback_tools were ALL empty or false; the
        bare domain was the only one that produced a usable tool, from the page the
        scout actually fetched. So C1 cannot be passing BECAUSE of the scout -- its
        scout output is empty -- and skipping changes the clock, not the verdict.

        A bare domain (with or without a trailing slash) still always scouts, since
        that is the case measured to pay. An unparseable target scouts too: a parse
        failure must never silently disable structured-first discovery."""
        from ..sdk import _goal_requires_browser_action  # deferred: sdk<->orch import cycle
        if _goal_requires_browser_action(goal):
            return False
        try:
            parsed = urllib.parse.urlparse(str(target or ""))
        except ValueError:  # malformed url only -- keep discovery on
            # Narrow on purpose. A bare `except Exception` here caught the NameError
            # from my own first version (bare `urlparse`, which this module does not
            # import) and silently returned True, so the fix looked like it simply
            # did not work. A defensive catch must not be able to swallow a bug.
            return True
        if not parsed.netloc:
            return True  # not a url we can reason about -- keep the old behaviour
        deep = parsed.path.strip("/") != "" or bool(parsed.query)
        return not deep

    @staticmethod
    def _shared_fallback_budget(session: dict[str, Any] | None) -> int:
        """The ``max_attempts`` bound every retry (deterministic walk AND the
        LLM policy loop) must share, sourced from the session's own
        ``ExecutionPlan.budget`` when one exists, else the same default a
        plan would otherwise carry."""
        if isinstance(session, dict):
            plan = session.get("execution_plan")
            if isinstance(plan, ExecutionPlan):
                return plan.budget.max_attempts
        return PlanBudget().max_attempts

    def _agent_step_timeout(self) -> float:
        """Per-step wall-clock bound for a single agent-loop tool call.

        A pathological browser action (a navigation that never settles, an
        actionability wait behind an overlay, a huge-DOM evaluate, or a dying
        browser whose calls hang instead of raising) must not consume the whole
        run's budget -- on a heavy SPA that one stuck step starves every
        remaining step and the caller's outer wall-clock cancels the run at zero
        recorded steps. Sourced from ``config.agent_step_timeout_seconds``;
        ``0`` (or negative) disables the watchdog and preserves the old
        unbounded ``await``.
        """
        config = getattr(self.sdk, "config", None)
        try:
            return max(0.0, float(getattr(config, "agent_step_timeout_seconds", 120.0)))
        except (TypeError, ValueError):
            return 120.0

    def _post_nav_recompile_timeout(self) -> float:
        """Wall-clock bound for the post-navigation recompile.

        The per-step watchdog (_agent_step_timeout) only wraps the ``call_tool``
        await. The post-nav ``refresh_schemas(settle=True)`` runs AFTER it, so its
        cost was never counted against any budget: internally it can spend
        ~34s settling (networkidle + render-wait + consent + NUX + re-render) plus
        ``compile_tree``'s own 60s deadline -- up to ~94s that the step budget
        does not see, making a worst-case single step ~215s against a 120s bound.

        Measured live on the boards this fix targets: C10 ran 4 steps in 349.6s
        (87s/step) and C12 1 step in 102.9s -- against a median of 36.8s/step. The
        heavy tail (C19/C25/C11) is time-bound, not logic-bound, so capping this
        directly buys usable steps.

        Defaults to half the step budget (60s at the default 120s), which still
        leaves room for a genuine settle while removing the unbounded tail.
        ``0`` disables the bound and restores the old behaviour.
        """
        config = getattr(self.sdk, "config", None)
        default = max(0.0, self._agent_step_timeout() / 2.0) or 60.0
        try:
            return max(
                0.0,
                float(getattr(config, "post_nav_recompile_timeout_seconds", default)),
            )
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _record_fallback(
        session: dict[str, Any] | None,
        route: dict[str, Any],
        reason: FallbackReason,
        history: list[dict[str, Any]],
    ) -> None:
        history.append({"route": dict(route), "reason": reason.value})
        if session is None:
            return
        plan = session.get("execution_plan")
        if isinstance(plan, ExecutionPlan):
            try:
                session["execution_plan"] = plan.record_fallback(
                    RouteRef(
                        str(route["capability_id"]),
                        str(route.get("capability_name") or route["capability_id"]),
                    ),
                    reason,
                )
            except ValueError:
                # The plan's own runtime_fallbacks tuple is already at
                # budget.max_attempts -- the shared *history* list (this
                # caller's authoritative counter) already recorded the
                # attempt above, and the agent loop checks *that* length
                # against the same budget to stop the run honestly. Do not
                # let the plan's stricter bound crash the run.
                pass

    async def _escalate_dom_registry(
        self,
        session_id: str,
        session: dict[str, Any],
    ) -> bool:
        """Compile the live page's AXTree into the registry on a resolution miss.

        Returns ``True`` iff a live browser enclave was available and
        ``refresh_schemas`` (which seeds the DOM/AXTree tools into
        ``_registry_seed_tools`` and calls ``_sync_session_capabilities``)
        ran to completion, so ``call_tool`` should retry resolution. This
        only fires on an actual miss, so the fast structured path stays
        unchanged for API-only goals. Bounded by
        ``_MAX_DOM_REGISTRY_ESCALATIONS`` (tracked via the
        ``_dom_registry_escalations`` counter) rather than a single-shot flag
        -- a systemically slow CDP session (page still settling, AXTree read
        racing page load, ...) deserves a few more chances across separate
        ``call_tool`` misses, not exactly one recompile ever. ``_dom_registry_escalated``
        is still set on the first successful attempt for backward
        compatibility with callers/tests that only check "did it ever
        escalate".
        """
        escalations = int(session.get("_dom_registry_escalations", 0))
        if escalations >= self._MAX_DOM_REGISTRY_ESCALATIONS:
            return False
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None)
        if enclave is None or page is None:
            return False
        session["_dom_registry_escalations"] = escalations + 1
        session["_dom_registry_escalated"] = True
        try:
            await self.sdk.refresh_schemas(session_id)
        except Exception:  # noqa: BLE001 - a failed recompile just falls through to the miss
            return False
        return True

    #: Statuses that can mean "a wall stopped us", as opposed to a plain failure.
    #: Kept as a class attribute for the callers that read it off `self`; the
    #: definition now lives at module scope beside `_looks_walled`, which shares it.
    _WALLED_STATUSES = _WALLED_STATUSES

    async def _serve_after_in_loop_wall(
        self, result: Any, tool_action: Any, arguments: Any, goal: str
    ) -> dict[str, Any] | None:
        """The archive seam, reachable from INSIDE the loop -- live routes first.

        `_archived_copy_of` answers 5 of 8 walled targets (measured, two anti-bot
        vendors), but it was reached from one place only: the pre-loop branch
        where the TARGET's mount was refused. A run that starts on an open page
        and navigates INTO a walled one got `_challenge_block_result` -- "try
        another source" -- and the source that answers that class was never
        consulted (W2.1, plan of 2026-09-02).

        The mount-level order is kept, because it is what keeps a live page from
        ever being traded for a stale one: LIVE BEATS ARCHIVED, absolutely.
          * A configured signed-in profile is a live route the run still owes
            this wall (`_should_escalate_to_profile`, after the loop). With one
            configured the seam stands aside and the challenge block is kept.
          * The browser's navigate is the last live rung for a url in-loop (the
            read rung is browserless-only and hints "use navigate"), but the
            driver may never have taken the browserless route for THIS url --
            so it is tried first, here, and served as a live read if it holds
            a real page.
          * Only then the dated archived copy, in the same served shape every
            other recovery returns, so it composes and grounds the same way.
        Returns None whenever nothing is served; the caller keeps the block.
        """
        if not _is_walled_step(result) or str(tool_action or "").lower() != "navigate":
            return None
        url = arguments.get("url") if isinstance(arguments, dict) else None
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None
        if getattr(getattr(self.sdk, "config", None), "persistent_profile_dir", None):
            return None
        body = ""
        try:
            doc = await self.sdk._get_fetch_ladder().fetch_document(url, sdk=self.sdk)
            body = str(getattr(doc, "markdown", "") or "").strip()
        except Exception as exc:  # noqa: BLE001 - a refused live route is an answer, not a crash
            logger.info(
                "in-loop wall: browserless read of %s did not serve (%s)", url, type(exc).__name__
            )
        if len(body) >= _BROWSERLESS_RESCUE_MIN_CHARS and not _looks_walled({"content": body[:20000]}):
            logger.info(
                "in-loop wall: %s served browserlessly after the browser was challenged (%d chars)",
                url, len(body),
            )
            return {
                "tool": "read_web_page",
                "status": "success",
                "success": True,
                "executed": True,
                "synthetic": False,
                "args": {"url": url},
                "content": body,
                "details": f"Read {url} browserlessly after the browser was challenged",
            }
        served = await _archived_copy_of(self.sdk, url)
        if served is None:
            return None
        served["details"] = (
            f"ARCHIVED COPY of {url}: the browser was challenged and the browserless "
            "read did not serve, so this is a dated snapshot from the public archive"
        )
        served["recovery"] = "archive_after_in_loop_wall"
        return served

    def _should_escalate_to_profile(self, result: dict[str, Any]) -> bool:
        """Would a browser that is ALREADY signed in have a real chance here?

        Only for a run stopped by a CHALLENGE. Two exclusions matter:
          * a plain failure (max_steps_reached, failed) is not a wall -- a
            logged-in browser would fail it in exactly the same way;
          * a `pending_human` raised for a FINANCIAL/destructive confirmation is a
            human DECISION, not an obstacle, and must never be auto-retried into a
            browser that could complete it unattended.
        Opt-in throughout: with no persistent profile configured there is nothing
        to escalate into, so this is False and the run is untouched.
        """
        # Recognising the wall is `_looks_walled`'s job, shared with the API
        # fallback so the two answers to one wall cannot disagree about what a
        # wall is. What stays here is the only condition specific to THIS answer:
        # with no persistent profile configured there is nothing to escalate into,
        # so this is False and the run is untouched.
        if not isinstance(result, dict):
            return False
        if not getattr(self.sdk.config, "persistent_profile_dir", None):
            return False
        return _looks_walled(result)

    #: How many alternate destinations to name in the driver's menu. Bounded so a
    #: ten-platform resolution cannot bloat every prompt.
    _MAX_OFFERED_ALTERNATES = 3

    def _offer_alternate_destinations(
        self, tools: list[dict[str, Any]], alternate_urls: list[str]
    ) -> None:
        """Name the other resolved platforms inside the read tool's description.

        A compare-across-platforms goal resolves several destinations, but
        `alternate_destinations` lived only here -- `_build_prompt(goal, tools,
        history)` never receives it, so the driver had no idea the others existed
        and could not compare what it was never shown. Live, the flight case
        called static_data_query three times against one schedule page and gave up
        while four other platforms sat unused.

        The tool list IS the driver's menu, so the alternates belong on the menu
        entry that can actually open them. No prompt-builder change, no new tool.
        """
        if not alternate_urls or not isinstance(tools, list):
            return
        offered = [u for u in alternate_urls if u][: self._MAX_OFFERED_ALTERNATES]
        if not offered:
            return
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("name") != "read_web_page":
                continue
            listed = ", ".join(offered)
            tool["description"] = (
                f"{tool.get('description', '')} "
                f"OTHER SOURCES already found for this goal -- pass one of these as "
                f"`url` to compare against the mounted page: {listed}"
            ).strip()
            return

    def _primary_failed_at_the_door(self, result: dict[str, Any]) -> bool:
        """True when the chosen destination refused us before any work happened.

        Zero steps AND a door-level refusal (4xx / navigation failure). A run that
        made progress and then failed is NOT this -- another platform would not
        help and would only spend budget.
        """
        if not isinstance(result, dict):
            return False
        if int(result.get("steps") or 0) != 0:
            return False
        if str(result.get("status") or "").lower() not in {"failed", "blocked"}:
            return False
        try:
            blob = json.dumps(result, default=str).lower()
        except Exception:  # noqa: BLE001
            return False
        return any(
            marker in blob
            for marker in ("http 403", "http 429", "http 404", "http 5", "navigation_failed")
        )

    async def _try_alternate_destinations(
        self, original: dict[str, Any], alternates: list[str], attempt: Any
    ) -> dict[str, Any]:
        """Work down the alternate destinations when the primary refused us.

        A goal that asked to compare ACROSS platforms already produced several
        candidates; using only the first and giving up when it answers 429 wastes
        the rest. Live: the flight case died at 0 steps on travelocity's 429 while
        holding four working alternatives it never opened.

        Non-worsening, like every other fallback here -- if no alternate gets
        further, the ORIGINAL result is returned so the reported evidence still
        describes the destination that was actually chosen.
        """
        for url in alternates or []:
            try:
                out = await attempt(url)
            except Exception as exc:  # noqa: BLE001 - try the next one
                logger.info("alternate destination %s failed: %s", url, exc)
                continue
            if isinstance(out, dict) and not self._primary_failed_at_the_door(out):
                out["used_alternate_destination"] = url
                logger.info("primary was walled; answered from alternate %s", url)
                return out
        return original

    def _profile_retry(
        self,
        req: "RunRequest",
        goal: str,
        policy: Any,
        wall_deadline: float | None,
    ) -> Any:
        """One retry closure: mount into the logged-in browser, then run the loop.

        Shared by BOTH escalation sites -- a mount refused outright (an anti-bot
        403 never reaches the loop) and a loop that ended walled -- so there is one
        retry mechanism, not two.
        """

        async def _retry(cdp_url: str) -> dict[str, Any]:
            remaining = (
                wall_deadline - time.monotonic() if wall_deadline is not None else None
            )
            if remaining is not None and remaining <= 0:
                raise TimeoutError("no wall budget left to escalate")
            retry_req = dataclasses.replace(req)
            mounted = await self.mount(
                retry_req.target, goal=goal, probe="off", cdp_url=cdp_url
            )
            session_id = str(mounted["session_id"])
            await self._configure_file_transfers(session_id, retry_req)
            return await self._agent_loop(
                session_id, mounted, goal, retry_req.max_steps,
                self._resolve_policy(policy), req=retry_req,
                wall_deadline=wall_deadline,
            )

        return _retry

    async def _escalate_once(
        self, original: dict[str, Any], retry: Any
    ) -> dict[str, Any]:
        """Retry a walled run ONCE inside the logged-in profile browser.

        Bounded to a single retry, and strictly non-worsening: any failure to
        launch, any exception, or a retry that is still walled all return the
        ORIGINAL result. Escalation can therefore only ever add outcomes, never
        take one away -- which is what makes it safe to enable on a live board.
        """
        from . import profile_browser

        try:
            cdp_url = profile_browser.profile_browser_cdp_url(self.sdk.config)
        except Exception:  # noqa: BLE001 - enhancement, never a dependency
            logger.debug("profile browser lookup failed", exc_info=True)
            return original
        if not cdp_url:
            return original
        logger.info(
            "run was walled (%s); retrying once in the logged-in profile browser",
            original.get("status"),
        )
        try:
            escalated = await retry(cdp_url)
        except Exception as exc:  # noqa: BLE001 - keep the original outcome
            logger.warning("profile-browser escalation failed: %s", exc)
            return original
        if not isinstance(escalated, dict):
            return original
        if str(escalated.get("status") or "").lower() in self._WALLED_STATUSES:
            # Still walled -- the profile did not help. Keep the original so the
            # reported evidence describes the FIRST, uncontaminated attempt.
            return original
        escalated["escalated_to_profile_browser"] = True
        return escalated

    def _completion_proven_at_budget_end(
        self, goal: str, history: list[dict[str, Any]]
    ) -> bool:
        """Did verifier-backed completion proof arrive on the very LAST step?

        The loop is ``while executed_tool_steps < max_steps`` and its completion
        check runs INSIDE the body, so when the final goal clause is covered by
        the last permitted step the condition goes false and the loop leaves
        through its ``else`` -- nobody re-checks the proof that just arrived.
        The run then reports "max_steps_reached" while holding proof it finished.
        Live: board 10's C17a filled all five fields with a complete readback and
        still scored `completed=False` at 14 of 16 steps.

        This weakens nothing. It reuses the SAME
        ``interaction_goal_completion_proven`` the in-loop check uses -- which
        requires every ordered clause covered AND the final entry to carry its own
        passing verification -- so a run without that proof still reports the
        overrun honestly.
        """
        if not goal or not history:
            return False
        try:
            from ..llm_policy import interaction_goal_completion_proven

            return bool(interaction_goal_completion_proven(goal, history))
        except Exception:  # noqa: BLE001 - never let a re-check break teardown
            logger.debug("post-budget completion re-check failed", exc_info=True)
            return False

    async def _capture_completion_evidence(
        self, session_id: str, history: list[dict[str, Any]]
    ) -> None:
        """Read the page the FINAL goal action produced, into the run's history.

        A proven interaction completion used to break the loop the instant the
        last clause was covered by a successful mutating action -- so nothing
        ever observed what that action produced. `extract_text()` flattens only
        genuinely-retrieved payloads (it deliberately excludes Hydra's own
        derived answer), so the run could complete a checkout and still carry no
        evidence of the confirmation page. Live: board 9's C24 finished in 11
        steps and scored zero for exactly that, while 17-18-step samples of the
        same class -- which happened to read along the way -- passed.

        DETERMINISTIC on purpose. The driver round-trip is ~85% of wall time
        (measured), so asking the model to go look would cost another ~7s turn
        and trade away the token win; this is one page read the executor already
        implements. Best-effort throughout: evidence capture must never become a
        new way for an otherwise-finished run to fail.
        """
        try:
            session = self.sdk.kernel.sessions.get(session_id)
            page = getattr(session.get("enclave"), "page", None) if session else None
            if page is None:
                return
            # BOUNDED, BECAUSE THIS RUNS UNATTENDED. `_extract_content` is
            # `page.evaluate(JS_EXTRACT_CONTENT)` (action_executor.py), which takes
            # no timeout, and no `set_default_timeout` is configured anywhere in
            # this repo -- so a page that wedges its JS context held the run open
            # past its own wall budget. Every other long await in this loop is
            # bounded (the driver decision by remaining wall, `call_tool` by
            # `step_timeout`, the post-nav recompile by its own timeout); this one
            # was not, and one of its three call sites runs in teardown AFTER the
            # wall check. A timed-out readback is a missing observation, which the
            # caller already handles -- never a reason to hang.
            result = await asyncio.wait_for(
                self.sdk.executor._extract_content(page),
                timeout=self._COMPLETION_READBACK_TIMEOUT_SECONDS,
            )
            content = (result or {}).get("content")
            if not isinstance(content, str) or not content.strip():
                return
            history.append(
                {
                    "tool": "extract_page_content",
                    "action": "extract_content",
                    "args": {},
                    "status": "success",
                    "success": True,
                    "result": {"content": content},
                    # THIS ENTRY IS HYDRA OBSERVING, NOT HYDRA ACTING. Without the
                    # marker it satisfied `_executed_tool_step_count`'s three tests
                    # and a run that executed nothing could report completed with
                    # one step. Flagged rather than name-matched so a driver's own
                    # `extract_page_content` call still counts as the real work it
                    # is. It deliberately carries no `output`: `_extract_data` now
                    # walks back to the newest entry that HAS one, so this entry is
                    # simply skipped and the run's real payload stays its data.
                    "readback": True,
                }
            )
        except Exception:  # noqa: BLE001 - a bonus observation, never a failure path
            logger.debug("completion-evidence capture failed", exc_info=True)

    async def _recompile_page(
        self,
        session_id: str,
        session: dict[str, Any],
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """WS4a meta-tool: re-scan the CURRENT live page and rebuild the tool list.

        The driver calls this when the compiled menu no longer matches the page
        (a late-hydrated widget, an SPA route change). It settles the page,
        recompiles the AXTree (``refresh_schemas(settle=True)``), and RE-MERGES
        sniffer-discovered tools -- ``refresh_schemas`` rebuilds only the
        AXTree/API-schema tools, so a re-merge is what surfaces XHR endpoints the
        sniffer captured passively since mount. Browser sessions only (a
        structured/browserless session has no page to re-scan -> graceful error).
        Bounded by ``_MAX_RECOMPILE_PAGE_CALLS`` per session."""
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None)
        if enclave is None or page is None:
            return {
                "success": False,
                "error": (
                    "recompile_page requires an active browser page; this session "
                    "is browserless (structured mount). Use navigate to open the "
                    "page in the browser first, or read it with read_web_page."
                ),
            }
        calls = int(session.get("_recompile_page_calls", 0))
        if calls >= self._MAX_RECOMPILE_PAGE_CALLS:
            return {
                "success": False,
                "error": (
                    f"recompile_page budget exhausted "
                    f"({self._MAX_RECOMPILE_PAGE_CALLS}) for this session -- the "
                    "page's tools have already been rebuilt; act with the tools "
                    "you have or answer from what you've read."
                ),
            }
        session["_recompile_page_calls"] = calls + 1
        # An optional `query` re-ranks THIS recompile. Head 4 admits only what fits
        # a 4000-token budget and DISCARDS the rest (measured live, every compile:
        # "reached after 53 dynamic tools. Dropping 56"), and it ranks against
        # session["goal"] -- so recompiling with the same goal re-selects the same
        # survivors and the driver can never reach a dropped tool. Re-ranking
        # against what the driver is actually looking for is the only way in; it
        # needs no new tool in the catalog and no new plumbing, because the goal is
        # read from the session at compile time. Scoped to this one call.
        raw_query = (arguments or {}).get("query")
        query = raw_query.strip() if isinstance(raw_query, str) else ""
        reranked = bool(query)
        real_goal = session.get("goal")
        if reranked:
            session["goal"] = query
        try:
            await self.sdk.refresh_schemas(session_id, settle=True)
            # refresh_schemas already re-synced the registry from the recompiled
            # AXTree/API tools; if the sniffer captured new XHR endpoints since
            # mount, merge them in and re-sync so they become callable too.
            if self.sdk._merge_sniffer_tools(session_id):
                self.sdk._sync_session_capabilities(session_id)
        except Exception as exc:  # noqa: BLE001 - report a clean failure, never crash the loop
            return {"success": False, "error": f"recompile_page failed: {exc}"}
        finally:
            # Restore on EVERY path -- leaving the run ranked against a one-off
            # query would silently mis-rank every later compile.
            if reranked:
                session["goal"] = real_goal
        # A rebuilt page invalidates any prior visual-mark element map (indices
        # no longer correspond to the new DOM).
        session.pop("_last_element_map", None)
        new_tools = session.get("_registry_seed_tools") or []
        return {
            "success": True,
            "details": f"Recompiled the page; {len(new_tools)} tools now available.",
            "tool_count": len(new_tools),
            "verification": {"status": "passed", "passed": True},
        }

    async def _derive_answer_from_image(
        self,
        goal: str,
        history: list[dict[str, Any]],
    ) -> str | None:
        """Visual sub-goal escalation: derive a textual answer from a captured
        image when deterministic text evidence yielded none.

        Local OCR is the baseline (document_pipeline's OCR sub-rung, off in
        Stage 1); the configured LLM's vision capability is used ONLY when
        available (``has_vision_key()`` -> a gemini key), reusing the SAME
        Gemini model boundary/H6 vault -- never a second key (plan.md §2A.8).
        This NEVER launches a browser (the image was already captured on a
        prior step), so it stays on the structured/browserless side. The vision
        result is evidence to be verified by the normal verifier, never proof."""
        from ..llm_policy import async_call_llm_vision, has_vision_key

        # Baseline stays local OCR when no vision credential is configured; the
        # visual sub-goal simply remains answerless rather than erroring.
        if not has_vision_key():
            return None
        image_path = _last_image_evidence_path(history)
        if image_path is None:
            return None
        path = Path(image_path)
        try:
            image_bytes = path.read_bytes()
        except OSError as exc:
            logger.debug(
                "vision escalation: cannot read image %s (%s)", image_path, exc
            )
            return None
        if not image_bytes:
            return None
        mime_type = _IMAGE_MIME_BY_SUFFIX.get(path.suffix.lower(), "image/png")
        prompt = (
            "You are given an image captured while pursuing a goal. Answer the "
            "goal using ONLY what is visible in the image; if the answer is not "
            "visible, say that it is not visible.\n\n"
            f"Goal: {goal}"
        )
        try:
            answer = await async_call_llm_vision(
                prompt,
                image_bytes,
                mime_type,
                vault=self.sdk.vault,
            )
        except Exception as exc:  # noqa: BLE001 - vision is a best-effort escalation
            logger.warning("vision escalation failed (%s)", exc)
            return None
        return answer.strip() if isinstance(answer, str) and answer.strip() else None

    async def call_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        session = self.sdk.kernel.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session {session_id} not found")
        requested_trace_index = session.pop("_next_trace_index", None)
        domain = urllib.parse.urlparse(
            str(session.get("target") or session_id)
        ).netloc or str(session.get("target") or session_id)
        mapped_before_sync = self.sdk._resolve_capability_tool_name_via_h8_id_map(
            session,
            domain,
            tool_name,
        )
        registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry):
            self.sdk._sync_session_capabilities(session_id)
            registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry):
            raise RuntimeError("Session has no executable capability registry")

        mapped = self.sdk._resolve_capability_tool_name_via_h8_id_map(
            session,
            domain,
            tool_name,
        )
        entry = (
            registry.get(tool_name)
            or registry.get(mapped_before_sync)
            or registry.get(mapped)
        )
        if entry is None and "recompile_page" in {
            tool_name,
            mapped_before_sync,
            mapped,
        }:
            # recompile_page is a framework META-tool (WS4a), never seeded into
            # the per-site registry. Short-circuit BEFORE the DOM-registry
            # escalation below (which would itself refresh_schemas) so we do not
            # double-recompile -- _recompile_page owns the settle + sniffer
            # re-merge and its own budget.
            return await self._recompile_page(session_id, session, arguments)
        if entry is None and "click_marked_element" in {
            tool_name,
            mapped_before_sync,
            mapped,
        }:
            # WS4c: synthesized "click a numbered visual mark" tool -> id_click.
            # Never registry-seeded; dispatch through the executor with the
            # session's REAL page so ActionExecutor._prepare_h5 injects the H5
            # camouflage that _id_click requires (bare meta["_camouflage"]
            # subscript), and the page-None gate refuses it gracefully on a
            # browserless session. id_click resolves the mark via its
            # [data-hydra-mark] DOM attribute, so no element-map lookup is needed
            # here -- only that a prior visual_mark left the boxes in the DOM.
            page = getattr(session.get("enclave"), "page", None)
            click_meta: dict[str, Any] = {"action": "id_click"}
            raw_id = (arguments or {}).get("id")
            element_map = session.get("_last_element_map")
            if isinstance(element_map, dict):
                marked = element_map.get(raw_id)
                if marked is None:
                    marked = element_map.get(str(raw_id))
                if isinstance(marked, str) and marked.strip():
                    click_meta["target_name"] = marked.strip()
                elif isinstance(marked, dict):
                    for key in ("label", "name", "text", "aria_label", "value"):
                        label = marked.get(key)
                        if isinstance(label, str) and label.strip():
                            click_meta["target_name"] = label.strip()
                            break
            started_at_ns = time.time_ns()
            trace_index = (
                requested_trace_index
                if isinstance(requested_trace_index, int)
                and not isinstance(requested_trace_index, bool)
                and requested_trace_index >= 0
                else int(session.get("_standalone_trace_index", 0))
            )
            transfer = session.get("file_transfer")
            set_active_trace = getattr(transfer, "set_active_trace", None)
            if callable(set_active_trace):
                set_active_trace(trace_index, started_at_ns)
            runtime = session.get("runtime")
            if runtime is not None and runtime.snapshot().state is LifecycleState.READY:
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.EXECUTE)
            try:
                click_result = await self.sdk.executor.execute(
                    page,
                    click_meta,
                    arguments or {},
                    session_id,
                )
            except BaseException:
                if (
                    runtime is not None
                    and runtime.snapshot().state is LifecycleState.EXECUTING
                ):
                    await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
                raise
            if requested_trace_index is None:
                session["_standalone_trace_index"] = trace_index + 1
            if click_result.get("status") in {"pending_human", "blocked"}:
                if (
                    runtime is not None
                    and runtime.snapshot().state is LifecycleState.EXECUTING
                ):
                    await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
                click_result.setdefault("session_id", session_id)
                click_result.setdefault("requested_tool", tool_name)
                click_result.setdefault("tool_name", "click_marked_element")
                return click_result
            succeeded = self._result_succeeded(click_result)
            trace_arguments = dict(arguments or {})
            if click_meta.get("target_name"):
                trace_arguments.setdefault("target", click_meta["target_name"])
            trace = self.sdk._safe_trace(
                [
                    {
                        "tool": "click_marked_element",
                        "action": "id_click",
                        "args": trace_arguments,
                        "result": click_result,
                        "status": "success" if succeeded else "failed",
                        "timestamp_ns": started_at_ns,
                    }
                ]
            )
            verification = self.sdk.verifier.verify(trace)
            if not verification.passed:
                session.setdefault("events", []).append(
                    {
                        "source": "verifier",
                        "event": "verification_failed",
                        "reason": verification.reason,
                    }
                )
            if (
                runtime is not None
                and runtime.snapshot().state is LifecycleState.EXECUTING
            ):
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.VERIFY)
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
            self.sdk._sync_session_capabilities(session_id)
            public_output = trace[0].get("result", redact_secrets(click_result))
            context = session.get("execution_context")
            return {
                "session_id": session_id,
                "status": "completed" if succeeded else "failed",
                "success": succeeded,
                "trace_index": trace_index,
                "requested_tool": tool_name,
                "tool_name": "click_marked_element",
                "output": public_output,
                "result": public_output,
                "trace": trace,
                "browser_launched": bool(
                    getattr(context, "browser_launched", page is not None)
                ),
                "verification": {
                    "status": verification.status,
                    "passed": verification.passed,
                    "reason": verification.reason,
                    "evidence": verification.evidence,
                },
            }
        if entry is None:
            # The structured mount path seeds the registry from structured
            # (api/mcp/graphql/...) tools only; a DOM/AXTree tool the
            # policy/route legitimately selects (e.g. a form field on a page
            # that also exposes a structured API surface) was never compiled
            # into the seed, so it is absent even though it would register
            # cleanly. If a live browser enclave is available, compile the
            # current page's AXTree once (refresh_schemas seeds the DOM tools
            # and re-syncs the registry) and retry resolution before failing.
            if await self._escalate_dom_registry(session_id, session):
                registry = session.get("capability_registry")
                if isinstance(registry, CapabilityRegistry):
                    entry = (
                        registry.get(tool_name)
                        or registry.get(mapped_before_sync)
                        or registry.get(mapped)
                        or registry.get(
                            self.sdk._resolve_capability_tool_name_via_h8_id_map(
                                session, domain, tool_name
                            )
                        )
                    )
        if entry is None and "read_web_page" in {
            tool_name,
            mapped_before_sync,
            mapped,
        }:
            # The universal read primitive (read_web_page / action web_read) is
            # surfaced on EVERY structured mount (_with_universal_read_tool) but
            # is a UNIVERSAL capability, not a discovered site tool, so it is
            # never seeded into the per-site capability_registry. Without this it
            # could not execute -- and the multi-source completion gate and the
            # repeated-read redirect that BOTH steer a stuck read to it failed
            # with "not registered" (observed live: C6 redirected to Wikipedia 4x,
            # every call KeyError'd). Execute it directly through the
            # ActionExecutor, which always handles web_read browserlessly (via the
            # fetch ladder), exactly as the control primitives are handled
            # regardless of registry listing. Read-only side effect -> auto-
            # authorized; no page needed.
            return await self.sdk.executor.execute(
                None,
                {"action": "web_read", "side_effect": "read"},
                arguments or {},
                session_id,
            )
        if entry is None and "navigate" in {tool_name, mapped_before_sync, mapped}:
            # A browserless (structured) session's ONLY edge to a rendered DOM.
            # `read_web_page` dispatches to FetchLadder.fetch_document, whose
            # rungs are (cache, static, reader_proxy) BY CONTRACT -- the browser
            # rung is not reachable from it -- and the static rung returns None
            # for any JS-only shell. Without this, a JS-rendered page is
            # permanently unreachable from a structured mount whatever the driver
            # does, and a value that only exists after typing is unreachable by
            # definition.
            #
            # `entry is None` scopes this EXACTLY to the browserless case: on a
            # session with a live page, refresh_schemas seeds head4's navigate
            # helper into the registry, so this never fires and the executor's
            # in-page navigate keeps handling it unchanged.
            #
            # Unlike the read_web_page bypass above, this CANNOT return before the
            # EXECUTE event below: a mounted session rests at READY, whose legacy
            # projection is DISCOVERING, and the legacy navigate begins with
            # transition_state(DISCOVERING) -- which is not a valid transition
            # from 'discovering'. Falling through to the shared EXECUTE moves it
            # to EXECUTING first, from which the whole legacy chain is legal.
            url = str((arguments or {}).get("url") or "").strip()
            if not url:
                return {"success": False, "error": "navigate requires a 'url' argument"}
            runtime = session.get("runtime")
            if runtime is not None and runtime.snapshot().state is LifecycleState.READY:
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.EXECUTE)
            try:
                nav_result = await self.navigate(session_id, url)
            except Exception as exc:  # noqa: BLE001 - a refused promotion is a failed step, never a crash
                return {
                    "session_id": session_id,
                    "status": "failed",
                    "success": False,
                    "requested_tool": tool_name,
                    "tool_name": "navigate",
                    "error": f"navigate to {url} failed: {exc}",
                }
            # The trace is what makes the promotion VISIBLE to the agent loop: it
            # classifies a step by trace[0]["action"], and only a nav-class step
            # triggers the settle+recompile that replaces mounted["tools"] with
            # the rendered page's catalog. Without it the driver opens a browser
            # and is still shown the pre-promotion structured menu.
            trace = self.sdk._safe_trace([
                {
                    "tool": "navigate",
                    "action": "navigate",
                    "args": {"url": url},
                    "result": nav_result,
                    "status": "success",
                    "timestamp_ns": time.time_ns(),
                }
            ])
            self.sdk._sync_session_capabilities(session_id)
            public_output = trace[0].get("result", redact_secrets(nav_result))
            return {
                "session_id": session_id,
                "status": "completed",
                "success": True,
                "requested_tool": tool_name,
                "tool_name": "navigate",
                "output": public_output,
                "result": public_output,
                "trace": trace,
                "browser_launched": True,
            }
        if entry is None:
            raise KeyError(
                f"Capability {tool_name!r} is not registered in session {session_id!r}"
            )
        runtime = session.get("runtime")
        if runtime is not None and runtime.snapshot().state is LifecycleState.READY:
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.EXECUTE)
        started_at_ns = time.time_ns()
        trace_index = (
            requested_trace_index
            if isinstance(requested_trace_index, int)
            and not isinstance(requested_trace_index, bool)
            and requested_trace_index >= 0
            else int(session.get("_standalone_trace_index", 0))
        )
        transfer = session.get("file_transfer")
        set_active_trace = getattr(transfer, "set_active_trace", None)
        if callable(set_active_trace):
            set_active_trace(trace_index, started_at_ns)
        try:
            result = await self.sdk._execute_registry_entry(
                session_id,
                session,
                entry,
                arguments or {},
            )
        except BaseException:
            try:
                if (
                    runtime is not None
                    and runtime.snapshot().state is LifecycleState.EXECUTING
                ):
                    await self.sdk.kernel.apply_event(
                        session_id,
                        LifecycleEvent.READY,
                    )
            except Exception:
                pass
            raise
        if requested_trace_index is None:
            session["_standalone_trace_index"] = trace_index + 1
        # A financial/destructive/MFA gate returns a pending_human (or blocked)
        # result from execute(); preserve that status + its pending_action so the
        # agent loop pauses the run for a human. The "completed"/"failed"
        # projection built below OVERWRITES status, which flattened a real pause
        # to "failed" -- so the loop's `status == "pending_human"` check never
        # matched and the run walked straight past a checkout/finalize gate
        # (the C24 negative control) to no_route instead of pausing.
        if isinstance(result, dict) and result.get("status") in ("pending_human", "blocked"):
            if (
                runtime is not None
                and runtime.snapshot().state is LifecycleState.EXECUTING
            ):
                try:
                    await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
                except Exception:  # noqa: BLE001 - FSM best-effort; the pause still surfaces
                    pass
            result.setdefault("session_id", session_id)
            result.setdefault("requested_tool", tool_name)
            result.setdefault("tool_name", entry.descriptor.name)
            # Preserve the nested "result" projection callers read for the error
            # payload (e.g. denied["result"]["error"]["code"] == "approval_required"),
            # which the normal return path below also exposes.
            result.setdefault(
                "result", {k: v for k, v in result.items() if k != "result"}
            )
            return result
        succeeded = self._result_succeeded(result)
        meta = binding_execution_metadata(entry.binding)
        trace_arguments = dict(arguments or {})
        action = str(meta.get("action") or "")
        if action in {"click", "id_click"} and not any(
            trace_arguments.get(key)
            for key in ("target", "target_name", "name", "label", "text")
        ):
            target_name = str(meta.get("target_name") or "").strip()
            if target_name:
                trace_arguments["target"] = target_name
        trace = self.sdk._safe_trace(
            [
                {
                    "tool": entry.descriptor.name,
                    "action": action,
                    "args": trace_arguments,
                    "result": result,
                    "status": "success" if succeeded else "failed",
                    "timestamp_ns": started_at_ns,
                }
            ]
        )
        verification = self.sdk.verifier.verify(trace)
        if not verification.passed:
            session.setdefault("events", []).append(
                {
                    "source": "verifier",
                    "event": "verification_failed",
                    "reason": verification.reason,
                }
            )
        if runtime is not None and runtime.snapshot().state is LifecycleState.EXECUTING:
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.VERIFY)
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
        self.sdk._sync_session_capabilities(session_id)
        plan = self._public_plan(session)
        context = session.get("execution_context")
        public_context = (
            context.to_metadata()
            if context is not None and hasattr(context, "to_metadata")
            else None
        )
        public_output = trace[0].get("result", redact_secrets(result))
        catalog = self._catalog(session)
        return {
            "session_id": session_id,
            "status": "completed" if succeeded else "failed",
            "success": succeeded,
            "trace_index": trace_index,
            "catalog": catalog,
            "catalog_id": catalog["catalog_id"],
            "capabilities": catalog["capabilities"],
            "capability_id": entry.descriptor.capability_id,
            "requested_tool": tool_name,
            "tool_name": entry.descriptor.name,
            "route": {
                "capability_id": entry.descriptor.capability_id,
                "capability_name": entry.descriptor.name,
            },
            "output": public_output,
            "result": public_output,
            "trace": trace,
            "tools_generated": (
                len(registry) if isinstance(registry, CapabilityRegistry) else 0
            ),
            "api_first": not bool(getattr(context, "browser_launched", False)),
            "browser_launched": bool(getattr(context, "browser_launched", False)),
            "execution_context": public_context,
            "route_plan": plan,
            "verification": {
                "status": verification.status,
                "passed": verification.passed,
                "reason": verification.reason,
                "evidence": verification.evidence,
            },
            "fallbacks": plan.get("runtime_fallbacks", []),
        }

    @staticmethod
    def _result_succeeded(result: dict[str, Any]) -> bool:
        return result.get("success") is not False and result.get("isError") is not True

    def _resolve_policy(self, policy: Any) -> Any:
        """Return the execution policy for the agent loop.

        When no explicit policy is given and an LLM key is configured, build the
        default LLM-driven policy -- the intended autonomous behavior ("a human
        gives a direction, the AI does the rest"). With no key, return ``None``
        so the loop falls back to the deterministic static route walk, keeping
        the no-key path (and CI byte-identity) byte-for-byte unchanged.
        """
        if policy is not None:
            return policy
        from ..llm_policy import LLMPolicy, has_llm_key

        vault = getattr(self.sdk, "vault", None)
        if not has_llm_key(vault):
            return None
        try:
            return LLMPolicy(vault=vault)
        except Exception:  # noqa: BLE001 - never let policy construction crash a run
            logger.warning(
                "orchestrator: has_llm_key() is true but LLMPolicy init failed; "
                "falling back to deterministic static routing."
            )
            return None

    @staticmethod
    def _coerce_fallback_reason(
        value: str | None,
        default: FallbackReason,
    ) -> FallbackReason:
        """Map a carried reason string onto a FallbackReason, else *default*."""
        if value is None:
            return default
        try:
            return FallbackReason(value)
        except ValueError:
            return default

    @staticmethod
    def _browser_nav_error_status_reason(
        exc: "BrowserNavigationError",
    ) -> tuple[str, str, bool]:
        """Classify a BrowserNavigationError into (status, stop_reason, blocked).

        A challenge / pending-human payload blocks for a human; anything else
        is a failed navigation. The carried ActionExecutor ``fallback_reason``
        becomes the stop_reason so the caller sees the genuine cause.
        """
        payload = exc.result
        reason = str(payload.get("fallback_reason") or "navigation_failed")
        payload_status = payload.get("status")
        if payload_status in {"pending_human", "blocked"} or payload.get("pending_human"):
            return "blocked", reason, True
        return "failed", reason, False

    def _browser_nav_error_run_result(
        self,
        req: "RunRequest",
        exc: "BrowserNavigationError",
    ) -> dict[str, Any]:
        """Build a typed run result for a browser-mount navigation failure."""
        status, reason, _blocked = self._browser_nav_error_status_reason(exc)
        return merge_legacy_run_result(
            req,
            {
                "session_id": None,
                "status": status,
                "stop_reason": reason,
                "steps": 0,
                "trace": [],
                "results": [],
                "catalog_id": None,
                "route_plan": {},
                "browser_launched": True,
                "verification": None,
                "error": {"type": reason, "message": str(exc)},
            },
            run_id=str(uuid.uuid4()),
        )

    def _egress_denied_run_result(
        self,
        req: "RunRequest",
        exc: EgressDenied,
    ) -> dict[str, Any]:
        """Build a typed run result for an egress/SSRF denial that escaped below.

        THE BOUND: a denial must stay VISIBLE and TYPED. Never a silent success
        (no answer is synthesised, `steps` is 0, the status is `blocked`) and
        never an untyped generic failure -- the caller has to be able to tell
        "Hydra refused this on policy grounds" from "the site was down", so the
        stop_reason is `policy_denied` (never `navigation_failed`) and the whole
        ``EgressDecision`` plus ``egress_denial_hint``'s remediation travel with
        it. Trading the crash for silence would be strictly worse than the crash.

        ``browser_launched=False``, deliberately and falsifiably: every denial
        raised INSIDE a live browser is already wrapped into a
        ``BrowserNavigationError`` by H5/ActionExecutor before it can reach here
        (action_executor.py:2569, sdk.py:2067), so a raw ``EgressDenied``
        arriving at this seam came from the browserless acquisition tiers -- the
        domain-root scout, robots, or the fetch ladder. Claiming a browser
        launched, as the navigation-failure sibling above does, would be a claim
        this path cannot support.
        """
        failure = _egress_denied_failure(exc)
        decision = exc.decision
        hint = str(failure.get("hint") or "")
        message = (
            "Egress policy denied the request "
            f"({decision.detail or decision.reason.value})"
        )
        return merge_legacy_run_result(
            req,
            {
                "session_id": None,
                "status": failure["status"],
                "stop_reason": failure["fallback_reason"],
                "steps": 0,
                "trace": [],
                "results": [],
                "catalog_id": None,
                "route_plan": {},
                "browser_launched": False,
                "verification": None,
                "policy": failure["policy"],
                "hint": hint,
                "error": {
                    "type": failure["fallback_reason"],
                    "message": f"{message}. {hint}".strip() if hint else message,
                },
            },
            run_id=str(uuid.uuid4()),
        )

    async def _configure_file_transfers(
        self,
        session_id: str,
        request: RunRequest,
    ) -> None:
        """Install one run-scoped upload allowlist and browser download sink."""
        if not request.attachments and request.download_dir is None:
            return
        from .file_transfer import FileTransferManager

        session = self.sdk.kernel.sessions.get(session_id)
        if not isinstance(session, dict):
            raise ValueError(f"Session {session_id} not found")
        transfer = FileTransferManager(request.attachments, request.download_dir)
        session["file_transfer"] = transfer
        # THE ARTIFACT THE GOAL ASKED FOR, derived ONCE per run. The derivation
        # already exists and already rejects the wrong artifact -- but only at
        # answer-grounding time, silently, so the run knew a zip was not the
        # requested pdf and told the driver nothing, which is why it clicked
        # download three more times. Stashed here so the executor can say it at
        # the moment the file lands.
        try:
            from ..llm_policy import _goal_expected_file_suffixes

            session["expected_download_suffixes"] = _goal_expected_file_suffixes(
                request.goal or ""
            )
        except Exception:  # noqa: BLE001 - an undeclared expectation is not a failure
            session["expected_download_suffixes"] = set()
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None) if enclave is not None else None
        if page is not None:
            await transfer.install(page)

    async def _drain_file_transfers(self, session_id: str) -> dict[str, Any]:
        session = self.sdk.kernel.sessions.get(session_id)
        transfer = session.get("file_transfer") if isinstance(session, dict) else None
        if transfer is None:
            return {"browser_downloads": []}
        try:
            timeout = max(
                0.0,
                float(
                    getattr(
                        getattr(self.sdk, "config", None),
                        "download_drain_timeout_seconds",
                        30.0,
                    )
                ),
            )
        except (TypeError, ValueError):
            timeout = 30.0
        drain = getattr(transfer, "drain", None)
        if callable(drain):
            await drain(timeout)
        artifacts = getattr(transfer, "artifacts", None)
        value = artifacts() if callable(artifacts) else None
        return value if isinstance(value, dict) else {"browser_downloads": []}

    async def _fan_out(
        self,
        req: "RunRequest",
        goal: str,
        policy: Any,
        destinations: list[str],
        *,
        budget: float | None,
        wall_deadline: float | None,
        route_summary_extra: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Run the goal ONCE PER destination, isolated and concurrent, then merge.

        Each sub-run gets its own mounted session, its own step budget and its own
        evidence window -- which is what makes the composition work. Sharing one
        context across N sources is what produced the live R01 failure: nine
        evidence blocks fair-shared into one 12,000-char window left ~1,300 chars
        each, so every block was nav chrome rather than the value.

        A FRESH policy per sub-run, deliberately: `_agent_loop`'s `finally` calls
        `policy.aclose()`, so a shared policy would let the first sub-run to finish
        kill the keyless claude-code subprocess out from under the others, and
        sub-runs of one fan-out share a goal string and would collide on
        `LLMPolicy._steered_uncovered[goal]`.

        `wall_deadline` is shared and absolute -- the caller asked for one total
        wall budget, not one per source. `max_steps` is per sub-run, bounded by the
        resolver's cap of 3 destinations.
        """
        browser_gate = asyncio.Semaphore(_MAX_CONCURRENT_BROWSER_MOUNTS)

        async def _one(url: str) -> dict[str, Any] | BaseException:
            try:
                return await self._run_one_destination(
                    dataclasses.replace(req, target=url),
                    goal,
                    self._resolve_policy(policy),
                    budget=budget,
                    wall_deadline=wall_deadline,
                    alternate_urls=[],
                    route_summary_extra=None,
                    browser_gate=browser_gate,
                )
            except BaseException as exc:  # noqa: BLE001 - a dead source must not kill the others
                return exc

        logger.info("fanning out %d destinations for this goal", len(destinations))
        outcomes = await asyncio.gather(*(_one(url) for url in destinations))
        # THE MERGED RESULT GOES THROUGH THE SAME TAIL AS A SINGLE-DESTINATION
        # ONE. Without this the fan-out stamped `verified_success` off sub-run
        # STATUS alone -- see `_apply_run_tail_guards` for the measured run.
        return _apply_run_tail_guards(
            await self._merge_sub_runs(
                goal, destinations, list(outcomes), route_summary_extra
            ),
            goal,
        )

    async def _merge_sub_runs(
        self,
        goal: str,
        destinations: list[str],
        outcomes: list[Any],
        route_summary_extra: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Combine per-destination results into ONE answer, naming what failed.

        Deliberately reuses the existing composer rather than inventing a merge:
        `_collect_synthesis_evidence` already yields one block per SOURCE keyed by
        url, `_evidence_source_label` already attributes by host, and
        `_fit_evidence_window` already fair-shares -- so pooling the histories and
        calling `_synthesize_answer_from_evidence` is the whole merge.

        A sub-run that failed is NAMED, not swallowed and not fatal: two answerable
        sources out of three is the live R01 shape, and discarding them to report a
        clean failure is the all-or-nothing behaviour already fixed in synthesis.
        """
        merged_history: list[dict[str, Any]] = []
        merged_trace: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        steps = 0
        browser_launched = False
        verifications: list[Any] = []

        for url, outcome in zip(destinations, outcomes, strict=True):
            if isinstance(outcome, BaseException) or not isinstance(outcome, dict):
                failed.append({"url": url, "error": str(outcome)[:300]})
                continue
            if str(outcome.get("status") or "") in {"failed", "blocked"}:
                failed.append({
                    "url": url,
                    "error": str(outcome.get("error") or outcome.get("stop_reason") or "")[:300],
                })
            merged_history.extend(
                entry for entry in (outcome.get("results") or []) if isinstance(entry, dict)
            )
            merged_trace.extend(
                entry for entry in (outcome.get("trace") or []) if isinstance(entry, dict)
            )
            steps += int(outcome.get("steps") or 0)
            browser_launched = browser_launched or bool(outcome.get("browser_launched"))
            if outcome.get("verification") is not None:
                verifications.append(outcome["verification"])

        answer: str | None = None
        # THE SUB-RUNS' ANSWERS FIRST. MEASURED 2026-09-02 (OB07, twice): each
        # sub-run reached a GROUNDED synthesized answer -- four of them, 664-1211
        # chars, in the logged trail -- and the merge below ignored them,
        # synthesized over both whole histories, got nothing, and fell to
        # `_derive_multisource_answer`'s "From <url>: excerpt" juxtaposition,
        # which the dump guard then refused: 20-29 steps, 474-489 s,
        # no_answer_found, with both values already stated. Two grounded
        # sentences ARE the composed answer to a two-part question.
        sub_answers = _answered_sub_runs(destinations, outcomes)
        if sub_answers:
            if len(sub_answers) == 1:
                answer = sub_answers[0][1]
            else:
                as_evidence = [
                    {"tool": "sub_run", "success": True, "args": {"url": url}, "content": text}
                    for url, text in sub_answers
                ]
                answer = await self._synthesize_answer_from_evidence(goal, as_evidence)
                if not (isinstance(answer, str) and answer.strip()):
                    answer = " ".join(text.strip() for _, text in sub_answers)
        elif merged_history:
            answer = await self._synthesize_answer_from_evidence(goal, merged_history)
            if not (isinstance(answer, str) and answer.strip()):
                answer = _derive_multisource_answer(goal, merged_history)
            if not (isinstance(answer, str) and answer.strip()):
                answer = _derive_answer_from_evidence(merged_history)
        if isinstance(answer, str) and answer.strip() and merged_history:
            # Only when synthesis DECLINED does raw content stand in as the
            # answer, so only then can it be a dump. A merged answer that
            # synthesis actually composed is left alone however long it is --
            # compressing that would shred a legitimately detailed multi-source
            # reply.
            merged_history[-1]["answer"] = answer.strip()
        else:
            stand_in = str(merged_history[-1].get("answer") or "") if merged_history else ""
            tidied = _finalize_answer(stand_in, goal)
            if tidied and merged_history:
                merged_history[-1]["answer"] = tidied

        route_plan: dict[str, Any] = dict(route_summary_extra or {})
        if failed:
            route_plan["failed_destinations"] = failed
        succeeded = [
            url for url, outcome in zip(destinations, outcomes, strict=True)
            if isinstance(outcome, dict)
            and str(outcome.get("status") or "") not in {"failed", "blocked"}
        ]
        return merge_legacy_run_result(
            RunRequest(goal=goal, target=destinations[0] if destinations else None),
            {
                "session_id": None,
                # Any source answered is a run that did work. The failures are
                # named above and in the answer, never hidden behind a clean
                # terminal -- and never allowed to discard the sources that worked.
                "status": "completed" if succeeded else "failed",
                "stop_reason": "verified_success" if succeeded else "no_route",
                "steps": steps,
                "trace": merged_trace,
                "results": merged_history,
                "catalog_id": None,
                "route_plan": route_plan,
                "destinations": tuple(destinations),
                "browser_launched": browser_launched,
                # Conservative: `_map_legacy_status` promotes a run to VERIFIED on
                # this alone, so one failed verification must sink the claim.
                "verification": (
                    {"passed": all(
                        isinstance(v, dict) and v.get("passed") is True for v in verifications
                    )}
                    if verifications
                    else None
                ),
            },
            run_id=str(uuid.uuid4()),
        )

    async def _run_one_destination(
        self,
        req: "RunRequest",
        goal: str,
        policy: Any,
        *,
        budget: float | None,
        wall_deadline: float | None,
        alternate_urls: list[str],
        route_summary_extra: dict[str, Any] | None,
        browser_gate: "asyncio.Semaphore | None" = None,
    ) -> dict[str, Any]:
        """Mount ONE destination and drive the goal on it, to a typed result.

        Extracted verbatim from `run` so a goal that resolved several
        destinations can execute this whole pipeline once PER destination,
        concurrently and in isolation, instead of mounting the primary and
        keeping the rest as metadata. Every recovery this owns -- the mount
        wall-budget timeout, the navigation-failure degrade, the
        alternate-destination retry, the profile escalation -- is therefore
        per-destination, which is what makes a sub-run independent.

        `wall_deadline` is ABSOLUTE and deliberately shared by every sub-run:
        the caller asked for one total wall budget, not one per source.
        """
        try:
            # probe="off": the run() agent loop DRIVES the browser itself, so the
            # blocking browser-as-scout probe (up to probe_default_budget_seconds,
            # ~30s) is pure redundant cold-start overhead here -- it delayed the
            # agent's first action by ~30s and tipped heavy-page runs
            # (C10/C11/C17d) over their budget. The agent explores as it acts.
            # THE GATE IS ACQUIRED HERE, and until now it never was anywhere.
            # `_MAX_CONCURRENT_BROWSER_MOUNTS = 2` and the semaphore `_fan_out`
            # builds from it were created, passed down and bound to this
            # parameter without a single `async with` or `.acquire()` in the
            # package -- so a fan-out over N destinations mounted N browsers at
            # once and the declared limit had never once applied.
            #
            # AROUND THE MOUNT ONLY. Holding it for a sub-run's whole life would
            # serialise the fan-out and destroy the concurrency that makes it
            # worth doing; the expensive, memory-hungry, contention-prone part
            # is bringing a browser up, not driving it afterwards.
            #
            # The wait counts inside `budget * _MOUNT_BUDGET_SHARE` on purpose:
            # a sub-run that cannot get a slot in its mount allowance fails the
            # same fail-closed way a slow mount does, rather than waiting
            # unbounded while the shared wall deadline runs down.
            async with browser_gate or contextlib.nullcontext():
                mount_call = self.mount(req.target, goal=goal, probe="off")
                if budget is not None:
                    # The share is of the ORIGINAL budget; a sub-run mounting late
                    # in a fan-out must not be given more than the deadline has left.
                    mounted = await asyncio.wait_for(
                        mount_call,
                        timeout=_bounded_by_deadline(budget * self._MOUNT_BUDGET_SHARE, wall_deadline),
                    )
                else:
                    mounted = await mount_call
        except (asyncio.TimeoutError, TimeoutError):
            # Same fail-closed contract as a navigation failure: a typed result
            # carrying the ActionExecutor failure shape, never a bare hang.
            return _guard_run_answer(self._browser_nav_error_run_result(
                req,
                BrowserNavigationError(
                    {
                        "status": "failed",
                        "success": False,
                        "error": (
                            "mount timed out"
                            if budget is None
                            else (
                                f"mount exceeded its {self._MOUNT_BUDGET_SHARE:.0%} "
                                f"share of the {budget:g}s wall budget (raise "
                                "wall_budget_seconds for heavy pages)"
                            )
                        ),
                        "fallback_reason": "mount_wall_budget_exhausted",
                    }
                ),
            ), goal)
        except EgressDenied as exc:
            # THE THIRD WAY MOUNT CAN FAIL, and the one this seam never covered.
            # `EgressDenied` is a plain `RuntimeError` (egress.py:161), so it
            # matched neither clause above and neither the `asyncio.TimeoutError`
            # that `mount()` catches -- it went straight out through `run()`,
            # past a comment three lines down promising exactly the opposite.
            # MEASURED: `grep -c EgressDenied` over this file returned 0.
            #
            # Reproduced live: `head1_scout._fetch_root_advertised_specs` fetched
            # a third-party `.json` url a page merely MENTIONED, the host did not
            # resolve, and `EgressDenied(DNS_FAILURE)` killed the whole run. That
            # source now guards its own smallest unit of work -- this is the
            # durable half, so the NEXT raiser cannot escape the same way.
            #
            # Deliberately NOT routed into the wall-recovery ladder below.
            # Measured: with `fallback_reason="policy_denied"` and no HTTP
            # status, `_looks_walled` and `_primary_failed_at_the_door` both
            # answer False, so the ladder would be dead code that merely LOOKS
            # like recovery -- and if a rung ever did serve, the refusal would
            # disappear from the result and become an invisible success. An
            # INCIDENTAL denial is the sub-fetch's own job to swallow; this seam
            # is the last-resort net that names the refusal instead of laundering
            # it, and keeps the next incidental raiser findable in one log line.
            logger.warning(
                "run: egress policy denied %s (%s) during mount of %s; failing "
                "closed to a typed blocked/policy_denied result instead of "
                "propagating a raw exception out of run()",
                exc.decision.url or "<url>",
                exc.decision.reason.value,
                getattr(req, "target", None),
            )
            return _guard_run_answer(
                self._egress_denied_run_result(req, exc), goal
            )
        except BrowserNavigationError as exc:
            # A browser mount whose H5 navigation failed (challenge, robots,
            # egress, transport) must degrade to a TYPED run result carrying
            # the ActionExecutor's failure shape -- never an uncaught raise out
            # of run() (plan.md 2A.1: fail closed). mount() is outside the
            # agent loop's own per-call guard, so this seam owns that classify.
            nav_failed = self._browser_nav_error_run_result(req, exc)
            # Cheapest recovery first: a compare-across-platforms goal already has
            # other destinations, so try those before paying for a profile browser.
            if alternate_urls and self._primary_failed_at_the_door(nav_failed):
                async def _attempt(url: str) -> dict[str, Any]:
                    alt_req = dataclasses.replace(req, target=url)
                    mounted_a = await self.mount(url, goal=goal, probe="off")
                    sid = str(mounted_a["session_id"])
                    await self._configure_file_transfers(sid, alt_req)
                    return await self._agent_loop(
                        sid, mounted_a, goal, alt_req.max_steps,
                        self._resolve_policy(policy), req=alt_req,
                        wall_deadline=wall_deadline,
                    )

                nav_failed = await self._try_alternate_destinations(
                    nav_failed, alternate_urls, _attempt
                )
            # A WALL is not the end of the goal. The site's own public API is
            # usually open when its human page is not, and Hydra can already
            # fetch it -- measured, the walled Stack Overflow page returned a
            # challenge interstitial while api.stackexchange.com served
            # `{"count":2219381}` to the same ladder, and the run still ended at
            # zero steps. Tried BEFORE the profile browser because it costs one
            # policy call and one GET against a browser launch, and unlike the
            # profile it needs nothing configured.
            kind = wall_kind(nav_failed)
            if kind is not None and kind != WALL_RATE_LIMIT:
                # READ THE SITE THE GOAL NAMED, before substituting another one.
                # The browser was refused; the browserless ladder often is not
                # -- measured, Cambridge Dictionary 403s the browser and serves
                # 36,739 chars through reader_proxy. Without this the recovery
                # answered a Cambridge question from api.dictionaryapi.dev.
                # Cheapest step in the chain: one ladder call, nothing
                # configured, and it beats both the alternates and the profile.
                same_site = (
                    await _browserless_read_of_same_site(
                        self.sdk, str(getattr(req, "target", "") or ""), goal=goal
                    )
                    if not _out_of_time(wall_deadline) else None
                )
                # ...but only when it actually read something the goal is after.
                # MEASURED on OB01: the browser mount is refused, this rescue
                # returns 13,563 chars -- sec.gov's FRONT PAGE, 124 links, of
                # which `retain_value_lines` keeps a "Published Time" header and
                # a link to Proposed Rules -- and returning it here pre-empted
                # `_api_fallback_for_wall` on the very next line, which serves
                # the answer from data.sec.gov.
                #
                # `_read_carries_no_sought_value` is the owner of this question,
                # not `_api_payload_answers`: the latter calls any string with
                # 3+ markdown links chrome, and the Cambridge Dictionary page
                # this rescue exists for has 160 of them, so gating on it would
                # trade one class for another. A prose goal implies no typed
                # value and stays exempt, so Cambridge still wins here.
                if same_site is not None and not _read_carries_no_sought_value(
                    same_site, goal
                ):
                    return await self._run_result_from_api_fallback(
                        req, goal, same_site, nav_failed
                    )
                served = (
                    await _api_fallback_for_wall(
                        self.sdk, goal, str(getattr(req, "target", "") or ""),
                        propose_api_url=self._propose_api_url,
                    )
                    if not _out_of_time(wall_deadline) else None
                )
                if served is not None:
                    return await self._run_result_from_api_fallback(
                        req, goal, served, nav_failed
                    )
            elif kind == WALL_RATE_LIMIT:
                # A RATE LIMIT IS "COME BACK LATER", NOT "NOT YOU". The same-site
                # browserless read below asks the very host that just asked us to
                # wait, and egress then pays the limiter's bounded wait again --
                # MEASURED on wayfair (2026-09-02): 68-155 s across every rung and
                # no answer. Skip the rungs that re-ask this host; the API guess
                # may still serve if it lives elsewhere, and the archive (another
                # host) is still tried below. The result is stamped so a caller
                # sees a retry-later, not a refusal: BLOCKED means do-not-retry,
                # and a 429 is the opposite.
                _stamp_rate_limited(nav_failed)
                logger.info(
                    "wall: %s rate-limited the door (429); skipping same-host rungs",
                    str(getattr(req, "target", "") or ""),
                )
                served = (
                    await _api_fallback_for_wall(
                        self.sdk, goal, str(getattr(req, "target", "") or ""),
                        propose_api_url=self._propose_api_url,
                        avoid_host=_entry_host({"args": {"url": str(getattr(req, "target", "") or "")}}),
                    )
                    if not _out_of_time(wall_deadline) else None
                )
                if served is not None:
                    return await self._run_result_from_api_fallback(
                        req, goal, served, nav_failed
                    )
            # An anti-bot 403 lands HERE, not in the loop -- the mount itself is
            # refused, so the run never reaches the escalation check below.
            # Measured live on C18, which returned in 26.5s having never tried the
            # logged-in profile. This is the case escalation exists for.
            if self._should_escalate_to_profile(nav_failed) and not _out_of_time(wall_deadline):
                nav_failed = await self._escalate_once(
                    nav_failed,
                    self._profile_retry(req, goal, policy, wall_deadline),
                )
            # LAST RESORT, and last for a reason. Every LIVE route is now spent
            # -- the browserless read of the site itself, the site's own API,
            # and the logged-in profile browser -- and the page is STILL walled.
            # Only here is a dated snapshot better than no answer at all.
            #
            # `_looks_walled` is asked again rather than reusing the earlier
            # verdict because the escalation above may have GOT THROUGH, and a
            # run that succeeded live must never be handed a stale copy.
            if _looks_walled(nav_failed):
                served = (
                    await _archived_copy_of(
                        self.sdk, str(getattr(req, "target", "") or "")
                    )
                    if not _out_of_time(wall_deadline) else None
                )
                if served is not None:
                    return await self._run_result_from_api_fallback(
                        req, goal, served, nav_failed
                    )
            return _guard_run_answer(nav_failed, goal)
        session_id = str(mounted["session_id"])
        await self._configure_file_transfers(session_id, req)
        # Show the driver the OTHER platforms the resolver found, so a
        # compare-across-platforms goal can actually compare (see
        # _offer_alternate_destinations).
        self._offer_alternate_destinations(mounted.get("tools") or [], alternate_urls)
        # ...and let the session actually reach them: it is scoped to the primary's
        # origin, so every alternate would otherwise be refused as cross-origin.
        _sess = self.sdk.kernel.sessions.get(session_id)
        if isinstance(_sess, dict):
            _permit_resolved_destinations(_sess, alternate_urls)
        result = await self._agent_loop(
            session_id, mounted, goal, req.max_steps, self._resolve_policy(policy),
            req=req, wall_deadline=wall_deadline, extra_sources=alternate_urls,
        )
        if route_summary_extra is not None:
            route_plan = result.get("route_plan")
            if isinstance(route_plan, dict):
                route_plan.update(route_summary_extra)
            else:
                result["route_plan"] = dict(route_summary_extra)

        # A run stopped by a CHALLENGE cannot get through by trying harder
        # anonymously -- what gets through is a browser already signed in and
        # already cleared by the site. Retry once inside the logged-in profile,
        # reached over CDP (`cdp_url` already threads end-to-end to the enclave, so
        # this adds no new plumbing to the mount path). Strictly non-worsening:
        # see _escalate_once. Requires an explicitly configured profile, so a run
        # with none behaves exactly as before.
        if self._should_escalate_to_profile(result):
            result = await self._escalate_once(
                result, self._profile_retry(req, goal, policy, wall_deadline)
            )
        _stamp_source_host(result, getattr(req, "target", None))
        # LAST RESORT: the run finished and states no value of the kind the goal
        # asked for. Measured on R14 -- 26 steps paginating github Releases pages
        # that do not contain Flask 0.1 anywhere, while the repository's
        # CHANGES.rst carries both the version and its date. Better retrieval,
        # better pagination and a browser all fail equally there, because the
        # problem is the SOURCE. One policy call and one fetch, checked the same
        # way the walled-page fallback checks its API.
        # Deliberately NOT gated on the wall deadline. I added such a guard on
        # the theory that this hop was turning `completed` runs into
        # `budget_exhausted` ones, then disproved it by measurement -- R08/R09
        # failed identically with the hop disabled entirely. What the guard DID
        # do was block the fallback on every `budget_exhausted` run, which is
        # precisely the run that has found nothing and most needs one more
        # source. One fetch after the deadline beats returning a page dump.
        if _run_came_back_empty(result, goal):
            tried = [
                str((e.get("args") or {}).get("url") or "")
                for e in (result.get("results") or [])
                if isinstance(e, dict) and (e.get("args") or {}).get("url")
            ]
            # RESOLVED ALTERNATES FIRST -- they are free (already ranked, no
            # policy call) and they are the recovery runway A4 accidentally cut.
            # Before A4 the pre-loop sweep read them; removing it was right for a
            # FAN-OUT, where they are the siblings' destinations, but the fan-out
            # only fires for a multi-source goal, so a single-destination run was
            # left with nothing reading them at all. Measured: R09 went from
            # `completed steps=1  "01:08 UTC"` to a five-step link dump, because
            # its primary served a shell and the four other time sites the
            # resolver had already found were never opened.
            #
            # On the fan-out path `alternate_urls` is [] by construction, so this
            # cannot reintroduce a sub-run reading its siblings.
            served = None
            for alternate in alternate_urls or []:
                if str(alternate).rstrip("/") in {t.rstrip("/") for t in tried}:
                    continue
                served = await _better_source_fallback(
                    self.sdk, goal, tried,
                    propose_source_url=_fixed_proposal(alternate),
                )
                if served is not None:
                    break
            if served is None:
                served = await _better_source_fallback(
                    self.sdk, goal, tried, propose_source_url=self._propose_source_url
                )
            if served is not None:
                # Guarded inside `_run_result_from_api_fallback` itself,
                # which BOTH recovery exits share -- see the note there.
                return await self._run_result_from_api_fallback(
                    req, goal, served, result
                )
        # The tail. Reached when no fallback was tried or none was served.
        _guard_run_answer(result, goal)
        return result

    @staticmethod
    def _normalize_run_request(
        goal: Any,
        target: str | None,
        max_steps: int,
        request: "RunRequest | None",
    ) -> tuple[str, "RunRequest"]:
        """(goal, req) from ``run()``'s loose call shapes -- ONE owner.

        A RunRequest passed POSITIONALLY lands in `goal`. Callers do this (the
        wall-budget tests among them) and it worked only because nothing
        downstream treated `goal` as a string -- it was threaded through as an
        opaque value and ended up nested inside another RunRequest. The first
        helper to call `.lower()` on it raised AttributeError from four frames
        away. Normalised once, here, so `goal` is a str for everything after.

        Shared by ``run()``'s fail-closed wrapper and ``_run_impl`` so the
        error path cannot describe a different request from the one that ran.
        """
        if isinstance(goal, RunRequest):
            request = request or goal
            goal = request.goal
        return goal, (request or RunRequest(goal=goal, target=target, max_steps=max_steps))

    async def run(
        self,
        goal: str,
        target: str | None = None,
        max_steps: int = 10,
        policy: Any = None,
        request: "RunRequest | None" = None,
        wall_budget_seconds: float | None = None,
    ) -> dict[str, Any]:
        """The fail-closed boundary. ``_run_impl`` is the run itself.

        plan.md 2A.1 says run() never raises, and the mount seam's own comment
        repeats it -- but that was enforced at INTERIOR exits only, and one
        exception type slipped past every one of them: `EgressDenied` is a plain
        `RuntimeError` (egress.py:161) that matched neither the seam's
        `(asyncio.TimeoutError, TimeoutError)` / `BrowserNavigationError` clauses
        nor `mount()`'s `asyncio.TimeoutError`. `grep -c EgressDenied` over this
        file returned 0.

        Guarding the seam alone would repeat a mistake this codebase has already
        paid for: `_guard_run_answer` was applied at four interior exits and its
        own docstring records what that cost ("SIX returns, not the three I
        guarded by reading the code"), which is why it now also runs at the
        public boundary. Enumerating today's raisers below the seam cannot bind
        tomorrow's, so the promise is kept where it was made. The seam keeps its
        own catch too -- it is the precise, attributable one; this is the net.

        `ValueError` for a bad `max_steps` is a CALLER error, not a run outcome,
        and is deliberately left to propagate exactly as before.
        """
        if isinstance(max_steps, bool) or max_steps < 1:
            raise ValueError("max_steps must be a positive integer")
        # ITEM 63: capture the archive state BEFORE the run, stamp it on the way
        # out. Entry is the only honest instant -- the run saves its own domain
        # profile before it returns, so a snapshot taken at exit reads warm for
        # every run that finished. Both exits below carry it, because both are
        # run RESULTS and warmth conditions either one.
        #
        # The domain comes from the ONE request normalizer: `run()` accepts a
        # RunRequest passed POSITIONALLY (the wall-budget and policy-denial tests
        # call it that way), which leaves the `target` parameter None while the
        # real destination sits on the request.
        _goal_text, _entry_req = self._normalize_run_request(
            goal, target, max_steps, request
        )
        _entry_target = _entry_req.target or ""
        _entry_domain = (
            urllib.parse.urlparse(_entry_target).netloc or _entry_target
        )
        archive_state = archive_state_snapshot(self.sdk, _entry_domain)
        try:
            return stamp_archive_state(
                await self._run_impl(
                    goal,
                    target,
                    max_steps=max_steps,
                    policy=policy,
                    request=request,
                    wall_budget_seconds=wall_budget_seconds,
                ),
                archive_state,
            )
        except EgressDenied as exc:
            goal_text, req = self._normalize_run_request(
                goal, target, max_steps, request
            )
            logger.warning(
                "run: egress policy denied %s (%s); failing closed to a typed "
                "blocked/policy_denied result instead of raising out of run()",
                exc.decision.url or "<url>",
                exc.decision.reason.value,
            )
            # Through the same answer guard as every other exit -- a direct
            # `orchestrator.run()` caller does not pass `sdk.run`'s public
            # boundary, so this exit owns its own guard rather than assuming one.
            return stamp_archive_state(
                _guard_run_answer(
                    self._egress_denied_run_result(req, exc), goal_text
                ),
                archive_state,
            )

    async def _run_impl(
        self,
        goal: str,
        target: str | None = None,
        max_steps: int = 10,
        policy: Any = None,
        request: "RunRequest | None" = None,
        wall_budget_seconds: float | None = None,
    ) -> dict[str, Any]:
        if isinstance(max_steps, bool) or max_steps < 1:
            raise ValueError("max_steps must be a positive integer")
        goal, req = self._normalize_run_request(goal, target, max_steps, request)
        route_summary_extra: dict[str, Any] | None = None
        #: Other destinations the resolver picked for a compare-across-platforms
        #: goal. Used when the primary refuses us at the door (see
        #: _try_alternate_destinations); previously recorded as metadata only.
        alternate_urls: list[str] = []
        if req.target is None:
            from .target_resolver import TargetResolver

            try:
                # Guard the resolver as a whole -- not just its individual
                # sub-steps (each of which already swallows its own
                # exceptions and degrades to the next source internally).
                # This also covers ``DestinationCandidate`` construction and
                # its ``__post_init__`` invariants (capability_confidence
                # range, ``_origin_only``/``normalize_origin`` parsing,
                # credential scrubbing) plus ``_explicit_candidate``/ranking/
                # clarification-building -- all of which run inside
                # ``resolve()`` with no per-call guard of their own. Any of
                # those raising (e.g. a malformed session target string, an
                # odd H8 memory domain, a future field violating a
                # ``__post_init__`` invariant) must degrade the same way the
                # rest of this function already does, never propagate a raw
                # exception out of ``run()`` (plan.md 2A.1: fail closed).
                outcome = await TargetResolver().resolve(goal, sdk=self.sdk, request=req)
            except Exception as exc:  # noqa: BLE001 - never let goal-only
                # destination resolution crash a run; degrade to the same
                # typed "blocked"/"target_required" result already returned
                # for the no-candidates case.
                logger.warning(
                    "orchestrator: TargetResolver.resolve() raised %s during "
                    "goal-only resolution; failing closed to "
                    "blocked/target_required instead of propagating.",
                    exc.__class__.__name__,
                )
                return merge_legacy_run_result(
                    req,
                    {
                        "session_id": None,
                        "status": "blocked",
                        "stop_reason": "target_required",
                        "steps": 0,
                        "trace": [],
                        "results": [],
                        "catalog_id": None,
                        "route_plan": {},
                        "browser_launched": False,
                        "verification": None,
                        "error": {
                            "type": "target_required",
                            "message": (
                                "goal-only destination resolution failed "
                                f"({exc.__class__.__name__}); target_required"
                            ),
                        },
                    },
                    run_id=str(uuid.uuid4()),
                )

            if outcome.no_candidates:
                return merge_legacy_run_result(
                    req,
                    {
                        "session_id": None,
                        "status": "blocked",
                        "stop_reason": "target_required",
                        "steps": 0,
                        "trace": [],
                        "results": [],
                        "catalog_id": None,
                        "route_plan": {},
                        "browser_launched": False,
                        "verification": None,
                        "error": {
                            "type": "target_required",
                            "message": (
                                "no destination could be resolved for this "
                                "goal: it names no site, none is in memory, "
                                "and public discovery returned no candidate "
                                "for it or for its entities"
                            ),
                        },
                    },
                    run_id=str(uuid.uuid4()),
                )

            if outcome.clarification is not None:
                clarification = redact_secrets(outcome.clarification)
                legacy: dict[str, Any] = {
                    "session_id": None,
                    "status": "no_tools_executed",
                    "stop_reason": "needs_clarification",
                    "steps": 0,
                    "trace": [],
                    "results": [],
                    "catalog_id": None,
                    "route_plan": {},
                    "browser_launched": False,
                    "verification": None,
                    "error": None,
                    "clarification_question": clarification.get("question"),
                    "candidates": clarification.get("candidates", []),
                }
                return merge_legacy_run_result(req, legacy, run_id=str(uuid.uuid4()))

            selected = outcome.selected
            primary: "DestinationCandidate | None"
            if isinstance(selected, tuple):
                primary, *alternates = selected
                route_summary_extra = {
                    "alternate_destinations": [alt.to_public_dict() for alt in alternates],
                }
                alternate_urls = [str(alt.url) for alt in alternates if getattr(alt, "url", None)]
            else:
                primary = selected
            # WHAT THE PAGES THEMSELVES SAID, reported (council Ruling 8, half
            # one). The destination was chosen partly on the bodies of the top
            # candidates, so the run must be able to show which bodies arrived,
            # what value each source stated, and whether the sources agreed.
            # Nothing reads this to decide a verdict -- `gates_verdict` is False
            # in the payload -- so the day the gate lands it is a visible
            # change, not a silent one.
            if outcome.grounding:
                route_summary_extra = dict(route_summary_extra or {})
                route_summary_extra["destination_grounding"] = [
                    row.to_public_dict() for row in outcome.grounding
                ]
                if outcome.source_agreement is not None:
                    route_summary_extra["source_agreement"] = outcome.source_agreement
            if primary is None:
                # Unreachable in practice: ResolverOutcome guarantees exactly
                # one of no_candidates/clarification/selected is populated,
                # and both other branches already returned above.
                raise AssertionError(
                    "TargetResolver.resolve() returned no selection outside "
                    "no_candidates/clarification"
                )

            req = dataclasses.replace(req, target=primary.url)

            # A goal that needs several sources runs several INDEPENDENT sub-runs
            # rather than mounting the primary and keeping the rest as metadata.
            # Sharing one context and one budget across N sources is what made the
            # live multi-source failure: nine evidence blocks fair-shared into one
            # 12,000-char window left ~1,300 chars each, so every block was nav
            # chrome instead of the value. An EARLY RETURN, so the single-
            # destination path below is provably untouched.
            fanout = _fanout_destinations(goal, selected)
            if fanout:
                budget_f = (
                    float(wall_budget_seconds)
                    if wall_budget_seconds and float(wall_budget_seconds) > 0
                    else None
                )
                return await self._fan_out(
                    req,
                    goal,
                    policy,
                    fanout,
                    budget=budget_f,
                    # ABSOLUTE and shared: the caller asked for one total wall
                    # budget, not one per source.
                    wall_deadline=(
                        time.monotonic() + budget_f if budget_f is not None else None
                    ),
                    route_summary_extra=route_summary_extra,
                )

        assert req.target is not None
        # A caller-supplied wall budget is a budget for the WHOLE run, so the
        # deadline is absolute from here -- mount included. It used to be measured
        # after mount, on the rationale that a slow mount must not leave the loop
        # zero turns, but that made the real total `mount + budget`: live C17d
        # (theguardian.com) mounted slowly, blew past the caller's 300s, and was
        # killed from OUTSIDE at 390s -- which cancels the coroutine and discards
        # every step already taken (reported steps=0, trace=[], despite two real
        # compiles in the log). The original rationale is preserved by BOUNDING
        # mount to _MOUNT_BUDGET_SHARE of the budget instead of excluding it, so
        # the loop is still guaranteed the rest. Opt-in only -- see _agent_loop's
        # docstring for why RunRequest.timeout_seconds' 300s default is NOT enforced.
        budget = (
            float(wall_budget_seconds)
            if wall_budget_seconds and float(wall_budget_seconds) > 0
            else None
        )
        wall_deadline = time.monotonic() + budget if budget is not None else None
        return await self._run_one_destination(
            req,
            goal,
            policy,
            budget=budget,
            wall_deadline=wall_deadline,
            alternate_urls=alternate_urls,
            route_summary_extra=route_summary_extra,
        )

    async def _propose_api_url(self, goal: str, walled_url: str) -> str | None:
        """Ask for a PUBLIC API url that answers *goal*, the human page being walled.

        One call, no tools, no history -- this is recall, not reasoning: which
        documented endpoint serves this. Deliberately not a path-walker;
        `ProtocolScout.scout()` probes the target's own origin and the case that
        motivated this lives on another registrable domain entirely
        (`api.stackexchange.com` for a stackoverflow.com page), with a path and
        query no walker constructs.

        The reply is never trusted -- `_api_fallback_for_wall` checks it points
        somewhere else, serves real JSON, and carries a value of the kind the goal
        seeks. A model that does not know the API says NONE and the run keeps its
        ordinary walled result.
        """
        prompt = (
            "A web page is blocked by an anti-bot wall, so its content cannot be "
            "read. Many sites publish the SAME data through a public, "
            "documented, key-free HTTP API.\n\n"
            f"Blocked page: {walled_url}\n"
            f"Question to answer: {goal}\n\n"
            "Reply with ONE fully-qualified https URL for a public API endpoint "
            "that returns data answering this question -- including any query "
            "string needed (filters, ids, site parameters). It must need no API "
            "key and no login.\n"
            # MEASURED, 0/3 -> 3/3. Without this the driver replied NONE three
            # times running for a goal whose API it demonstrably knows: asked
            # for "the SEC EDGAR endpoint returning Apple's annual revenue" it
            # answered with the right url and the right CIK, twice. What made it
            # decline was the GOAL TEXT -- "in Apple's most recent 10-K filing
            # ... are the figures in the statement presented in thousands or
            # millions?" describes a DOCUMENT, and no API serves a document's
            # presentation, so declining was correct reasoning about the wrong
            # question. Goals name pages, filings and tables constantly while an
            # API serves data, so this is the general shape, not one class.
            "ANSWER ABOUT THE DATA, NOT THE DOCUMENT. The question may name a "
            "page, a filing or a table; an API serves the underlying DATA, and "
            "it does not have to reproduce that document or its formatting. "
            "Name the endpoint for the data the question is about.\n"
            "Reply with the URL alone and nothing else. If you do not know of "
            "such an endpoint, reply exactly: NONE"
        )
        try:
            from .. import llm_policy

            reply = await llm_policy.async_call_llm(
                prompt, vault=getattr(self.sdk, "vault", None)
            )
        except Exception as exc:  # noqa: BLE001 - a fallback must never raise
            logger.info("api-url proposal unavailable (%s)", type(exc).__name__)
            return None
        text = str(reply or "").strip().strip("`").strip()
        if not text or text.upper().startswith("NONE"):
            return None
        match = re.search(r"https://\S+", text)
        return match.group(0).rstrip(".,)\"'") if match else None

    async def _propose_source_url(self, goal: str, tried_urls: list[str]) -> str | None:
        """Ask for a source that DOES carry the answer, the ones tried having not.

        Recall, not reasoning -- which conventional location holds this. Measured
        on R14: Flask's GitHub Releases pages hold no version 0.1, while the
        repository's CHANGES.rst holds both the version and its date. The reply
        is never trusted; `_better_source_fallback` checks it is somewhere new,
        readable, and carrying a value of the kind the goal seeks.
        """
        listed = "\n".join(f"- {u}" for u in (tried_urls or [])[:6]) or "- (none)"
        prompt = (
            "A web agent could not find the answer to a question on the pages it "
            "read. Often the data lives somewhere conventional that it did not "
            "think to open -- a repository's CHANGELOG or CHANGES file, a raw "
            "file on the default branch, a documentation page, a public data "
            "export.\n\n"
            f"Question: {goal}\n\n"
            "Pages already read WITHOUT finding it:\n"
            f"{listed}\n\n"
            "Reply with ONE fully-qualified https URL that directly contains the "
            "answer, readable without a login.\n"
            "Prefer a RAW or plain-text file over a rendered UI page -- a rendered "
            "page is often a JavaScript shell whose content never arrives. For a "
            "file in a git repository give the raw host, e.g. "
            "https://raw.githubusercontent.com/<owner>/<repo>/<branch>/<path>, "
            "NOT the /blob/ page that renders it.\n"
            "Reply with the URL alone and nothing else. "
            "If you cannot name one, reply exactly: NONE"
        )
        try:
            from .. import llm_policy

            reply = await llm_policy.async_call_llm(
                prompt, vault=getattr(self.sdk, "vault", None)
            )
        except Exception as exc:  # noqa: BLE001 - a fallback must never raise
            logger.info("source proposal unavailable (%s)", type(exc).__name__)
            return None
        text = str(reply or "").strip().strip("`").strip()
        if not text or text.upper().startswith("NONE"):
            return None
        match = re.search(r"https://\S+", text)
        return match.group(0).rstrip(".,)\"'") if match else None

    async def _run_result_from_api_fallback(
        self,
        req: "RunRequest",
        goal: str,
        served: dict[str, Any],
        walled: dict[str, Any],
    ) -> dict[str, Any]:
        """Turn a successful API hop into the run result the wall denied.

        Composed through the SAME `_synthesize_answer_from_evidence` every other
        run uses, so a JSON payload becomes a stated answer rather than a blob --
        and so the grounding check applies here too. The walled attempt stays in
        `route_plan` because a reader should be able to see that the human page
        was refused and how the answer was actually obtained.
        """
        # ADDITIVE. The fallback appends its source to whatever the run already
        # gathered instead of replacing it, so it can only ever ADD evidence.
        # Replacing was measured to lose ground: R11 had found the footnote
        # sentence it was sent for and the fallback result dropped it, because a
        # run whose answer is missing ONE of two sought kinds still holds real
        # evidence for the other. Synthesis then composes from both.
        prior = [
            e for e in (walled.get("results") or [])
            if isinstance(e, dict) and e.get("success") is not False
        ]
        history = prior + [served]
        _stamp_source_host({"results": [served]}, served["args"]["url"])
        answer = await self._synthesize_answer_from_evidence(goal, history)
        # ALWAYS stamped, never only on success. `run_contract._extract_answer`
        # reads `results[-1]["answer"]`, and leaving it unset let the contract
        # fall back to text from the ORIGINAL run -- measured on R14, the
        # fallback fetched the changelog and served it, and the run still
        # answered "GitHub  GitHub" from the page it had given up on. With no
        # synthesis the served content is the answer, which is at least the right
        # source.
        # The fetched page is the LAST resort, and it must not be handed back
        # raw: when synthesis declines, `served["content"]` is page text. This
        # exit was unguarded, and it is the sole return path for BOTH the
        # walled-page hop and the better-source hop -- five off-board failures
        # came back as raw page text through here.
        # The run's OWN prior answer is preferred over raw served content (a
        # recovery must never make a run worse) -- unless that "answer" is the
        # failure this exit exists to rescue. MEASURED 2026-09-02, eight walled
        # targets cold: etsy, stackoverflow and wine.com were SERVED from the
        # archive and every one still answered "Navigation to ... returned HTTP
        # 403 -- this is an error page", because the walled result's answer was
        # the navigation error and it sat ahead of the served page here.
        prior_answer = str(walled.get("answer") or "")
        if _is_failure_narrative(prior_answer, walled):
            prior_answer = ""
        fallback_text = answer or prior_answer or served["content"]
        if not answer:
            # A DUMP THAT WILL NOT COMPRESS IS NOT AN ANSWER. `_finalize_answer`
            # returns None for two different situations and its docstring names
            # only one: "not a dump, keep what you had", and "a dump nothing
            # could be extracted from". `or fallback_text` could not tell them
            # apart, so the second kept the dump. MEASURED on OB01: a 35k
            # data.sec.gov payload came back as the run's answer verbatim,
            # starting `{"cik": 320193, "taxonomy": "us-gaap", ...`.
            #
            # Nothing is invented in its place -- an empty answer is what the run
            # honestly has, and `_run_came_back_empty` below then reports
            # `no_answer_found` rather than dressing a payload up as a reply.
            finalized = _finalize_answer(fallback_text, goal)
            if finalized:
                fallback_text = finalized
            elif _is_dump_answer(fallback_text):
                fallback_text = ""
        history[-1]["answer"] = fallback_text
        route_plan = dict(walled.get("route_plan") or {})
        route_plan["walled_destination"] = str(getattr(req, "target", "") or "")
        route_plan["served_via_public_api"] = served["args"]["url"]
        # BOTH RECOVERY EXITS COME THROUGH HERE, so the guard lives here rather
        # than at either call site. What this returns is a FRESHLY READ PAGE
        # from a different source, and when that read is itself a page dump --
        # the common case, since a fallback fires precisely when the first
        # source was unusable -- the recovery swapped one dumped page for
        # another and returned it to the reader unguarded.
        #
        # That made recovery strictly worse than no recovery: the un-recovered
        # answer reached the tail guard and got compressed to its value lines,
        # the recovered one returned early and did not.
        out = {
            **walled,
            "status": "completed",
            "success": True,
            "results": history,
            "trace": list(walled.get("trace") or []) + [dict(served)],
            # The run's own steps PLUS this one -- reporting 1 would have erased
            # the work that established the source was wrong in the first place.
            "steps": int(walled.get("steps") or 0) + 1,
            # The RUN'S OWN answer outranks raw served content. Measured as a
            # regression: R12 had retrieved "Chrome 68.22 % / Safari 16.47 %" and
            # composed them, then the dump check fired this fallback, synthesis
            # declined, and `served["content"]` -- raw fetched text -- replaced a
            # perfectly good answer. A mechanism added to reject dumps must not
            # hand one back. Served content is still used when the run genuinely
            # had nothing, which is the walled case this fallback began as.
            "answer": fallback_text,
            "route_plan": route_plan,
        }
        _guard_run_answer(out, goal)
        # A RESCUE MUST NOT REPORT THE VERDICT OF THE RUN IT WAS RESCUING.
        # `out` starts as `{**walled}`, so `stop_reason` was inherited wholesale
        # from the run that had just been judged empty-handed -- which is the
        # only reason this fallback ran at all. MEASURED live on OB11 right
        # after the empty check began firing: the gate returned True on
        # census.gov chrome, this hop ran and returned different text, and the
        # run still announced `stop_reason=verified_success`.
        #
        # Third appearance of "work done and never inspected", after an action
        # reporting success without looking at the page and a dump compressor
        # never checking it had compressed.
        #
        # Only the CLAIM is corrected. `status`/`success` mean "the hop
        # executed" and callers branch on `status == "completed"`; overloading
        # them to describe the ANSWER would conflate two questions. The answer
        # itself is kept either way -- a wrong-but-present answer beats none,
        # which is the property `_a_fallback_never_returns_a_worse_answer`
        # exists to protect.
        if _run_came_back_empty(out, goal):
            out["stop_reason"] = "no_answer_found"
        elif str(out.get("stop_reason") or "") in _WALL_STOP_REASONS:
            # ...AND A RESCUE THAT ANSWERED MUST NOT ANNOUNCE THE WALL. The inherited
            # `stop_reason` here is the door's verdict (navigation_failed, rate_limited),
            # and the hop above just served a real answer past it. MEASURED on etsy
            # (2026-09-02): a grounded 879-char answer from the archived copy, reported
            # `stop_reason=navigation_failed` beside `status=completed` -- the
            # inherited-failure class, in its third field. The wall stays legible in
            # `route_plan` (walled_destination, served_via_public_api, rate_limited).
            out["stop_reason"] = "answered_after_wall"
        # ...AND NOT THE CANONICAL VERDICT EITHER. `out` starts as `{**walled}`,
        # and the walled result already went through `merge_legacy_run_result`,
        # so it carries `run_status: "failed"` stamped from the mount failure.
        # Setting `status: "completed"` above does not restamp it, so a recovery
        # that ANSWERED announced `status=completed` beside `run_status=failed`
        # -- and `run_status` is the field the run contract tells callers to
        # branch on. MEASURED live on wine.com through the archived-copy hop: a
        # 490-char answer quoting four real prices, reported as a failed run.
        #
        # Restamped LAST, after the stop_reason correction above, so an
        # empty-handed rescue is judged on the terminal it just published rather
        # than the one it inherited. The verdict is still computed by the single
        # owner, so a demoted run cannot be promoted here.
        restamp_run_status(out)
        return out

    async def _synthesize_answer_from_evidence(
        self, goal: str, history: list[dict[str, Any]]
    ) -> str | None:
        """Compose a prose answer to *goal* from the evidence the run gathered.

        Hydra had no synthesis step at all: the deterministic fallback returns one
        step's evidence content VERBATIM, so a prose goal passed only when that blob
        happened to contain the words a verifier looked for. That is the mechanism
        behind every `dump_grep` result -- retrieval worked, the answer was never
        stated.

        Deliberately narrow, because a synthesis step is also the easiest way to
        introduce a fabrication path:
          * value/question goals only (`goal_seeks_a_value`), so an action goal like
            a checkout never gets prose composed for it;
          * the candidate goes through the SAME `_answer_grounded_in_evidence` check
            as a policy answer, and is DISCARDED if it fails -- the caller then falls
            back to the deterministic blob, which is grounded by construction;
          * the evidence is bounded by the one prompt window the codebase already
            declares (`PROMPT_RENDER_WINDOW`), not a new constant;
          * any failure (no provider configured, timeout, bad reply) returns None, so
            the structured and no-key paths behave exactly as they did before.

        Returns None rather than raising: this runs after the loop, and losing the
        deterministic answer to an exception here would be worse than not
        synthesizing at all.
        """
        # EVERY exit is logged -- the two gates below, the provider failure, the
        # ungrounded discard, a declining model, and the success path. This comment
        # used to say "both silent returns are logged" while two exits (non-text
        # reply, UNKNOWN) still returned in silence, which is how a live C19
        # diagnosis stalled on unreadable evidence.
        # Leaving them silent forced a DEDUCTION --
        # "the gate is True for this goal and nothing logged, so it must have been
        # empty evidence" -- when the point of instrumenting was to measure instead
        # of infer. The saved board artifacts cannot settle it either: their
        # `raw_trace` retains only action/args/status/tool, with step outputs
        # stripped, so evidence presence is not recoverable after the fact.
        if not goal_seeks_a_value(goal):
            logger.info("final-answer synthesis skipped: goal is not value-seeking")
            return None

        parts: list[tuple[str, str]] = _collect_synthesis_evidence(history)
        # Give every successful evidence-producing step a bounded share of the
        # synthesis window. A flat prefix let one large API response hide every
        # later result (live map run: OSRM geometry consumed all 12 KB, so the
        # nearby-place lookup was invisible even though Hydra had retrieved it).
        # Goal-focused trimming keeps answer-bearing lines when a payload has
        # normal line structure; single-payload behavior remains unchanged.
        # Each share is TAGGED with the source it came from, so a goal whose
        # answer is composed across sources can attribute each value. The tag is
        # prepended AFTER focusing, never before: `_focus_text_on_goal` ranks
        # lines by goal overlap and a tag line has none, so a tag added first
        # would be ranked out of its own evidence. Prepending also means
        # `_fit_evidence_window` budgets the tag bytes for free (the tag is part
        # of the string) and trims from the TAIL, so a trimmed source keeps its
        # tag.
        evidence_parts: list[str] = []
        for label, text in parts:
            focused = _focus_text_on_goal(text, goal, limit=PROMPT_RENDER_WINDOW)
            if focused.strip():
                evidence_parts.append(f"[source: {label}]\n{focused}")
        evidence = _fit_evidence_window(
            evidence_parts, limit=PROMPT_RENDER_WINDOW
        )
        if not evidence.strip():
            # The interesting case: successful steps ran but `_evidence_payload_text`
            # extracted nothing from any of them. Both this and
            # `_derive_answer_from_evidence` use that ONE extractor, so when it comes
            # up empty BOTH answer paths fail and the run is honestly answerless --
            # which is what a board harness then reports as a raw-evidence dump.
            # Report the step count so a live run distinguishes "no successful steps"
            # from "steps ran and the extractor recognised none of their output".
            logger.info(
                "final-answer synthesis skipped: no extractable evidence from %d "
                "history entr%s",
                len(history),
                "y" if len(history) == 1 else "ies",
            )
            return None

        prompt = (
            "Answer the question using ONLY the retrieved content below. Quote values "
            "verbatim from it. Each block is tagged with the source it came from; when "
            "the answer needs values from more than one block, give the value from each "
            "and name its source. If the question asks for a value the content does not "
            "print but which FOLLOWS from values it does -- a unit conversion, a total, "
            "a difference, a per-unit price -- compute it, and show the numbers you "
            "used (e.g. '41.6 x 0.45359237 = 18.87 kg'), because a derived value is "
            "only accepted when its inputs are quoted. A UNIVERSAL CONSTANT is not "
            "something the content has to supply: a unit-conversion factor, minutes "
            "in an hour, days in a week are known quantities -- use them and write "
            "them into the calculation. NEVER refuse a conversion because the page "
            "did not print the factor. Measured live: a run holding both "
            "'41.6 pounds' and a '23 kg' limit declined to convert for exactly that "
            "reason and answered nothing at all. If the question has SEVERAL "
            "parts, answer every part the content covers and say WHAT IS MISSING "
            "for the rest -- name the part and why it is absent (\"no source for Go "
            "was read\"), never the bare word UNKNOWN, which tells the reader "
            "nothing about whether it was unavailable, unread, or unanswerable. A "
            "partial answer is far more useful than none, so do not discard the "
            "parts you can answer because one is missing. Reply with exactly "
            "UNKNOWN, alone, only when the content answers NO part of the question."
            # WHICH END OF A HISTORY. `goal_wants_the_oldest` was already
            # computed and already consumed twice -- `retain_value_lines` keeps
            # the tail as well as the head, and the pager jumps to the LAST page
            # -- but both only WIDEN what is retrieved. Its own comment says as
            # much: "WIDENS, never flips ... the composer chooses". Nothing ever
            # told the composer, so with both ends of the history in front of it
            # it chose the prominent one. Measured on OB05: asked for the FIRST
            # stable Debian release, it answered about Debian 11, one of the
            # newest.
            #
            # Conditional, never permanent -- a goal that wants the latest value
            # gets exactly the prompt it always got.
            + (
                " The question asks about the EARLIEST or FIRST of a series. The "
                "retrieved content almost certainly leads with the most recent "
                "entries, because pages are written that way -- take the OLDEST "
                "entry it contains, not the most prominent one, and if the "
                "content does not reach back far enough to be certain it is the "
                "first, say so rather than presenting the earliest you can see "
                "as though it were."
                if _goal_wants_the_oldest(goal)
                else ""
            )
            + "\n\n"
            f"Question: {goal}\n\n"
            "Retrieved content:\n"
            f"{evidence}\n\n"
            "Answer with no preamble, as briefly as the question allows."
        )
        try:
            from .. import llm_policy

            reply = await llm_policy.async_call_llm(
                prompt, vault=getattr(self.sdk, "vault", None)
            )
        except Exception as exc:  # noqa: BLE001 - never lose the deterministic answer
            logger.info("final-answer synthesis unavailable (%s)", type(exc).__name__)
            return None

        # These two were the last unlogged exits, and the docstring above already
        # claimed otherwise. It cost a live diagnosis: a C19 run synthesized nothing
        # and logged nothing, which is equally consistent with "never called" and
        # "called, model declined" -- the same ambiguity that made an earlier
        # keyboard-fallback bug take four attempts to pin down. A declining model is
        # the CORRECT outcome when the evidence lacks the answer, so this stays an
        # honest no-answer; it just says which of the two happened.
        if not isinstance(reply, str):
            logger.info(
                "final-answer synthesis declined: provider returned %s, not text",
                type(reply).__name__,
            )
            return None
        candidate = reply.strip()
        if not candidate or candidate.upper().startswith("UNKNOWN"):
            logger.info(
                "final-answer synthesis declined: the model reported the evidence "
                "does not answer the goal (%d evidence chars)",
                len(evidence),
            )
            return None
        if not _answer_grounded_in_evidence(candidate, history, goal):
            # The candidate itself is logged: without it a discard could not be
            # told apart from a paraphrase, a false veto, or a haystack the
            # predicate never read (etsy, 2026-09-02: a 129K-char served page,
            # synthesis ran, discarded, and nothing said what was discarded).
            logger.info(
                "final-answer synthesis discarded: not grounded in retrieved evidence "
                "(%d evidence chars across %d entries) -- candidate: %r",
                len(evidence), len(history), candidate[:240],
            )
            return None
        # Log the SUCCESS path too. Only the two failure paths were instrumented,
        # which made the feature unobservable exactly when it worked: a live run
        # could not be used to tell "synthesis produced this answer" from "the driver
        # answered and synthesis never ran". That is the difference between having
        # validated it and assuming so.
        logger.info(
            "final-answer synthesis produced a grounded answer (%d chars from %d "
            "evidence chars)",
            len(candidate),
            len(evidence),
        )
        return candidate

    @staticmethod
    def _publish_loop_progress(
        session: dict[str, Any] | None, history: list[dict[str, Any]] | None
    ) -> None:
        """Record progress-so-far where a cancelled run can still be read.

        Never raises: losing the run to a bookkeeping error would be strictly worse than
        losing the record. Stores the live list by reference -- the loop only appends to
        it, so the session always reflects the latest turn at no copy cost.
        """
        if not isinstance(session, dict) or history is None:
            return
        try:
            session[LOOP_PROGRESS_KEY] = history
        except Exception:  # pragma: no cover - defensive only
            pass

    async def _agent_loop(
        self,
        session_id: str,
        mounted: dict[str, Any],
        goal: str,
        max_steps: int,
        policy: Any,
        initial_history: list[dict[str, Any]] | None = None,
        req: "RunRequest | None" = None,
        wall_deadline: float | None = None,
        extra_sources: list[str] | None = None,
    ) -> dict[str, Any]:
        """Drive *goal* against ONE mounted destination.

        It used to take ``extra_sources`` -- the OTHER destinations the resolver
        picked -- and read them up front. Reaching another destination is the
        fan-out's job now, and giving this loop the list as well meant every
        sub-run swept its siblings: measured live, three sub-runs each reading the
        other two's sites, the isolation the fan-out exists for absent.

        ``wall_deadline`` is an absolute ``time.monotonic()`` instant after which
        the loop stops and returns its PARTIAL progress with a typed terminal.

        Why it is caller-supplied rather than read from ``RunRequest.timeout_seconds``
        (which is declared but was never enforced anywhere): enforcing that 300s
        default would silently truncate the classes that legitimately run longer
        (live board C10 600s, C17a 560s, C15 700s). Opt-in keeps every existing
        caller's behaviour byte-identical.

        Without this the ONLY way to bound a run was for the caller to wrap it in
        ``asyncio.wait_for``, which discards everything the run achieved -- the live
        board reported ``steps=0, browser_launched=None`` for every timeout,
        indistinguishable from a mount that never happened. That artifact is why the
        heavy tail was misread as contention and why per-step latency work could not
        be measured.
        """
        run_request = req or RunRequest(goal=goal, target=None, max_steps=max_steps)
        history: list[dict[str, Any]] = list(initial_history or [])
        initial_executed_steps = _executed_tool_step_count(history)
        executed_tool_steps = 0
        corrective_driver_turns = 0
        trace: list[dict[str, Any]] = []
        last_result: dict[str, Any] | None = history[-1] if history else None
        policy_completed = False
        policy_answer: str | None = None
        # In-loop completion validator budget (WS3): bounced done-attempts so far.
        grounding_bounces = 0
        # A session only needs promoting to a browser once; after that the
        # browser IS the read path, so a second escalation would buy nothing.
        browser_escalated = False
        # Read-substitution guard: consecutive successful read-class calls, and how
        # many corrective notes have been spent.
        consecutive_reads = 0
        read_substitution_notes = 0
        # Real action steps executed so far (see _MAX_PRIOR_ACTIONS_FOR_READ_GUARD).
        action_steps_taken = 0
        # Count bounded scroll-discovery recompiles per action-progress phase:
        # controls may be multiple viewports down, while endless scrolling stays
        # capped until an actuator advances ``action_steps_taken``.
        scroll_discovery_counts: dict[int, int] = {}
        # Mutating-JS redirects spent (see _actuator_tool_available).
        actuator_redirects = 0
        # Turns since the last tool actually executed (see
        # _MAX_CONSECUTIVE_NO_EXECUTION). Reset on every executed step.
        consecutive_no_execution = 0
        no_execution_abort = False
        # Set when the caller-supplied wall_deadline stopped the loop; reported as a
        # distinct terminal so a bounded run is never confused with a failed one.
        wall_exhausted = False
        budget_exhausted = False
        # A SEPARATE BUDGET, SEPARATELY REPORTED. Two sites below spend the
        # FALLBACK budget (a replayed mutation, a failed structured call) and
        # used to set `budget_exhausted`, so the run reported
        # `max_steps_reached` having used 9 of 40 steps -- MEASURED. A caller
        # told that raises max_steps and gets the identical thrash, because
        # steps were never the limit.
        fallback_budget_exhausted = False
        correction_budget_exhausted = False
        # Visual marking is steered to at most ONCE. It is not in
        # _REPEATED_READ_GUARD_ACTIONS, so an unbounded steer would trade a
        # read loop for a marking loop.
        visual_escalated = False
        #: url -> how many times visual marking has been drawn on it.
        marks_per_page: dict[str, int] = {}
        #: True between the loop's OWN post-action recompile and the driver's
        #: next executed step. While it stands, a driver-issued `recompile_page`
        #: rebuilds a tree that was just rebuilt for it -- see
        #: _recompile_would_be_redundant. Bounded by the refusal count below.
        tools_refreshed_since_last_step = False
        redundant_recompile_refusals = 0
        pending_result: dict[str, Any] | None = None
        run_artifacts: dict[str, Any] = {"browser_downloads": []}
        default_routes = [mounted.get("route_plan", {}).get("primary")]
        default_routes.extend(mounted.get("route_plan", {}).get("fallbacks", []))
        default_routes = [route for route in default_routes if isinstance(route, dict)]
        default_route_index = 0
        # Every retry -- whether the deterministic walk's own route fallback
        # or the LLM policy re-choosing after a failure -- consumes this SAME
        # shared budget, so the loop-contract requirement "every retry
        # consumes a shared budget" holds across both code paths, not just
        # `range(max_steps)`.
        runtime_fallbacks: list[dict[str, Any]] = []
        shared_fallback_budget = self._shared_fallback_budget(
            self.sdk.kernel.sessions.get(session_id)
        )
        # Mutating/destructive/financial calls this run has already attempted
        # at least once (tool_name, canonicalized-argument fingerprint), so
        # the LLM policy can never blind-retry the identical mutating step --
        # seeded once per run and persisted on the session so a resumed
        # continuation (resume_agent_loop) still remembers it.
        mutation_guard_session = self.sdk.kernel.sessions.get(session_id)
        if isinstance(mutation_guard_session, dict):
            attempted_mutations: set[tuple[str, str]] = mutation_guard_session.setdefault(
                "_agent_loop_attempted_mutations", set()
            )
            # The loop owns the post-nav recompile: after any nav-class action it
            # runs refresh_schemas(settle=True) itself (see the nav block below).
            # _execute_registry_entry ALSO recompiles after a successful
            # click/type/id_click (settle=False), so a single click paid for TWO
            # full compile_tree runs in series (each up to 60s) -- a measured
            # contributor to the 87-103s/step heavy tail. Claim ownership so the
            # inner one stands down; the direct execute()/MCP path never sets this
            # flag and keeps its own recompile.
            mutation_guard_session["_loop_owns_post_nav_recompile"] = True
        else:
            attempted_mutations = set()
        # Repeated-read guard: how many times each (tool, args) has been executed
        # since the last page-changing action. The LLM can otherwise re-issue an
        # IDENTICAL read (same query on the same fixed payload -> same result)
        # forever -- three different driver models (Kimi, gemini-2.5-pro,
        # gemini-3.6-flash) all looped on direct_fetch_data{query:"..."} 8-12x on
        # C6. Reset on a nav-class action so a legitimate re-read after the page
        # changed (extract_page_content etc.) is never penalised.
        repeated_calls: dict[tuple[str, str], int] = {}
        # How many times each refused call has been proposed, so an ignored
        # correction escalates instead of being restated verbatim.
        refusal_repeats: dict[tuple[str, str], int] = {}
        # Goal-named sources the multi-source completion gate has already steered a
        # read_web_page to this run -- so the gate fires at most once per source
        # (bounded, no loop) independent of how the history records call args.
        redirected_sources: set[str] = set()
        # PROACTIVE read of a source the GOAL ITSELF NAMES. A cross-reference goal
        # names its second source in prose ("Wikipedia's Python (programming
        # language) article"), and a driver that never reads it and never says
        # done leaves the reactive gate below unfired -- the C6 non-determinism.
        # Reading it up front makes the fact present regardless of the model's
        # later choices.
        #
        # NARROWED: it used to also walk `extra_sources`, the OTHER destinations
        # the resolver picked -- the sequential version of the fan-out. Every
        # sub-run of a fan-out shares the goal string, so every sub-run swept its
        # SIBLINGS' destinations. Measured live on the three-project version goal,
        # the sub-run mounted at nodejs.org answered about Python because it had
        # gone and read python.org itself, and so had the other two: the same work
        # up to three times, and none of the isolation the fan-out exists to give.
        # Reaching a RESOLVED destination is now the fan-out's job alone. What is
        # left is only what the goal names in its own words, which no sub-run
        # boundary can make somebody else's -- and which the fan-out does not
        # cover, because a prose name resolves to a canonical url that discovery
        # need never have surfaced.
        # GATED as it always was. My A4 rewrite dropped the goal condition and
        # made this fire on EVERY run, which is the regression that cost R09:
        # `completed steps=1 "01:08 UTC"` became a five-step link dump, because a
        # single-source goal now spent its budget sweeping before the driver got
        # a turn. Whether to read several sources up front is a property of the
        # GOAL, never of how many alternates the resolver happens to hold.
        if (
            policy is not None
            and (
                _goal_is_multisource(goal)
                or (extra_sources and _COMPARE_GOAL_RE.search(goal or ""))
            )
            and self._web_read_available(mounted)
        ):
            for _ in range(_NAMED_SOURCE_READ_CAP if not extra_sources else _NAMED_SOURCE_READ_CAP + 2):
                if executed_tool_steps >= max_steps:
                    break
                proactive_url = _next_unread_source(goal, history, extra_sources)
                if not proactive_url or proactive_url in redirected_sources:
                    break
                redirected_sources.add(proactive_url)
                logger.info(
                    "proactive multi-source read: fetching goal-named source %s",
                    proactive_url,
                )
                try:
                    proactive_session = self.sdk.kernel.sessions.get(session_id)
                    if isinstance(proactive_session, dict):
                        proactive_session["_next_trace_index"] = len(trace)
                    executed_tool_steps += 1
                    proactive_result = await self.call_tool(
                        session_id,
                        "read_web_page",
                        {"url": proactive_url, "query": goal},
                    )
                except Exception as exc:  # noqa: BLE001 - best effort; fall through to the loop
                    # RECORD the failed attempt. Logging at INFO and appending
                    # nothing made "the gate never fired" and "the gate fired and
                    # threw" indistinguishable from results data -- which is why C6
                    # went undiagnosed across boards whose raw_trace showed zero
                    # read_web_page calls while the gate's logic was provably
                    # correct in isolation. The entry also tells the DRIVER the
                    # named source could not be read, so it can react instead of
                    # silently answering from source #1 alone.
                    #
                    # last_result is deliberately NOT set: this is an auxiliary
                    # read, and a failed auxiliary must not by itself mark the whole
                    # run failed (the rule the grounding-bounce entries follow).
                    logger.warning(
                        "proactive multi-source read FAILED for %s (%s: %s) -- "
                        "the goal's named source was not fetched",
                        proactive_url, type(exc).__name__, exc,
                    )
                    history.append({
                        "status": "failed",
                        "success": False,
                        "executed": True,
                        "synthetic": False,
                        "tool": "read_web_page",
                        "step": len(history) + 1,
                        "args": {"url": proactive_url},
                        "error": (
                            f"the goal-named source {proactive_url} could not be "
                            f"read ({type(exc).__name__})"
                        ),
                    })
                    continue
                if isinstance(proactive_result, dict):
                    proactive_result.setdefault("tool", "read_web_page")
                    proactive_result.setdefault("executed", True)
                    proactive_result.setdefault("synthetic", False)
                    proactive_result["step"] = len(history) + 1
                    proactive_result.setdefault("args", {"url": proactive_url})
                    history.append(proactive_result)
                    last_result = proactive_result
                    # Feed `trace` too, exactly as the main loop does. Without this
                    # the read was invisible in every board artifact: `raw_trace`
                    # and `steps` are both built from `trace`, so a live C6 whose
                    # history shows read_web_page against the wiki URL -- and whose
                    # own answer carries "First appeared 20 February 1991" -- still
                    # reported only direct_fetch_data.
                    _record_executed_step(
                        trace,
                        proactive_result,
                        tool="read_web_page",
                        action="web_read",
                        args={"url": proactive_url},
                    )
        try:
            while executed_tool_steps < max_steps:
                if corrective_driver_turns >= self._MAX_CORRECTIVE_DRIVER_TURNS:
                    if _executed_tool_step_count(history) > 0:
                        correction_budget_exhausted = True
                    else:
                        no_execution_abort = True
                    logger.warning(
                        "agent loop stopped after %d corrective driver turns "
                        "with %d successful tool step(s)",
                        corrective_driver_turns,
                        _executed_tool_step_count(history),
                    )
                    break
                # Publish progress-so-far BEFORE spending another turn, so a hard
                # cancellation mid-step still leaves every completed step readable.
                self._publish_loop_progress(mutation_guard_session, history)
                # ...and tell any in-process observer (the `hydra run` panel) the
                # same thing, at the same moment. See `add_run_observer`.
                self._notify_run_observers(self._loop_turn_event(
                    phase="turn",
                    session_id=session_id,
                    goal=goal,
                    steps=initial_executed_steps + executed_tool_steps,
                    max_steps=max_steps,
                    corrective_turns=corrective_driver_turns,
                    max_corrective_turns=self._MAX_CORRECTIVE_DRIVER_TURNS,
                    wall_deadline=wall_deadline,
                    mounted=mounted,
                    trace=trace,
                    last_result=last_result,
                ))
                # Wall-clock budget: stop BETWEEN turns so everything already
                # achieved is preserved in `history`/`trace` and reported with a
                # typed terminal. Checked before spending another driver call,
                # which is the expensive part of a turn.
                if wall_deadline is not None and time.monotonic() >= wall_deadline:
                    wall_exhausted = True
                    logger.info(
                        "agent loop stopped on its wall budget after %d step(s); "
                        "returning partial progress",
                        len(history),
                    )
                    break
                # Default each iteration: only the LLM-policy branch's forced
                # read-only primary sets this True. The deterministic walk
                # (policy is None) and the repeated-read guard both read it, so
                # it must always be defined.
                forced_readonly = False
                if policy is None:
                    if default_route_index >= len(default_routes):
                        break
                    route = default_routes[default_route_index]
                    default_route_index += 1
                    if not isinstance(route, dict) or not route.get("capability_id"):
                        break
                    tool_name = str(route["capability_id"])
                    arguments = self._bind_arguments(
                        session_id,
                        tool_name,
                        goal,
                        mounted.get("capabilities", []),
                    )
                    if arguments is None:
                        break
                else:
                    raw_tools_for_policy = mounted.get("tools", mounted.get("capabilities", []))
                    # Loop-contract step 3 ("choose one capability or a small
                    # typed subplan"): narrow the raw mounted catalog through
                    # the SAME deterministic relevance ranking `plan_execution`
                    # already uses for the non-LLM walk, before the LLM ever
                    # sees it, instead of handing it every tool unfiltered.
                    tools_for_policy = filter_tools_by_relevance(
                        raw_tools_for_policy, goal
                    )
                    decision = policy(
                        goal,
                        tools_for_policy,
                        history,
                    )
                    if inspect.isawaitable(decision):
                        # Clamp the driver call to the budget that is actually LEFT.
                        # The between-turns check above only proves the turn was
                        # allowed to START; without this, a turn beginning with 90s
                        # remaining still runs the driver's full timeout (120s by
                        # default for the claude CLI), so the deadline is passed from
                        # inside a turn and an OUTER killer has to stop the run --
                        # which discards every step already taken.
                        #
                        # Live C25 (eventbrite, keyless): "HARD TIMEOUT after 390s
                        # (Hydra's own wall budget did not stop it)", reported
                        # steps=0 despite real work, while the previous sample of the
                        # same class passed in 6 steps. `run()` mounts BEFORE this
                        # loop, so mount has already spent part of the same budget.
                        #
                        # Not a new mechanism -- it makes the existing wall budget
                        # enforceable, so the loop always ends on its own typed
                        # `wall_budget_exhausted` terminal WITH partial progress.
                        _remaining = (
                            wall_deadline - time.monotonic()
                            if wall_deadline is not None
                            else None
                        )
                        if _remaining is not None:
                            if _remaining <= 0:
                                wall_exhausted = True
                                break
                            try:
                                decision = await asyncio.wait_for(
                                    decision, timeout=_remaining
                                )
                            except (asyncio.TimeoutError, TimeoutError):
                                wall_exhausted = True
                                logger.info(
                                    "driver call exceeded the remaining wall budget "
                                    "after %d step(s); returning partial progress",
                                    len(history),
                                )
                                break
                        else:
                            decision = await decision
                    forced_readonly = False
                    if not decision or decision[0] == "done":
                        # A premature done on turn 1 (empty history) that leaves
                        # the router's goal-matched READ-ONLY primary route
                        # unused is the read-goal fabrication pattern: drive that
                        # primary deterministically to ground the answer instead
                        # of accepting an evidence-free done (see
                        # _forced_readonly_primary_route). No side effects.
                        forced = (
                            self._forced_readonly_primary_route(
                                mounted, session_id, goal
                            )
                            if not history
                            else None
                        )
                        if forced is None:
                            # Multi-source completion gate (the C6 cross-reference
                            # fix): the model wants to finish, but the goal
                            # explicitly names a source -- a literal URL OR a
                            # canonical source named in prose ("Wikipedia's X
                            # article") -- that has NOT been read yet. Accepting
                            # done now would answer from source #1 alone. Redirect
                            # THIS turn to read the missing source; the local
                            # ``redirected_sources`` set makes it fire at most once
                            # per source (no loop) regardless of how the history
                            # entry records args. Read-only -> no side effects, and
                            # only when read_web_page is actually mounted.
                            unread_url = _first_unread_goal_url(goal, history)
                            if (
                                unread_url
                                and unread_url not in redirected_sources
                                and self._web_read_available(mounted)
                            ):
                                logger.info(
                                    "multi-source completion gate: goal names an "
                                    "un-read source; redirecting done to "
                                    "read_web_page(%s)",
                                    unread_url,
                                )
                                redirected_sources.add(unread_url)
                                tool_name = "read_web_page"
                                # Pass the goal as the query so the browserless
                                # read surfaces the fact-relevant lines (which may
                                # sit far past a raw-head truncation) instead of
                                # just the page head.
                                arguments = {"url": unread_url, "query": goal}
                                forced_readonly = True
                            else:
                                # A policy "done" may carry a final answer for a
                                # goal-question run (llm_policy returns
                                # ("done", {"answer": ...})). Capture it so the
                                # post-loop stamp can prefer it over the
                                # deterministic evidence fallback; a bare done
                                # leaves it None.
                                policy_answer = (
                                    decision[1].get("answer")
                                    if (decision and isinstance(decision[1], dict))
                                    else None
                                )
                                # In-loop completion validator (WS3): before
                                # accepting done, check the answer is grounded /
                                # present. If not, and bounces remain, append a
                                # synthetic corrective note (rendered next turn via
                                # the history entry's `error`) and re-loop so the
                                # model can go fetch real evidence -- instead of
                                # ending on a fabricated/empty answer (F-01). The
                                # synthetic entry is status=failed so it never
                                # counts as a verified step; last_result is NOT
                                # touched. Budget-exhausted bounces are safe: the
                                # post-loop grounding backstop still refuses to
                                # stamp an ungrounded answer.
                                # OBSERVE THE PAGE BEFORE GRADING THE ANSWER.
                                #
                                # COUNCIL RULING 2026-08-15. This exit -- the one
                                # a form-fill run actually takes, because ordered
                                # -clause completion is rarely satisfied by a
                                # driver that types, clicks and says done -- was
                                # the only completion exit that never looked at
                                # what the run produced. MEASURED: benchmark T4
                                # "submit=yes, submission_marker=no,
                                # status=completed" and board C17c clicking Save
                                # without ever reloading.
                                #
                                # UNCONDITIONAL, exactly like the two existing
                                # call sites. Verification is not a privilege an
                                # action earns by being classified mutating:
                                # classification answers "may I do this" and
                                # deliberately fails OPEN, so routing evidence
                                # through it makes honesty depend on a
                                # wrong-but-safe classifier.
                                #
                                # PLACED BEFORE `_grounding_bounce_reason` on
                                # purpose. After it, the capture would arrive too
                                # late to GRADE the answer and would merely
                                # decorate it -- the same shape as a verifier
                                # passing on a goal restatement. Before it, an
                                # ungrounded "Submitted successfully." can still
                                # be refused.
                                await self._capture_completion_evidence(
                                    session_id, history
                                )
                                bounce_reason = _grounding_bounce_reason(
                                    goal, policy_answer, history
                                )
                                if (
                                    bounce_reason is not None
                                    and grounding_bounces < self._MAX_GROUNDING_BOUNCES
                                ):
                                    grounding_bounces += 1
                                    corrective_driver_turns += 1
                                    history.append({
                                        "step": len(history) + 1,
                                        "tool": "done",
                                        "status": "failed",
                                        "success": False,
                                        "executed": False,
                                        "synthetic": True,
                                        "error": bounce_reason,
                                    })
                                    logger.info(
                                        "grounding bounce %d/%d: re-prompting for evidence",
                                        grounding_bounces, self._MAX_GROUNDING_BOUNCES,
                                    )
                                    continue
                                policy_completed = True
                                break
                        else:
                            tool_name, arguments = forced
                            forced_readonly = True
                    else:
                        tool_name = str(decision[0])
                        arguments = dict(decision[1] or {})
                    # Prompt-isolation defense in depth: never call_tool a name
                    # the policy returned that was not among the tools that
                    # were legitimately mounted for this session -- e.g. a
                    # name smuggled in from an untrusted tool-output snippet
                    # the model echoed back (see
                    # tests/security/test_prompt_injection.py). Reject here
                    # instead of relying solely on call_tool's own
                    # KeyError/ValueError to catch it.
                    #
                    # Deliberately checked against the FULL mounted catalog
                    # (raw_tools_for_policy), not the relevance-narrowed
                    # ``tools_for_policy`` subset: filter_tools_by_relevance
                    # only exists to shrink what the LLM is SHOWN each turn
                    # (the loop-contract's "small typed subplan", for prompt
                    # economy), it is not a security allowlist. A tool that
                    # is genuinely mounted but scored low relevance this turn
                    # (e.g. a step that is *expected* to fail, or one whose
                    # description shares no term-overlap with the goal text)
                    # is still a real, previously-verified capability and
                    # must remain callable -- only a name absent from the
                    # trusted mounted catalog entirely is a smuggling attempt.
                    # The forced read-only primary is addressed by its registry
                    # capability_id (as the policy-free deterministic walk does),
                    # not by a policy-returned tool NAME, so it is not subject to
                    # this prompt-isolation name allowlist -- it came from the
                    # trusted route plan, never from model output.
                    allowed_tool_names = {
                        str(t.get("name") or t.get("tool_name") or "")
                        for t in raw_tools_for_policy
                        if isinstance(t, dict)
                    }
                    allowed_tool_names.discard("")
                    if not forced_readonly and tool_name not in allowed_tool_names:
                        last_result = {
                            "status": "failed",
                            "success": False,
                            "executed": False,
                            "synthetic": True,
                            "tool": tool_name,
                            "step": len(history) + 1,
                            "error": (
                                f"policy returned tool {tool_name!r} which was "
                                "not present in the tools list offered this turn "
                                "(rejected before call_tool)"
                            ),
                        }
                        history.append(last_result)
                        corrective_driver_turns += 1
                        # This rejection had NO bound of its own: a driver naming
                        # non-existent tools every turn burned the whole wall
                        # budget without touching the page (live Kimi C17d: 12
                        # turns, ~48k tokens, zero tool calls).
                        consecutive_no_execution += 1
                        if consecutive_no_execution >= self._MAX_CONSECUTIVE_NO_EXECUTION:
                            no_execution_abort = True
                            break
                        continue

                # Mutation-replay guard: a MUTATING/DESTRUCTIVE/FINANCIAL call
                # this run already attempted (same tool + canonicalized
                # arguments) is never blind-retried automatically just because
                # the policy proposes it again -- that governs only the LLM
                # policy's ability to RE-CHOOSE the identical step; the
                # transport-level idempotency retry inside call_tool/_api_call
                # (action_executor.py) is a separate, lower-level guard and is
                # untouched by this one.
                side_effect = self._capability_side_effect(mounted, tool_name)
                mutation_signature = (tool_name, argument_fingerprint(arguments or {}))
                if (
                    side_effect in _MUTATION_REPLAY_GUARD_EFFECTS
                    and mutation_signature in attempted_mutations
                ):
                    last_result = {
                        "status": "failed",
                        "success": False,
                        "executed": False,
                        "synthetic": True,
                        "tool": tool_name,
                        "step": len(history) + 1,
                        "error": (
                            f"refused to blind-retry mutating capability {tool_name!r} "
                            "with identical arguments already attempted this run"
                        ),
                        "fallback_reason": FallbackReason.MUTATION_ALREADY_ATTEMPTED.value,
                    }
                    history.append(last_result)
                    corrective_driver_turns += 1
                    self._record_fallback(
                        self.sdk.kernel.sessions.get(session_id),
                        {"capability_id": tool_name, "capability_name": tool_name},
                        FallbackReason.MUTATION_ALREADY_ATTEMPTED,
                        runtime_fallbacks,
                    )
                    if len(runtime_fallbacks) >= shared_fallback_budget:
                        fallback_budget_exhausted = True
                        break
                    continue
                if side_effect in _MUTATION_REPLAY_GUARD_EFFECTS:
                    attempted_mutations.add(mutation_signature)

                # Repeated-read guard: the policy re-issued a read it has already
                # run identically (same tool + args) since the last page change.
                # An identical read of a fixed payload/URL returns the SAME result,
                # so re-running it makes no progress -- refuse after 2 identical
                # tries and tell the model to use a DIFFERENT tool (e.g.
                # read_web_page for another source) or answer from what it has.
                # This deterministically breaks the model-agnostic re-query loop
                # without re-executing, and is reset on any nav-class action.
                #
                # SCOPED BY ACTION (_REPEATED_READ_GUARD_ACTIONS): only declared
                # read/query actions enter the guard. An action-class tool
                # (click/type) or a heavy-SPA settle-poll that legitimately
                # re-runs to await late-hydrated content, and an unclassified
                # tool (a test double with no meta.action), are NEVER intercepted
                # -- re-issuing them can genuinely make progress. This mirrors the
                # mutation-replay guard's side-effect gate above and is why
                # test_run_respects_max_steps' identical-args dummy_tool loop is
                # NOT collapsed (dummy_tool has no read action) while a real
                # static_data_query / read_web_page loop still is.
                #
                # For a static_data_query read (direct_fetch_data / tier-D page
                # grep) the ``query`` arg is only a FILTER over the SAME already-
                # fetched payload -- two reads that differ solely by ``query``
                # retrieve identical bytes and make no new progress, so a model
                # could dodge the exact-args guard by nudging the query string
                # each turn (observed live: Kimi looped 8x on C4/C7/C8 walking
                # "latest stable version" -> "...download" -> "...release" ...).
                # Collapse query-only variations of such a read to one signature
                # so the guard actually fires. ``path`` (a precise node lookup)
                # keeps its full args.
                tool_action = self._mounted_tool_action(mounted, tool_name)
                # Actuator preference: a MUTATING js expression must not stand in for
                # a click/type tool that is right there on the menu. Injecting a value
                # or dispatching a synthetic event bypasses H5, so it looks successful
                # while accomplishing nothing that counts -- live C15 did ALL of its
                # typing in ONE evaluate_js (typed_ref=True typed_category=True) and
                # still scored ok_browser_steps=0; live C10 used two in place of clicks
                # and scored 2 against a >=3 requirement. Both are far below the
                # read-substitution guard's 4-consecutive-reads threshold, which is why
                # counting reads could not catch this.
                #
                # A NARROWING, not a reversal, of the rule recorded at
                # _REPEATED_READ_GUARD_ACTIONS ("MUTATING JS is a real action and is
                # never intercepted"): it is refused ONLY while an equivalent actuator
                # exists, so a JS click-through on a page that compiled no actuator is
                # untouched, and READ-ONLY inspection is never affected (a live C25
                # passed on evaluate_js x7 of pure inspection).
                if (
                    tool_action == "evaluate_js"
                    and not _js_expression_is_read_only(arguments)
                    and not forced_readonly
                    and actuator_redirects < self._MAX_ACTUATOR_REDIRECTS
                    and _actuator_tool_available(mounted)
                ):
                    actuator_redirects += 1
                    logger.warning(
                        "actuator-preference guard fired: refused mutating js for %r "
                        "while an actuator was on the menu (redirect %d/%d)",
                        tool_name, actuator_redirects, self._MAX_ACTUATOR_REDIRECTS,
                    )
                    history.append({
                        "step": len(history) + 1,
                        "tool": "actuator_preferred",
                        "status": "failed",
                        "success": False,
                        "executed": False,
                        "synthetic": True,
                        "error": (
                            "That JavaScript would change the page directly, which "
                            "bypasses the real input path and does NOT count as "
                            "progress. This page has click_*/input_*/submit tools -- "
                            "use the one that performs this step instead. Read-only "
                            "JavaScript for inspection is still fine."
                        ),
                    })
                    corrective_driver_turns += 1
                    continue
                if (
                    tool_action == "static_data_query"
                    and isinstance(arguments, dict)
                    and "query" in arguments
                ):
                    read_args = {k: v for k, v in arguments.items() if k != "query"}
                    call_signature = (tool_name, argument_fingerprint(read_args))
                elif tool_action == "evaluate_js" and _js_expression_is_read_only(arguments):
                    # Same dodge, different arg: a pure-READ JS inspection of the
                    # SAME unchanged page makes no progress no matter how the
                    # expression is worded, so all read-only JS evals collapse to
                    # ONE signature (live C19: eight reworded `.product_pod`
                    # reads burned 8 of 20 steps). Reset on any nav-class action
                    # below, so inspecting a NEW page is always allowed again.
                    # Mutating JS falls through and keeps its exact args.
                    call_signature = (tool_name, "<js-read>")
                else:
                    call_signature = mutation_signature  # (tool_name, arg fingerprint)

                # Checked EVERY turn, deliberately outside the repeated-read
                # guard below. That guard only fires when the driver proposes the
                # SAME call twice, and the run this exists for varies its url
                # every turn (?page=2, ?page=3, ...) -- distinct signatures, so
                # the guard can never reach its threshold and an escalation
                # nested inside it is unreachable by construction. The condition
                # here is about the RESULTS already in history, not about what
                # the driver just proposed, so it belongs at turn scope.
                if (
                    not browser_escalated
                    and not mounted.get("browser_launched")
                    and tool_action in _REPEATED_READ_GUARD_ACTIONS
                ):
                    # `goal` enables the SINGLE-read signal: a successful,
                    # substantial read carrying none of the value kinds the goal
                    # seeks. Without it only the two-read signals apply, and R14
                    # spent 26 steps proving neither could ever fire -- every read
                    # a different url with different bytes, none unrenderable.
                    # A DIFFERENT SOURCE BEFORE A BROWSER. If the page read
                    # carries none of the sought value kinds and an unread
                    # alternate exists, read that instead: rendering a page that
                    # does not hold the data cannot produce it. Measured on four
                    # off-board failures that had reached a page merely MENTIONING
                    # the subject -- a filing index, a list article. The browser
                    # escalation keeps its turn when nothing is left to try,
                    # because a JS shell is the other cause of a valueless read.
                    other_source = _next_source_to_try(history, goal, extra_sources)
                    if other_source and other_source not in redirected_sources:
                        redirected_sources.add(other_source)
                        logger.info(
                            "the page read carries none of the values sought -- "
                            "trying another resolved source: %s", other_source,
                        )
                        tool_name = "read_web_page"
                        arguments = {"url": other_source, "query": goal}
                        tool_action = "web_read"
                        needs_browser = None
                    else:
                        needs_browser = _url_needing_a_browser(history, goal=goal)
                    if needs_browser:
                        browser_escalated = True
                        logger.info(
                            "browserless reads are not serving these pages -- "
                            "opening %s in a browser", needs_browser,
                        )
                        tool_name = "navigate"
                        arguments = {"url": needs_browser}
                        tool_action = "navigate"
                        call_signature = (tool_name, argument_fingerprint(arguments))

                # THE LOOP ALREADY DID THIS RECOMPILE, AND THE STEP IS NOT FREE.
                # After every successful nav-class action the loop awaits
                # `refresh_schemas(settle=True)` and re-surfaces mounted["tools"]
                # from the fresh registry seed -- so when the driver's very next
                # proposal is `recompile_page`, it is asking to rebuild the tree
                # it was just handed. Certain, not heuristic: the flag is raised
                # only where the loop's own refresh returned.
                #
                # MEASURED, C24 at this HEAD: the failing run spent steps 4, 18
                # and 22 on exactly this (after click, after evaluate_js, after
                # evaluate_js) and ended max_steps_reached at 22 of 22, while the
                # passing run of the same class spent two and finished with four
                # steps in hand. 3 of 22 on a class that failed by fewer.
                #
                # A recompile after a NON-nav action (C24 step 7, after
                # extract_content) is real work and is untouched -- nothing
                # refreshed, so the flag is down.
                if self._recompile_would_be_redundant(
                    tool_action,
                    refreshed=tools_refreshed_since_last_step,
                    refusals=redundant_recompile_refusals,
                ):
                    redundant_recompile_refusals += 1
                    # WARNING, not info, and the reason is recorded a few
                    # hundred lines below at the read-substitution guard: the
                    # in-loop guards logged at info, the board runs at warning,
                    # and there was no way to tell whether either had EVER fired
                    # live. A guard you cannot see fire is a guard you cannot
                    # tune. `actuator-preference guard fired` is the precedent.
                    logger.warning(
                        "redundant-recompile guard: the tool menu was rebuilt "
                        "after the last action -- refusing recompile "
                        "(refusal %d this run; the corrective-turn budget is "
                        "what ends a driver that never adapts)",
                        redundant_recompile_refusals,
                    )
                    last_result = {
                        "status": "failed",
                        "success": False,
                        "executed": False,
                        "synthetic": True,
                        "tool": tool_name,
                        "step": len(history) + 1,
                        "error": (
                            "The page was ALREADY rebuilt after your last action "
                            "and the tool list you can see is the current one -- "
                            "rebuilding it again returns the same tools and costs "
                            "you a step you need. Choose the tool that performs "
                            "the next part of the goal, read the page "
                            "(extract_page_content / query_semantic_data) if you "
                            "need to see it, or reply done with the answer."
                        ),
                    }
                    history.append(last_result)
                    corrective_driver_turns += 1
                    continue

                # MARKING THE SAME PAGE AGAIN IS NOT PROGRESS. 71df2e9 moved
                # visual marking from step 19 to step 6 and got C24 through
                # login, cart and the checkout fields -- then the run produced
                # FIVE mark/click pairs and still hit max_steps_reached. Escaping
                # the read loop had created a marking loop, because `visual_mark`
                # is not in _REPEATED_READ_GUARD_ACTIONS and 71df2e9's bound
                # covers only this guard's own steer, not the driver's choices.
                #
                # Counted per PAGE, since the tool takes no arguments and a
                # (tool, args) signature cannot tell a re-mark after a real
                # navigation from a stuck one.
                if tool_action == "visual_mark" and self._marking_is_stuck(
                    marks_per_page, self._session_page_url(session_id)
                ):
                    logger.info(
                        "visual marking has drawn this page %d times without "
                        "progress -- refusing a further mark",
                        self._MAX_MARKS_PER_PAGE,
                    )
                    last_result = {
                        "status": "failed",
                        "success": False,
                        "executed": False,
                        "synthetic": True,
                        "tool": tool_name,
                        "step": len(history) + 1,
                        "error": (
                            "You have already marked this page "
                            f"{self._MAX_MARKS_PER_PAGE} times and the numbered "
                            "boxes are in the history above -- marking it again "
                            "redraws the same boxes and makes no progress. Either "
                            "CLICK one of the elements you have already been "
                            "shown, take a different action that changes the page "
                            "(type into a field, navigate, submit), or reply done "
                            "with the answer from what you already have."
                        ),
                    }
                    history.append(last_result)
                    corrective_driver_turns += 1
                    continue

                if (
                    tool_action in _REPEATED_READ_GUARD_ACTIONS
                    and not forced_readonly
                    and repeated_calls.get(call_signature, 0) >= 2
                ):
                    # Deterministic tool-steering: if the GOAL explicitly names a
                    # URL the agent has not read yet (a required second source),
                    # name it exactly and direct read_web_page(url=...) -- the
                    # capable model then does not have to infer which tool reads
                    # a second URL (the C6 multi-source loop, where the model kept
                    # re-filtering source #1 instead of reading the goal's #2).
                    unread_url = _first_unread_goal_url(goal, history)
                    if unread_url is None and self._web_read_available(mounted):
                        # No unread source named by the goal -- but the answer may
                        # simply be further down a paginated list. The tail of a
                        # list is a real destination (a project's FIRST release,
                        # the oldest post), and every list view puts it on a later
                        # page. Live, a driver told in plain words that the value
                        # "may be on a LATER PAGE" re-proposed the same first-page
                        # read until the run ended: telling a model to paginate
                        # does not make it paginate, so advance the read the same
                        # deterministic way this guard already redirects.
                        for previous in reversed(history):
                            if not isinstance(previous, dict) or previous.get("success") is False:
                                continue
                            read_url = str((previous.get("args") or {}).get("url") or "")
                            if not read_url:
                                continue
                            page_text = _evidence_payload_text(
                                _entry_evidence_payload(previous)
                            )
                            # A goal asking for the EARLIEST item wants the tail
                            # of the list, and the pager already names the
                            # furthest page it can see. Walking there costs one
                            # step per page: measured on R14, 26 steps forward
                            # and the budget gone before Flask 0.1.
                            #
                            # Repeatable, deliberately. A pager shows a WINDOW of
                            # page numbers -- github's releases page offers 1-4
                            # while the list runs further -- so one jump lands
                            # mid-list and the next pager names a higher page
                            # again. `_last_page_url` only ever returns a page
                            # STRICTLY higher than the one being read, so each
                            # jump advances and the sequence terminates at the
                            # real tail. It falls back to the ordinary walk
                            # whenever no pager is visible.
                            following = None
                            if _goal_wants_the_oldest(goal):
                                following = _last_page_url(page_text, read_url)
                            if not following:
                                following = _next_page_url(page_text, read_url)
                            if following and following not in redirected_sources:
                                unread_url = following
                                break
                    if unread_url and self._web_read_available(mounted):
                        redirected_sources.add(unread_url)
                        # DETERMINISTIC redirect (not a nudge): the model is stuck
                        # re-reading source #1, but the goal explicitly names a URL
                        # it has NOT read yet (a required second source). Rather
                        # than nudge-and-hope (observed: the model ignores the
                        # nudge and keeps re-filtering source #1), Hydra fetches
                        # the second source ITSELF by redirecting this turn to
                        # read_web_page(that URL). Hydra ENSURES the goal's named
                        # sources are read; it does not depend on the model
                        # choosing the tool. Once read, the URL clears from
                        # _first_unread_goal_url, so this fires at most once per
                        # un-read goal URL (no loop). This is the C6 multi-source
                        # fix: max task-completion via deterministic tool-steering.
                        logger.info(
                            "repeated-read guard: redirecting stuck %r to read_web_page(%s)",
                            tool_name, unread_url,
                        )
                        tool_name = "read_web_page"
                        # Pass the goal as the query so the read surfaces the
                        # fact-relevant lines (which may sit far past a raw-head
                        # truncation), not just the page head.
                        arguments = {"url": unread_url, "query": goal}
                        tool_action = "web_read"
                        call_signature = (tool_name, argument_fingerprint(arguments))
                        # fall through to call_tool below -- do NOT block/continue.
                    elif not visual_escalated and self._visual_marking_available(mounted):
                        # NO ADDRESS EXISTS, SO STOP READING AND ACT DIFFERENTLY.
                        # Every branch above is address-based -- another resolved
                        # source, a browser escalation, a goal-named url, the next
                        # paginated page. MEASURED at the moment this guard fires,
                        # the mount holds no url but the page already read:
                        #
                        #   MOUNT KEYS: browser_launched, capabilities, catalog,
                        #     catalog_id, execution_context, resources, route_plan,
                        #     session_id, status, target, tools
                        #   target: <the mounted root>   <- the page already read
                        #   TOOLS: 3  TOOLS CARRYING A URL: 1  <- the same root
                        #   NO `links` key anywhere
                        #
                        # So they all fail and the run reaches the refusal below and
                        # dies. Four attempts to fix this by finding a BETTER ADDRESS
                        # were dead ends (one shipped as a confirmed no-op), because
                        # there is no address to find.
                        #
                        # The escalation that needs no url is a different ACTION
                        # CLASS. Board 12's C24 proves it works and that only the
                        # sequencing was wrong: after six recompile_page calls it
                        # reached `mark_visual_elements -> click_marked_element` at
                        # step 19 of 22, and BOTH succeeded -- too late to finish.
                        #
                        # Tried AFTER the address branches on purpose: reading the
                        # right page beats marking the wrong one.
                        visual_escalated = True
                        logger.info(
                            "repeated-read guard: no destination left for stuck %r -- "
                            "escalating off the read path to visual marking",
                            tool_name,
                        )
                        tool_name = "mark_visual_elements"
                        arguments = {}
                        tool_action = "visual_mark"
                        call_signature = (tool_name, argument_fingerprint(arguments))
                        # fall through to call_tool below -- do NOT block/continue.
                    else:
                        if tool_action == "evaluate_js":
                            # A stuck JS INSPECTION needs different advice than a
                            # stuck read: "read another URL" is nonsense mid-page.
                            # Tell it what actually breaks the loop -- act, or
                            # answer from the DOM it has already dumped twice.
                            refusal = (
                                f"You already ran {tool_name!r} twice to INSPECT this same page and "
                                "both results are in the history above -- rewording the expression "
                                "returns the same DOM and makes no progress. Do NOT re-inspect. "
                                "Either take an ACTION that changes the page (click a link, type "
                                "into a field, navigate) or reply done with the answer from what "
                                "you already read."
                            )
                        else:
                            refusal = (
                                f"You already ran {tool_name!r} twice against this same content "
                                "and its result is in the history above -- reading it again (even "
                                "with a different query filter) returns the same bytes and makes "
                                "no progress. Reply done with the answer from what you already "
                                "have, or use a DIFFERENT tool (e.g. read_web_page to read another "
                                "URL/source)."
                            )
                        # Restating a refused call's correction verbatim is the
                        # single biggest waste of a run's budget. Escalate once,
                        # then stop -- the outer corrective ceiling stays as the
                        # backstop for a driver that fumbles in VARIED ways.
                        refusal_repeats[call_signature] = (
                            refusal_repeats.get(call_signature, 0) + 1
                        )
                        repeats = refusal_repeats[call_signature]
                        rescued = False
                        if repeats >= self._MAX_IDENTICAL_CORRECTIONS:
                            # RENDER BEFORE GIVING UP. Measured on OB09: the run
                            # ended here at 2 steps of 26 with browser_launched
                            # False, having re-read a JS-drawn chart whose figure
                            # only exists once rendered. Every branch above is a
                            # different ADDRESS or a different TOOL CLASS; none of
                            # them is "the same page, through a path that can
                            # render it", and the visual-marking branch cannot
                            # help because it needs the browser that never
                            # launched. A real render of that page carries the
                            # answer the run was about to abandon.
                            rescue_url = _rescue_by_rendering(
                                history,
                                browser_launched=bool(mounted.get("browser_launched")),
                                already_escalated=browser_escalated,
                            )
                            if rescue_url:
                                browser_escalated = True
                                rescued = True
                                logger.info(
                                    "correction budget spent on %r -- opening %s in a "
                                    "browser rather than ending the run with %d steps left",
                                    tool_name, rescue_url, max_steps - executed_tool_steps,
                                )
                                tool_name = "navigate"
                                arguments = {"url": rescue_url}
                                tool_action = "navigate"
                                call_signature = (tool_name, argument_fingerprint(arguments))
                                # fall through to call_tool -- do NOT block/continue.
                            else:
                                logger.warning(
                                    "agent loop stopping: %r was refused %d times and the "
                                    "driver proposed it again -- restating the correction "
                                    "buys nothing",
                                    tool_name, repeats - 1,
                                )
                                correction_budget_exhausted = True
                                break
                        if not rescued:
                            if repeats > 1:
                                offered = ", ".join(
                                    sorted({
                                        str(t.get("name"))
                                        for t in (mounted.get("tools") or [])
                                        if isinstance(t, dict) and t.get("name")
                                    })
                                )[:400]
                                # NAME ONE, AND NAME IT FIRST. Directions without
                                # an address are what the driver kept failing to
                                # act on. Reads carry their page's own links since
                                # 92d0ae3, so a concrete unread page can be offered
                                # -- but appended LAST it fell past `llm_policy`'s
                                # 600-char guidance render cap on any realistic
                                # mount (710 chars at 7 tools), so the driver never
                                # saw it. The builder puts it in front; see its
                                # docstring for the measurement.
                                unread = _unread_link_from_history(history)
                                refusal = build_repeated_call_refusal(offered, unread)
                            last_result = {
                                "status": "failed",
                                "success": False,
                                "executed": False,
                                "synthetic": True,
                                "tool": tool_name,
                                "step": len(history) + 1,
                                "error": refusal,
                            }
                            history.append(last_result)
                            corrective_driver_turns += 1
                            continue

                # Live page URL BEFORE the action, so a JS-driven navigation
                # (evaluate_js running e.g. `<el>.click()`) can be detected
                # after the post-action recompile settles -- see the landing-
                # page observation below.
                before_url = self._session_page_url(session_id)
                trace_session = self.sdk.kernel.sessions.get(session_id)
                if isinstance(trace_session, dict):
                    trace_session["_next_trace_index"] = len(trace)
                step_timeout = self._agent_step_timeout()
                executed_tool_steps += 1
                # A real step is about to run, so the loop's last refresh no
                # longer describes "the tree the driver was just handed". Cleared
                # HERE rather than after the call, so an exception or a timeout
                # on this step cannot leave the flag standing and refuse the
                # legitimate recompile that follows a failure.
                tools_refreshed_since_last_step = False
                try:
                    if step_timeout > 0:
                        # Per-step wall-clock watchdog: a single tool call that
                        # HANGS (a heavy-SPA navigation that never settles, an
                        # actionability wait behind an overlay, a huge-DOM
                        # evaluate, or a dying browser whose Playwright calls
                        # block instead of raising) must never consume the whole
                        # run. wait_for cancels the stuck call on timeout, and
                        # call_tool's own `except BaseException` reverts the
                        # session's EXECUTING->READY state on that cancellation,
                        # so the loop can safely record a failed step and move
                        # on -- the run returns bounded partial progress instead
                        # of being cancelled by the caller's outer wall-clock at
                        # zero recorded steps.
                        last_result = await asyncio.wait_for(
                            self.call_tool(session_id, tool_name, arguments),
                            timeout=step_timeout,
                        )
                    else:
                        last_result = await self.call_tool(
                            session_id,
                            tool_name,
                            arguments,
                        )
                except asyncio.TimeoutError:
                    logger.warning(
                        "agent-loop: step %d (%s) exceeded the %.0fs per-step "
                        "wall-clock budget; recording a timed-out step and "
                        "continuing so the run returns partial progress.",
                        len(history) + 1,
                        tool_name,
                        step_timeout,
                    )
                    last_result = {
                        "status": "failed",
                        "success": False,
                        "tool": tool_name,
                        "error": (
                            f"step exceeded the {step_timeout:.0f}s per-step "
                            "wall-clock budget (HYDRA_AGENT_STEP_TIMEOUT)"
                        ),
                        "fallback_reason": FallbackReason.BUDGET_EXHAUSTED.value,
                    }
                    self._record_fallback(
                        self.sdk.kernel.sessions.get(session_id),
                        {"capability_id": tool_name, "capability_name": tool_name},
                        FallbackReason.BUDGET_EXHAUSTED,
                        runtime_fallbacks,
                    )
                except (KeyError, ValueError, BrowserNavigationError) as exc:
                    # An LLM can name a tool that isn't registered or pass
                    # malformed arguments; a browser action can fail its H5
                    # navigation with a typed BrowserNavigationError. Record it
                    # as a failed step the next prompt can see and correct,
                    # rather than crashing the run.
                    if isinstance(exc, BrowserNavigationError):
                        exc_reason = self._coerce_fallback_reason(
                            exc.fallback_reason,
                            FallbackReason.STRUCTURED_CALL_FAILED,
                        )
                    elif isinstance(exc, KeyError):
                        exc_reason = FallbackReason.STALE_CAPABILITY
                    else:
                        exc_reason = FallbackReason.MISSING_ARGUMENTS
                    last_result = {
                        "status": "failed",
                        "success": False,
                        "tool": tool_name,
                        "error": str(exc),
                        "fallback_reason": exc_reason.value,
                    }
                    # Route this through the SAME typed FallbackReason
                    # machinery `execute()` uses instead of a bare dict, so
                    # `runtime_fallbacks` becomes the one shared retry budget
                    # for both the deterministic walk and the LLM policy loop.
                    self._record_fallback(
                        self.sdk.kernel.sessions.get(session_id),
                        {"capability_id": tool_name, "capability_name": tool_name},
                        exc_reason,
                        runtime_fallbacks,
                    )
                # Stamp the tool name + step index the prompt renderer reads
                # (LLMPolicy._build_prompt reads h["tool"]/h["step"]). call_tool
                # returns "tool_name", not "tool", and no step index -- without
                # this every history line renders "step ?: ? -> ..." and the
                # model cannot see which fields it has already filled.
                if isinstance(last_result, dict):
                    last_result.setdefault("tool", tool_name)
                    last_result.setdefault("executed", True)
                    last_result.setdefault("synthetic", False)
                    last_result["step"] = len(history) + 1
                    # Record a read/nav URL arg so _first_unread_goal_url can tell
                    # which goal-named sources were ALREADY fetched -- the top-
                    # level call_tool result does not echo args, so without this a
                    # successful read_web_page never "clears" its URL and both the
                    # multi-source gate and the repeated-read redirect keep
                    # steering back to the same source forever (observed: C6
                    # thrashed re-reading Wikipedia instead of synthesizing). Only
                    # the url is recorded -- never other args, which may carry
                    # secrets (passwords, tokens).
                    #
                    # A tool that reads "whatever page is already loaded" rather
                    # than an explicit target (extract_page_content,
                    # query_semantic_data, semantic_extract, a read-only
                    # evaluate_js) never puts a url in its OWN arguments -- so
                    # without a fallback its entry carries none at all, and
                    # _derive_multisource_answer (which keys each source on this
                    # SAME args["url"], else the tool name) collapses every one
                    # of this run's same-tool browser-native reads onto ONE
                    # tool-name key: three pages read via extract_page_content
                    # overwrite a single slot instead of occupying three, and
                    # only the LAST page's evidence survives. before_url -- the
                    # live page THIS step actually read, captured above before
                    # the call for the JS-navigation check -- is exactly that
                    # source for a same-page read, so it is the correct
                    # fallback key. Scoped to declared read/query actions
                    # (_REPEATED_READ_GUARD_ACTIONS): merely being ON a
                    # goal-named URL during a click/type/navigate must not
                    # count as having READ it.
                    nav_url = arguments.get("url") if isinstance(arguments, dict) else None
                    if not nav_url and before_url and tool_action in _REPEATED_READ_GUARD_ACTIONS:
                        nav_url = before_url
                    if nav_url:
                        last_result.setdefault("args", {"url": nav_url})
                # A navigate the site CHALLENGED is a wall met inside the loop.
                # The challenge stays in the record as the failed step it was;
                # if a different route serves the page, that is recorded as its
                # own entry and becomes what the driver reads next.
                served_after_wall = await self._serve_after_in_loop_wall(
                    last_result, tool_action, arguments, goal
                )
                history.append(last_result)
                if served_after_wall is not None:
                    history.append(served_after_wall)
                    last_result = served_after_wall
                # A tool actually ran this turn, so the no-progress watchdog
                # resets -- it only fires on CONSECUTIVE non-executing turns.
                consecutive_no_execution = 0
                # Same rule for the corrective-turn ceiling. Counting fumbles over
                # a run's whole lifetime killed drivers that were progressing
                # fine: measured, a driver that mistyped a tool name every other
                # turn was stopped "after 8 corrective driver turns with 7
                # successful tool step(s)". A driver that never executes anything
                # still trips the cap, because nothing here ever runs for it.
                corrective_driver_turns = 0
                # Count this (tool, args) toward the repeated-read guard (only a
                # successful call -- a failed one may legitimately be retried).
                if last_result.get("success") is not False:
                    repeated_calls[call_signature] = repeated_calls.get(call_signature, 0) + 1
                    # Read-substitution guard. The counter above is per-(tool, args),
                    # so a run of DIFFERENT read tools trips nothing -- which is how
                    # a driver can probe forever on a goal that needs an action.
                    if tool_action in _REPEATED_READ_GUARD_ACTIONS:
                        consecutive_reads += 1
                    else:
                        if tool_action in _ACTUATOR_ACTIONS or tool_action == "navigate":
                            action_steps_taken += 1
                        consecutive_reads = 0
                    if (
                        consecutive_reads >= self._MAX_CONSECUTIVE_READS_ON_ACTION_GOAL
                        and action_steps_taken <= self._MAX_PRIOR_ACTIONS_FOR_READ_GUARD
                        and read_substitution_notes < self._MAX_READ_SUBSTITUTION_NOTES
                    ):
                        # Deferred import: sdk <-> orchestrator cycle (same pattern
                        # as _scout_worth_attempting's use of this classifier).
                        from ..sdk import _goal_requires_browser_action

                        if _goal_requires_browser_action(goal):
                            # A NOTE, not a refusal or a redirect: Hydra cannot know
                            # WHICH action the goal needs, so inventing one would be
                            # worse than saying nothing. Rendered next turn via the
                            # history entry's `error` (llm_policy's `note:`), the
                            # same channel the grounding bounce uses, and bounded so
                            # an ignored note cannot crowd the prompt every turn.
                            # Logged, not silent. Both in-loop guards appended their
                            # corrective note without a single log line, so there was no
                            # way to tell whether either had EVER fired live -- and every
                            # failure I have measured since (C15: 1 read, C10: 2, C24: 3)
                            # sat UNDER this threshold of 4, while C19/C25 ran
                            # evaluate_js x5/x7 and were never checked. Tuning a
                            # threshold without knowing whether the guard fires is how
                            # the last two threshold changes went wrong.
                            logger.warning(
                                "read-substitution guard fired: %d consecutive reads on "
                                "an action goal (note %d/%d)",
                                consecutive_reads, read_substitution_notes + 1,
                                self._MAX_READ_SUBSTITUTION_NOTES,
                            )
                            history.append({
                                "step": len(history) + 1,
                                "tool": "read_substitution_guard",
                                "status": "failed",
                                "success": False,
                                "executed": False,
                                "synthetic": True,
                                "error": (
                                    f"You have made {consecutive_reads} inspection calls "
                                    "in a row without taking an action. This goal requires "
                                    "a real browser ACTION (click / type / submit) to make "
                                    "progress -- inspecting the page again will not complete "
                                    "it. Choose the click_* / input_* / submit tool that "
                                    "performs the next step of the goal."
                                ),
                            })
                            read_substitution_notes += 1
                            consecutive_reads = 0
                _record_executed_step(
                    trace,
                    last_result,
                    tool=str(tool_name),
                    action=str((last_result or {}).get("action") or "") or None,
                    args={"url": arguments["url"]}
                    if isinstance(arguments, dict) and arguments.get("url")
                    else None,
                )
                # A financial/destructive action or an unsolvable MFA challenge
                # pauses the run for a human -- stop, keep the session mounted so
                # HydraSDK.resume() can complete it, and surface the pause.
                if last_result.get("status") == "pending_human":
                    pending_result = last_result
                    break
                if (
                    last_result.get("status") != "pending_human"
                    and last_result.get("success") is False
                    and not last_result.get("fallback_reason")
                ):
                    # call_tool returned normally (no exception) but the call
                    # itself failed -- record the SAME typed fallback the
                    # deterministic walk records for an unsuccessful route, so
                    # it counts against the one shared retry budget too.
                    self._record_fallback(
                        self.sdk.kernel.sessions.get(session_id),
                        {"capability_id": tool_name, "capability_name": tool_name},
                        FallbackReason.STRUCTURED_CALL_FAILED,
                        runtime_fallbacks,
                    )
                if len(runtime_fallbacks) >= shared_fallback_budget:
                    fallback_budget_exhausted = True
                    break
                if (
                    policy is None
                    and last_result.get("status") == "completed"
                    and last_result.get("verification", {}).get("passed") is True
                ):
                    break
                if policy is None and not self._is_read_only(mounted, tool_name):
                    break
                session = self.sdk.kernel.sessions.get(session_id)
                if session is not None:
                    # After an action that likely changed the page
                    # (navigate/click/submit), recompile the live AXTree so the
                    # NEXT step sees the new page's tools. Successful nonzero
                    # scrolls get up to three recompiles per action-progress phase
                    # when the goal requires browser interaction: controls can be
                    # multiple viewports down, but feed scrolling stays bounded.
                    # Best-effort: a refresh failure must not crash the loop, and
                    # read-only/structured actions skip it (nothing changed).
                    executed_action = ""
                    step_trace = last_result.get("trace")
                    if isinstance(step_trace, list) and step_trace and isinstance(step_trace[0], dict):
                        executed_action = str(step_trace[0].get("action") or "")
                    scroll_discovery = False
                    if (
                        last_result.get("success") is not False
                        and executed_action == "scroll"
                        and scroll_discovery_counts.get(action_steps_taken, 0)
                        < self._MAX_SCROLL_DISCOVERY_REFRESHES
                    ):
                        from ..sdk import _goal_requires_browser_action

                        scroll_x = arguments.get("x", 0)
                        scroll_y = arguments.get("y", 250)
                        if not isinstance(scroll_x, (int, float)):
                            scroll_x = 0
                        if not isinstance(scroll_y, (int, float)):
                            scroll_y = 250
                        # The shared classifier includes ``scroll`` itself. Strip
                        # that verb here so a read-only "scroll the feed and read"
                        # goal stays cheap; discovery is warranted only when some
                        # OTHER requested browser action may have appeared below.
                        post_scroll_goal = re.sub(
                            r"\bscroll(?:s|ed|ing)?\b", "", goal, flags=re.IGNORECASE
                        )
                        scroll_discovery = bool(
                            (scroll_x or scroll_y)
                            and _goal_requires_browser_action(post_scroll_goal)
                        )
                        if scroll_discovery:
                            # Count the attempt before awaiting it, so a timeout or
                            # compiler failure cannot turn repeated scrolls into a
                            # recompile loop.
                            scroll_discovery_counts[action_steps_taken] = (
                                scroll_discovery_counts.get(action_steps_taken, 0) + 1
                            )
                    if (
                        last_result.get("success") is not False
                        and (
                            executed_action in _AGENT_LOOP_NAV_ACTIONS
                            or scroll_discovery
                        )
                    ):
                        # The page changed, so prior read results are stale: a
                        # re-read (even with identical args, e.g. extract_page_
                        # content) is now legitimate. Clear the repeated-read
                        # counters so the guard never penalises a genuine
                        # post-navigation re-read.
                        repeated_calls.clear()
                        # WS4c: the page changed, so the visual-mark boxes (and
                        # their numbered indices) are gone from the DOM -- drop
                        # the element map so the synthesized click_marked_element
                        # tool disappears until the driver re-marks the new page.
                        # ...but ONLY when the page actually changed. `id_click` is a
                        # nav-class action that frequently does NOT navigate (opening a
                        # menu, toggling a panel), and popping the map then forces the
                        # driver to re-mark before it can click the next box -- two steps
                        # per click. Live C24 after the merge: 18 steps ending in
                        # `max_steps_reached`, 2/2 runs, with visual_mark/id_click churn
                        # burning 5 of them, against 10 steps pre-merge.
                        #
                        # Fail-safe: if the URL cannot be read, pop as before. A stale map
                        # after a real navigation would point at boxes that no longer
                        # exist, which is the worse error.
                        _keep_marks = False
                        if executed_action == "id_click":
                            try:
                                _pg = session.get("page") or session.get("_page")
                                _now_url = getattr(_pg, "url", None) if _pg else None
                                _keep_marks = bool(
                                    _now_url and _now_url == session.get("_marks_url")
                                )
                            except Exception:  # noqa: BLE001 - fail safe to popping
                                _keep_marks = False
                        if not _keep_marks:
                            session.pop("_last_element_map", None)
                            session.pop("_marks_url", None)
                        try:
                            # settle=True: after a browser nav/click/submit the
                            # page may still be streaming async content (fares,
                            # prices, hydrated panels); wait a bounded amount for
                            # it to settle before recompiling so the next step
                            # reads results, not a stale loading shell.
                            #
                            # EXPLICITLY BOUNDED: this runs outside the per-step
                            # watchdog, so without a cap its internal ceilings
                            # (~34s settle + compile_tree's 60s) add up to ~94s
                            # per nav step that no budget counts -- the measured
                            # cause of the 87-103s/step heavy tail. A recompile
                            # that overruns is a best-effort loss (the tool menu
                            # stays as-is), exactly like the pre-existing
                            # exception path, and is far cheaper than starving
                            # every remaining step.
                            recompile_bound = self._post_nav_recompile_timeout()
                            if recompile_bound > 0:
                                await asyncio.wait_for(
                                    self.sdk.refresh_schemas(session_id, settle=True),
                                    timeout=recompile_bound,
                                )
                            else:
                                await self.sdk.refresh_schemas(session_id, settle=True)
                            # Raised only HERE -- after the await returned. A
                            # refresh that timed out or threw leaves the menu
                            # stale, and the driver's own recompile is then real
                            # work that must go through (both except branches
                            # below deliberately leave the flag down).
                            tools_refreshed_since_last_step = True
                        except asyncio.TimeoutError:
                            logger.warning(
                                "agent-loop post-nav recompile exceeded its %.0fs bound; "
                                "continuing with the existing tool menu",
                                self._post_nav_recompile_timeout(),
                            )
                        except Exception as exc:  # noqa: BLE001 - best-effort recompile
                            logger.debug("agent-loop refresh_schemas skipped: %s", exc)
                        # A raw `evaluate_js` that navigated (e.g. `<a>.click()`)
                        # returns only the JS value ("undefined") -- its result
                        # tells the reasoner NOTHING about the page it just
                        # landed on, unlike navigate/click which report where
                        # they went. Without a landing observation the model
                        # keeps reasoning about the PRIOR page and re-issues
                        # stale-page queries until its budget is gone (the C19
                        # flail). Now that the recompile has settled the
                        # navigation, surface the new page's content into this
                        # step's observation so the next turn sees where it is.
                        if executed_action == "evaluate_js":
                            after_url = self._session_page_url(session_id)
                            if after_url and after_url != before_url:
                                self._annotate_landing_observation(
                                    last_result, session, after_url
                                )
                    mounted = self._surface(session_id, mounted)
                    # Surface the session's CURRENT tool projection. The policy
                    # reads ``mounted.get("tools", ...)`` first, but _surface only
                    # refreshes "capabilities"/"catalog" -- so after a navigation
                    # recompile regenerated the new page's tools, "tools" stayed
                    # the PRE-navigation set (e.g. the login-page catalog after the
                    # agent had already reached the product grid). The agent then
                    # kept choosing from stale tools -- no add-to-cart existed in
                    # them -- and flailed with evaluate_js. Keep "tools" in lockstep
                    # with the recompiled catalog.
                    fresh_tools = session.get("_registry_seed_tools")
                    if isinstance(fresh_tools, list) and fresh_tools:
                        mounted["tools"] = list(fresh_tools)
                    # WS4c: while a fresh visual-mark element map exists, surface
                    # a synthesized click_marked_element tool (id_click) so the
                    # driver can click a numbered mark. Re-derived from state
                    # every turn -- it survives the lockstep overwrite above and
                    # auto-disappears once _last_element_map is popped (page
                    # rebuild/nav), so it needs no separate cleanup.
                    if session.get("_last_element_map"):
                        _tools = mounted.get("tools")
                        if isinstance(_tools, list) and not any(
                            isinstance(t, dict) and t.get("name") == "click_marked_element"
                            for t in _tools
                        ):
                            mounted["tools"] = list(_tools) + [dict(_CLICK_MARKED_ELEMENT_TOOL)]
                if policy is not None:
                    from ..llm_policy import interaction_goal_completion_proven

                    if interaction_goal_completion_proven(goal, history):
                        logger.info(
                            "agent loop accepted verifier-backed ordered goal completion "
                            "after %d executed step(s)",
                            executed_tool_steps,
                        )
                        # Observe what the final action produced BEFORE leaving the
                        # loop -- otherwise the run completes the task and carries
                        # no retrieved evidence that it did (see the method's
                        # docstring; live C24 on board 9).
                        await self._capture_completion_evidence(session_id, history)
                        policy_completed = True
                        break
            else:
                # The proof may have arrived on the very last permitted step, in
                # which case the loop exits here without ever re-checking it (see
                # _completion_proven_at_budget_end; live board-10 C17a). Holding
                # verifier-backed completion proof and reporting a budget overrun
                # is simply wrong.
                if self._completion_proven_at_budget_end(goal, history):
                    logger.info(
                        "agent loop reached its step budget WITH verifier-backed "
                        "completion proof after %d executed step(s); reporting "
                        "completed rather than max_steps_reached",
                        executed_tool_steps,
                    )
                    await self._capture_completion_evidence(session_id, history)
                    policy_completed = True
                else:
                    budget_exhausted = True
            if pending_result is None:
                await self._persist_session(session_id, trace)
        finally:
            # Tear down the policy's persistent claude-code session (if any) so
            # the long-lived `claude` process never leaks past a run (WS5).
            _pol_aclose = getattr(policy, "aclose", None)
            if callable(_pol_aclose):
                try:
                    await _pol_aclose()
                except Exception:  # noqa: BLE001 - teardown is best-effort
                    pass
            try:
                run_artifacts = await self._drain_file_transfers(session_id)
            except Exception as exc:  # noqa: BLE001 - teardown must still run
                logger.warning(
                    "agent-loop: file transfer drain failed during teardown (%s)",
                    exc.__class__.__name__,
                )
            # Do NOT close a paused session -- it must stay alive for resume().
            if pending_result is None:
                closed = await self.close(session_id)
            else:
                closed = {"execution_context": None}

        if pending_result is not None:
            pending_action = pending_result.get("pending_action", {})
            legacy_pending = {
                "session_id": session_id,
                "status": "pending_human",
                "kind": pending_result.get("kind"),
                "stop_reason": "human_confirmation_required",
                "pending_action": pending_action,
                "resume_id": pending_action.get("resume_id"),
                "steps": initial_executed_steps + executed_tool_steps,
                "trace": trace,
                "results": history,
                "catalog_id": mounted.get("catalog_id"),
                "route_plan": mounted.get("route_plan", {}),
                "browser_launched": bool(mounted.get("browser_launched", False)),
                "artifacts": run_artifacts,
            }
            return merge_legacy_run_result(run_request, legacy_pending, run_id=session_id)

        # Stamp a final answer onto the last history entry (the exact key
        # run_contract._extract_answer reads) so a goal-question run carries a
        # concrete answer instead of null. Prefer an answer the policy emitted
        # with its "done" signal; otherwise DETERMINISTICALLY derive one from
        # the verified evidence already collected (same evidence -> same
        # answer). Never overwrite an answer a tool result legitimately
        # produced, and only stamp a non-empty string -- a run with no
        # deterministic evidence stays honestly answerless.
        if history and isinstance(history[-1], dict):
            existing_answer = history[-1].get("answer")
            already_answered = (
                isinstance(existing_answer, str) and bool(existing_answer.strip())
            )
            if not already_answered:
                # Prefer the policy's done+answer ONLY when it is GROUNDED in the
                # retrieved evidence -- an answer asserting a number absent from
                # what the run actually retrieved is a model-knowledge
                # fabrication (the "Python 3.13" synthesized while the page said
                # 3.14.6). An ungrounded policy answer falls back to the
                # deterministic evidence-derived answer (grounded by
                # construction), which yields None -> honest answerless run when
                # the evidence truly lacks the answer.
                # Narrowed into a local so the .strip() below is provably on a str:
                # mypy cannot infer that a truthy `policy_grounded` implies
                # `policy_answer is str`. Same runtime behaviour, checkable statically.
                answer_text = policy_answer if isinstance(policy_answer, str) else ""
                policy_grounded = bool(
                    answer_text.strip()
                    and _answer_grounded_in_evidence(answer_text, history, goal)
                )
                # Explicit union: the branches below yield str OR None (the
                # multi-source combiner, synthesis, and the evidence fallback all
                # return Optional), and mypy would otherwise pin this to `str` from
                # the first assignment.
                derived: str | None
                if policy_grounded:
                    derived = answer_text.strip()
                else:
                    # COMPOSE an answer from the gathered evidence FIRST. Every
                    # rung below returns RETRIEVED TEXT rather than an answer to
                    # the goal, and each is almost always non-empty -- so
                    # whichever runs first is the last one that ever runs.
                    # Running the multi-source combiner ahead of synthesis made
                    # synthesis dead code for exactly the goals that need
                    # composing: the combiner returns non-empty whenever >=2
                    # sources were read, so a goal whose value is composed ACROSS
                    # sources answered with a list of per-source excerpts.
                    # Synthesis is already gated to value-seeking goals and
                    # already discards any candidate failing the same grounding
                    # check, so the rungs below keep their turn when it declines.
                    derived = await self._synthesize_answer_from_evidence(
                        goal, history
                    )
                    if not (isinstance(derived, str) and derived.strip()):
                        # No composer (no provider configured, or it declined):
                        # a cross-reference goal still needs EVERY fetched fact
                        # and not just the last single source, so the
                        # deterministic combiner stays the keyless path's answer.
                        derived = _derive_multisource_answer(goal, history)
                    if not (isinstance(derived, str) and derived.strip()):
                        derived = _derive_answer_from_evidence(history)
                if isinstance(derived, str) and derived.strip():
                    history[-1]["answer"] = derived.strip()
                else:
                    # Visual sub-goal escalation: deterministic text evidence
                    # produced no answer, but the run may have captured an image
                    # (a verified screenshot/pdf .path). Read it visually --
                    # local OCR is the baseline and the configured LLM's vision
                    # capability is used only when available (a gemini key),
                    # reusing the same model boundary/H6 vault. No-op (returns
                    # None) with no gemini key, so behaviour is unchanged for
                    # every run that isn't a visual sub-goal with vision
                    # configured.
                    vision_answer = await self._derive_answer_from_image(
                        goal, history
                    )
                    if isinstance(vision_answer, str) and vision_answer.strip():
                        history[-1]["answer"] = vision_answer.strip()

        # A "done" with zero executed steps (e.g. the LLM found no matching
        # tool and bailed immediately) is neither a success nor a failure --
        # report it honestly as "no_tools_executed".
        # `not history` was the same proxy the `succeeded` guard below already
        # abandoned ("bool(history) used to be a sound proxy for 'real work
        # happened' ... It no longer is"): history also holds synthetic refusal
        # entries and the completion readback, so a run that executed NOTHING has
        # a non-empty history and reported "failed" rather than the honest
        # "no_tools_executed" -- turning an actionable "I could not start" into a
        # plain error.
        #
        # ⚠ THE FIX IS EXACTLY "IGNORE THE READBACK", AND NOTHING MORE. Two
        # richer predicates were tried against the suite and both were wrong,
        # because two neighbouring tests pin opposite contracts on purpose:
        #   * `_executed_tool_step_count(history) == 0` counts only SUCCESSFUL
        #     steps, so it called a run whose one real tool call FAILED
        #     "no_tools_executed" -- erasing a genuine failure.
        #   * also skipping `synthetic` entries broke the other side: a guard
        #     refusal with no executed tool is deliberately reported `failed`,
        #     not `no_tools_executed`.
        # The only thing dc08122 changed about this line is that history is never
        # empty any more, so the only correction it needs is to look past the
        # entry dc08122 added. Restore the original meaning; do not redesign it.
        no_tools = policy_completed and not [
            h for h in history if not (isinstance(h, dict) and h.get("readback"))
        ]
        last_verification = (
            last_result.get("verification") if isinstance(last_result, dict) else None
        )
        verification_passed = (
            isinstance(last_verification, dict) and last_verification.get("passed") is True
        )
        # The LAST executed tool call erroring out (an unregistered/rejected
        # tool name, or call_tool raising) is a hard failure of the run's
        # final action -- a policy that then says "done" does not undo it.
        # EXCEPT when that "last result" is one of the in-loop refusal
        # guards' own SYNTHETIC dicts (bad-tool-name / mutation-replay /
        # repeated-read -- each sets last_result then `continue`s without
        # calling a tool). Those never touch call_tool, so they are not an
        # executed tool erroring out; if the driver's very next turn
        # complies and reaches a grounded "done" with no further tool call,
        # this stale synthetic entry must not still fail the run. Same
        # synthetic/executed marking already used to skip these entries
        # elsewhere (e.g. llm_policy._entry_was_successfully_executed).
        last_step_failed = bool(
            last_result is not None
            and not (
                last_result.get("synthetic") is True
                or last_result.get("executed") is False
            )
            and (
                last_result.get("status") == "failed"
                or last_result.get("success") is False
            )
        )
        # `bool(history)` used to be a sound proxy for "real work happened",
        # because history held only executed steps. It no longer is: the
        # refusal guards above append SYNTHETIC entries too, so a run that
        # refused ONE action and then immediately said "done" has a
        # non-empty history and ZERO executed tools. Once the synthetic
        # entry stops counting as a failure (just above), that proxy would
        # report such a run "completed" with steps=0 -- a false success.
        # Gate on the run's own canonical executed-step count instead (the
        # same helper this loop already uses to decide whether any tool has
        # run, and the same number reported as "steps" below).
        succeeded = _executed_tool_step_count(history) > 0 and not last_step_failed and (
            policy_completed or verification_passed
        )
        # A policy's own "done" self-report is NOT proof of correctness --
        # only the last executed tool's OWN verification (call_tool's
        # verifier.verify() result, computed by the SAME TraceVerifier used
        # here) earns "verified_success". Collapsing "the LLM believes it is
        # done" into "we independently verified it" let an empty/no-evidence
        # extraction (verification.status == "unverified", passed is None --
        # e.g. a static-data query that matched nothing) get reported as
        # verified_success even though the run's own verification block says
        # no deterministic evidence was found. Report that case honestly
        # instead of fabricating success.
        #
        # verified_success requires ONLY that last step's own verification to
        # have passed -- it must NOT additionally require a textually-derived
        # "answer" string. TraceVerifier._evidence_for_entry (the exact check
        # behind verification_passed) recognizes deterministic evidence far
        # beyond extractable text: a browser action's post_action_evidence
        # (url_changed / visible_text_changed / postconditions), a
        # screenshot/pdf's saved .path, a visual_mark's element_map, a
        # static_data_query's .path, and an api_call verified by status code
        # alone with an empty body. `_derive_answer_from_evidence` (feeding a
        # goal-question run's displayed "answer") does not extract those
        # non-textual fields into text, so gating verified_success on a
        # populated "answer" demoted a genuinely browser-action-verified run
        # (click/navigate/screenshot/api-call goals -- most non-question live
        # classes) to "policy_reported_done_unverified" even though
        # verification_passed was already True on that SAME step's evidence.
        # verification_passed alone is the correct, non-redundant gate: for
        # every textual evidence type it recognizes, `answer` is also always
        # populated (same source fields), so dropping the answer_present
        # requirement loses no protection against a bare, evidence-free "done"
        # self-report -- it only stops double-guarding evidence the verifier
        # itself already certified.
        succeeded_and_verified = succeeded and verification_passed
        # Value-seeking-goal integrity: a goal that asks for a specific
        # value/finding ("how many...?", "state the...", "record...") but whose
        # run produced NO answer did not achieve its goal -- even if the last
        # browser action verified (a click that changed the URL). Reporting
        # verified_success there is a HOLLOW success (the C10 kayak / C19 books
        # run: clicked/marked, verified the nav, but never stated the asked-for
        # value). Demote it to policy_reported_done_unverified so a value goal is
        # never falsely certified. Deliberately narrow: only a VALUE-SEEKING goal
        # with an EMPTY final answer is demoted -- an action goal (proceed to
        # checkout / click submit / screenshot) legitimately carries no textual
        # answer and keeps verified_success (see
        # test_verified_nontextual_browser_action_still_reports_verified_success).
        if succeeded_and_verified:
            if goal_seeks_a_value(goal):
                final_answer = history[-1].get("answer") if history else None
                if not (isinstance(final_answer, str) and final_answer.strip()):
                    succeeded_and_verified = False
            # ...and an answer that IS present must be one the run actually read.
            # The verifier above never sees the answer, so "verified" certified a
            # clean trace, not a correct result: MEASURED live, a run answering
            # "3.13" to a question whose answer was 738 earned verified_success
            # because an extraction step had returned SOMETHING. Same hollowness
            # as the empty answer just above, with a number in it -- and worse,
            # because it looks like an answer.
            if succeeded_and_verified and not _verified_answer_is_certifiable(
                goal, history
            ):
                succeeded_and_verified = False
        legacy_final = {
            "session_id": session_id,
            "status": (
                # A driver that never executed a tool is NOT the same terminal as
                # a step-budget overrun: it names non-existent tools (or otherwise
                # fails to act) turn after turn. Reported distinctly so the failure
                # is legible instead of looking like "nothing happened".
                "driver_made_no_progress"
                if no_execution_abort
                else "budget_exhausted"
                if correction_budget_exhausted
                # A run stopped by its own wall budget is a BOUNDED run that kept
                # its partial progress -- distinct from a step-budget overrun and
                # from a failure.
                else "wall_budget_exhausted"
                if wall_exhausted and not succeeded
                else "fallback_budget_exhausted"
                if fallback_budget_exhausted
                else "max_steps_reached"
                if budget_exhausted
                else "completed" if succeeded
                else "no_tools_executed" if no_tools else "failed"
            ),
            "stop_reason": (
                "driver_emitted_no_executable_tool_call"
                if no_execution_abort
                else "corrective_turn_budget_exhausted"
                if correction_budget_exhausted
                else "wall_clock_exhausted"
                if wall_exhausted and not succeeded
                else "fallback_budget_exhausted"
                if fallback_budget_exhausted
                else "budget_exhausted"
                if budget_exhausted
                else "verified_success" if succeeded_and_verified
                else "policy_reported_done_unverified" if succeeded
                else "no_matching_tool" if no_tools else "no_route"
            ),
            "steps": initial_executed_steps + executed_tool_steps,
            "trace": trace,
            "results": history,
            "catalog_id": mounted.get("catalog_id"),
            "route_plan": mounted.get("route_plan", {}),
            "browser_launched": bool(mounted.get("browser_launched", False)),
            "verification": (
                last_result.get("verification") if last_result is not None else None
            ),
            "execution_context": closed.get("execution_context"),
            "artifacts": run_artifacts,
        }
        final = merge_legacy_run_result(run_request, legacy_final, run_id=session_id)
        # The loop's last word to its observers: the terminal the RESULT carries,
        # verbatim, so a panel can never show a success the run did not report.
        self._notify_run_observers(self._loop_turn_event(
            phase="end",
            session_id=session_id,
            goal=goal,
            steps=int(final.get("steps") or 0),
            max_steps=max_steps,
            corrective_turns=corrective_driver_turns,
            max_corrective_turns=self._MAX_CORRECTIVE_DRIVER_TURNS,
            wall_deadline=wall_deadline,
            mounted=mounted,
            trace=trace,
            last_result=last_result,
            status=final.get("status"),
            stop_reason=final.get("stop_reason"),
            run_status=final.get("run_status"),
        ))
        return final

    async def resume_agent_loop(
        self,
        session_id: str,
        pending_record: dict[str, Any],
        *,
        max_steps: int,
        policy: Any = None,
    ) -> dict[str, Any]:
        """Re-issue a human-approved pending call, then continue the loop.

        Called by :meth:`HydraSDK.resume` after the approval has been granted.
        The re-issued call now passes the mutation gate; the loop then continues
        for the remaining budget so a multi-step task finishes after the human's
        one confirmation (a fresh financial/destructive step re-pauses safely).
        """
        tool_meta = pending_record.get("tool_meta") or {}
        arguments = pending_record.get("arguments") or {}
        pending = pending_record.get("pending")
        tool_name = str(
            tool_meta.get("_resume_tool_name")
            or tool_meta.get("capability_id")
            or (getattr(pending, "tool_name", "") if pending is not None else "")
        )
        session = self.sdk.kernel.sessions.get(session_id)
        goal = str(session.get("goal") or "") if session is not None else ""
        mounted = self._surface(session_id, {"session_id": session_id})
        try:
            first = await self.call_tool(session_id, tool_name, arguments)
        except (KeyError, ValueError) as exc:
            first = {"status": "failed", "success": False, "tool": tool_name, "error": str(exc)}
        return await self._agent_loop(
            session_id,
            mounted,
            goal,
            max(1, max_steps),
            self._resolve_policy(policy),
            initial_history=[first],
        )

    async def close(self, session_id: str) -> dict[str, Any]:
        return await self.sdk.close_session(session_id)

    async def refresh(self, session_id: str) -> dict[str, Any]:
        session = self.sdk.kernel.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session {session_id} not found")
        target = str(session.get("target") or "")
        if not target:
            raise ValueError(f"Session {session_id} has no target to refresh")
        runtime = session.get("runtime")
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None) if enclave is not None else None
        if page is not None:
            if runtime is not None and runtime.snapshot().state is LifecycleState.READY:
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.REFRESH)
            try:
                await self.sdk.refresh_schemas(session_id, settle=True)
                if self.sdk._merge_sniffer_tools(session_id):
                    self.sdk._sync_session_capabilities(session_id)
            except BaseException:
                if (
                    runtime is not None
                    and runtime.snapshot().state is LifecycleState.REFRESHING
                ):
                    await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
                raise
            if (
                runtime is not None
                and runtime.snapshot().state is LifecycleState.REFRESHING
            ):
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
            context = session.get("execution_context")
            if context is not None:
                context.mark_head("H2", "axtree_compiled")
                context.mark_head("H4", "tools_compiled")
            await self._persist_session(session_id)
            return self._surface(
                session_id,
                {
                    "session_id": session_id,
                    "target": target,
                    "status": "refreshed",
                    "tools": list(session.get("jit_tools") or []),
                    "resources": self.sdk._session_resource_names(session_id),
                    "browser_launched": True,
                    "execution_context": (
                        context.to_metadata()
                        if context is not None and hasattr(context, "to_metadata")
                        else None
                    ),
                },
            )
        if runtime is not None and runtime.snapshot().state is LifecycleState.READY:
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.REFRESH)
        try:
            discovery = await self.sdk.scout.scout(target)
        except Exception:
            discovery = {"api_found": False}
        tools = self._structured_tools(
            None,
            discovery,
            str(session.get("goal") or "explore"),
            target,
        )
        if not tools:
            if runtime is not None and runtime.snapshot().state is LifecycleState.REFRESHING:
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
            return await self.navigate(session_id, target)

        session["_registry_seed_tools"] = tools
        # Same goal the structured tools above were compiled against (O4-D6):
        # a refresh must not silently widen the upstream tool menu that mount
        # had narrowed.
        await self.sdk._attach_mcp_app_capabilities(
            session_id, goal=str(session.get("goal") or "") or None
        )
        self.sdk._sync_session_capabilities(session_id)
        plan = session.get("execution_plan")
        if not isinstance(plan, ExecutionPlan) or plan.primary is None:
            if runtime is not None and runtime.snapshot().state is LifecycleState.REFRESHING:
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
            return await self.navigate(session_id, target)
        if runtime is not None and runtime.snapshot().state is LifecycleState.REFRESHING:
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
        context = session.get("execution_context")
        if context is not None:
            context.mark_head("H1", "api_surface_found")
            context.mark_head("H4", "tools_compiled")
            context.transition("ready")
        await self._persist_session(session_id)
        return self._surface(
            session_id,
            {
                "session_id": session_id,
                "target": target,
                "status": "refreshed",
                "tools": tools,
                "resources": self.sdk._session_resource_names(session_id),
                "browser_launched": bool(
                    getattr(context, "browser_launched", False)
                ),
                "execution_context": (
                    context.to_metadata()
                    if context is not None and hasattr(context, "to_metadata")
                    else None
                ),
            },
        )

    async def navigate(self, session_id: str, url: str) -> dict[str, Any]:
        session = self.sdk.kernel.sessions.get(session_id)
        if session is None:
            raise ValueError(f"Session {session_id} not found")
        context = session.get("execution_context")
        if context is None:
            context = HydraExecutionContext(
                session_id=session_id,
                target=str(session.get("target") or url),
                goal=str(session.get("goal") or "navigate"),
            )
            session["execution_context"] = context
        enclave = session.get("enclave")
        if enclave is None:
            raise RuntimeError("Session has no browser runtime")
        if getattr(enclave, "page", None) is None:
            context.transition("launch")
            project_id = session.get("browserbase_project_id")
            page = await enclave.start(
                **(
                    {"browserbase_project_id": project_id}
                    if project_id is not None
                    else {}
                )
            )
            sniffer = self.sdk._sniffer_factory(
                max_calls=self.sdk.config.sniffer_max_calls
            )
            sniffer.attach(page)
            session["sniffer"] = sniffer
            session["camouflage"] = self.sdk._camouflage_factory()
            self.sdk._refresh_session_fingerprint_report(session)
            context.mark_browser_launched(True)
            context.mark_head("H3", "attached")
            self.sdk._mark_h5_active(session, context)
        runtime = session.get("runtime")
        try:
            result = await self.sdk._navigate_legacy(session_id, url)
        except BaseException:
            if (
                runtime is not None
                and runtime.snapshot().state
                in {
                    LifecycleState.DISCOVERING,
                    LifecycleState.PROBING,
                    LifecycleState.EXECUTING,
                    LifecycleState.VERIFYING,
                    LifecycleState.CHALLENGE,
                    LifecycleState.REFRESHING,
                }
            ):
                await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
            raise
        if runtime is not None and runtime.snapshot().state is LifecycleState.EXECUTING:
            await self.sdk.kernel.apply_event(session_id, LifecycleEvent.READY)
        new_target = str(result.get("url") or url)
        if not urllib.parse.urlparse(new_target).scheme:
            new_target = f"https://{new_target}"
        session["target"] = new_target
        if runtime is not None:
            runtime.update_route(page_url=new_target, route=new_target)
        context.transition("ready")
        normalized = {
            **result,
            "browser_launched": True,
            "execution_context": context.to_metadata(),
        }
        await self._persist_session(session_id)
        return self._surface(session_id, normalized)

    _universal_read_tool_cache: dict[str, Any] | None = None

    def _with_universal_read_tool(
        self, structured_tools: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Return *structured_tools* with the browserless universal read tool
        (``read_web_page`` / action ``web_read``) appended if not already
        present. Compiled once (cached) via the schema engine so it carries the
        same stamped shape as the other tools the registry ingests."""
        tools = list(structured_tools or [])
        if any(
            str((t.get("meta") or {}).get("action") or "") == "web_read" for t in tools
        ):
            return tools
        cached = type(self)._universal_read_tool_cache
        if cached is None:
            compiled = self.sdk.schema_engine.compile_schema(
                {"role": "Root", "name": "", "children": []}, api_tools=[]
            )
            cached = next(
                (
                    t
                    for t in compiled
                    if str((t.get("meta") or {}).get("action") or "") == "web_read"
                ),
                None,
            )
            type(self)._universal_read_tool_cache = cached
        if cached is not None:
            tools.append(dict(cached))
        return tools

    def _with_browserless_navigate(
        self, structured_tools: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Return *structured_tools* plus the `navigate` escape hatch.

        SURFACE ONLY -- deliberately NOT added to ``_registry_seed_tools``.
        `navigate` is a framework meta-tool (like ``recompile_page`` and
        ``click_marked_element``), dispatched by name in ``call_tool``. Seeding it
        would put it in front of ``plan_execution``, where it could become
        ``plan.primary`` -- and ``_attempt_structured_mount`` concedes to the
        browser path precisely when there is NO primary. A mount that today
        correctly falls back would instead "succeed" structurally and the
        policy-free walk would open a browser as step 1. Surface-only keeps mount
        routing byte-identical.
        """
        tools = list(structured_tools or [])
        if any(
            str((t.get("meta") or {}).get("action") or "") == "navigate" for t in tools
        ):
            return tools
        descriptor = _browserless_navigate_tool()
        if descriptor is not None:
            tools.append(descriptor)
        return tools

    def _structured_tools(
        self,
        cached_tools: Any,
        discovery: dict[str, Any],
        goal: str,
        target: str = "",
    ) -> list[dict[str, Any]]:
        # Try the warm cache first, but never let a structurally-useless cache
        # SUPPRESS a live API surface fresh discovery found for THIS target.
        # The domain profile is keyed by netloc, so a browser mount of one path
        # (e.g. /contact) can overwrite the domain's cached tools with DOM-only
        # capabilities; a later structured mount of a DIFFERENT path (e.g.
        # /products) would then compile zero structured tools from that stale
        # cache and fall back to a browser session with an empty registry (the
        # warm-archive execute() registry bug). Falling through to discovery
        # when the cache yields nothing structured fixes that without changing
        # the healthy warm-hit path (a cache that DOES yield structured tools
        # is returned unchanged, byte-identical to before).
        # A direct-fetch tool is URL-specific (it embeds one page's whole text),
        # but this profile is netloc-keyed -- so filter out any that belong to a
        # DIFFERENT page before they reach the menu, or /a's content is offered as
        # /b's under the same tool name. The target's own direct fetch is
        # re-acquired downstream by the `mounted is None` rung when this empties
        # the list, so dropping a stale entry never escalates to a browser.
        structured = _drop_warm_direct_fetch(
            self._compile_structured_tools(cached_tools, goal)
        )
        if not structured:
            structured = _drop_foreign_direct_fetch(
                self._compile_structured_tools(discovery.get("fallback_tools"), goal),
                target,
            )
        return structured

    def _compile_structured_tools(
        self, source: Any, goal: str
    ) -> list[dict[str, Any]]:
        if not isinstance(source, list) or not source:
            return []
        compiled = self.sdk.schema_engine.compile_schema(
            {"role": "Root", "name": "", "children": []},
            api_tools=source,
            goal=goal,
        )
        return [
            tool
            for tool in compiled
            if isinstance(tool, dict)
            and str((tool.get("meta") or {}).get("action") or "")
            in _STRUCTURED_ACTIONS
        ]

    def _session_page_url(self, session_id: str) -> str:
        """The live browser page URL for *session_id*, or ``""``.

        Best-effort and never raises: a structured (browserless) session has no
        enclave/page, and a page object may not expose a string ``url`` -- both
        degrade to ``""`` (treated as "no navigation observed")."""
        session = self.sdk.kernel.sessions.get(session_id)
        if not isinstance(session, dict):
            return ""
        enclave = session.get("enclave")
        page = getattr(enclave, "page", None) if enclave is not None else None
        url = getattr(page, "url", "") if page is not None else ""
        return url if isinstance(url, str) else ""

    @staticmethod
    def _annotate_landing_observation(
        last_result: Any, session: Any, after_url: str
    ) -> None:
        """Surface the post-navigation landing page into a step's observation.

        Used only when a raw ``evaluate_js`` silently navigated: its own result
        is just the JS value ("undefined"), so the reasoner would otherwise keep
        acting on the PRIOR page. We prepend a short marker plus a bounded
        snippet of the freshly-recompiled page (``axtree_markdown``) under the
        ``content`` key -- the first field ``_snippet_text`` renders -- so the
        next prompt shows where the browser actually is. Additive and
        best-effort: it never removes existing result fields and never raises."""
        if not isinstance(last_result, dict):
            return
        page_md = ""
        if isinstance(session, dict):
            md = session.get("axtree_markdown")
            if isinstance(md, str):
                page_md = md
        # READ-15 SIBLING. This note REPLACES the step's `content` and calls
        # itself "the current page content", so a 2,000-char cut of a long page
        # was handed to the driver as the whole page -- the same silent
        # wrongness `read_web_page` carried on its 20,000-char cut. Say the cut
        # here too, and say it in `content`, which is the field the driver
        # actually reads (`llm_policy._snippet_text` ranks `content` first and
        # `details` last, so a note in `details` is never rendered).
        shown = page_md[:2000]
        if len(page_md) > len(shown):
            head = (
                f"[This action navigated the browser to {after_url}. "
                f"TRUNCATED: the first {len(shown)} of {len(page_md)} characters "
                "of the page follow -- this is NOT the whole page, so do not "
                "state a total from it or conclude something is absent because "
                "it is not here; read the page for the rest:]"
            )
        else:
            head = (
                f"[This action navigated the browser to {after_url}. "
                "The current page content is now:]"
            )
        note = f"{head}\n{shown}"
        output = last_result.get("output")
        if isinstance(output, dict):
            output["content"] = note
        else:
            last_result["output"] = {"content": note}
        # ``result`` mirrors ``output`` in a call_tool return; keep them
        # consistent so either read path sees the landing observation.
        if isinstance(last_result.get("result"), dict):
            last_result["result"]["content"] = note

    async def _a3_direct_fetch_tools(
        self, target: str, goal: str, *, allow_tier_d_html: bool = True
    ) -> list[dict[str, Any]]:
        """§2A.1a Layer 2 tiers A3-D: synthesize a structured tool from a
        direct browserless fetch of the literal *target*.

        The H1 scout only probes fixed well-known paths at the domain root and
        the H8 cache is keyed by domain, so an explicit target that is itself
        directly fetchable would otherwise concede to a browser (the plan.md
        §2A.1a line-364 divergence / invariant 13). Reached BOTH when the scout
        found nothing AND when the tools it found did not compile to a usable
        plan (see ``mount()``). This asks the SDK's egress/robots/rate-limit-
        gated fetch ladder to resolve the literal target directly
        (``HydraSDK._direct_structured_fetch`` -> A3 JSON/XML/RSS/text, D static
        HTML->markdown, or a verified-fresh H8 cache snapshot); on a hit it
        produces exactly one tool in H1's embedded-app-data shape (action
        ``static_data_query``) so the rest of the structured mount -- kernel
        session, DISCOVER->READY, ``browser_launched=False``, vector-store
        indexing, and ``_persist_session`` -- runs unchanged. No heavy module
        is imported on this rung. Returns ``[]`` when the target is not
        browserlessly acquirable (SPA shell / bot-blocked / non-2xx), so the
        caller escalates to the browser fallback exactly as before.

        The synthesized capability describes its purpose as returning the
        explicit run target's full content to accomplish *goal*: this is that
        capability's intrinsic relevance (the operator named this exact URL, so
        Layer 1 resolution was skipped -- §2A.1a Layer 0), and stating it keeps
        the planner's goal-relevance floor from rejecting the sole structured
        route and biasing the mount toward a browser (the "structured before
        browser" law). It is generic -- no target- or class-specific branch.
        """
        payload = await self.sdk._direct_structured_fetch(
            target, goal, allow_tier_d_html=allow_tier_d_html
        )
        if payload is None:
            # Do NOT escalate in silence. Returning [] here sends the mount to the
            # browser (tiers E-F), and `browser_launched=False` is the win condition for
            # a structured-first agent -- so this is the most consequential decision in
            # the mount, and it used to leave no trace at all.
            #
            # It cost real time: chasing why C23 (LinkedIn) always launched a browser,
            # the log showed only "Exporting dynamic tools" then "Navigating browser",
            # with no mention of a browserless attempt. I wrongly blamed the static
            # rung's crawler User-Agent (measured false -- all three UAs return 200 with
            # ~60 job cards) and then a stale tool menu (false -- clicks already
            # recompile). The real reason was `allow_tier_d_html=False` on the export
            # path, discoverable only by reading a docstring. This line says it outright.
            #
            # Third instance of the same defect class, after
            # `_synthesize_answer_from_evidence`'s unlogged exits and `derive_answer`'s
            # swallowed reason. Behaviour unchanged; the decline is now attributable.
            logger.info(
                "browserless rung declined for %s (tier_d_html=%s) -- escalating to the "
                "browser; the literal target was not browserlessly acquirable "
                "(SPA shell / bot-blocked / non-2xx), or tier-D is gated off for this "
                "caller",
                target,
                allow_tier_d_html,
            )
            return []
        description = redact_secrets(
            f"Read the full browserless content of {target} to help accomplish "
            f"this goal: {goal}. Returns THIS page's structured data and complete "
            f"page text (markdown); use `query` to search within THIS page or "
            f"`path` for a dotted JSON lookup. It reads ONLY {target} -- to read "
            f"a DIFFERENT URL or another source (e.g. to cross-reference a second "
            f"site), use the read_web_page tool instead, then answer."
        )
        synth_tool = {
            "name": "direct_fetch_data",
            "description": str(description)[:1000],
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional dotted path into the fetched JSON payload, "
                            "e.g. results.0.name"
                        ),
                    },
                    "query": {
                        "type": "string",
                        "description": "Optional text to search for in keys and scalar values",
                    },
                },
                "required": [],
            },
            "meta": {
                "action": "static_data_query",
                "app_data_type": "direct_fetch",
                "app_data_name": target,
                "app_data_url": target,
                "app_data": payload,
            },
        }
        return self._compile_structured_tools([synth_tool], goal)

    def _bind_arguments(
        self,
        session_id: str,
        capability_id: str,
        goal: str,
        capabilities: Any = (),
    ) -> dict[str, Any] | None:
        session = self.sdk.kernel.sessions.get(session_id) or {}
        registry = session.get("capability_registry")
        if not isinstance(registry, CapabilityRegistry):
            descriptor = next(
                (
                    capability
                    for capability in capabilities
                    if isinstance(capability, dict)
                    and capability.get("capability_id") == capability_id
                ),
                None,
            )
            required = (
                descriptor.get("input_schema", {}).get("required", [])
                if isinstance(descriptor, dict)
                else []
            )
            return None if required else {}
        entry = registry.resolve(capability_id)
        # Derive the legacy tool-shaped view directly from the resolved
        # registry entry (its descriptor + binding metadata) instead of
        # scanning ``session["jit_tools"]`` for a matching raw dict -- the
        # registry is the sole resolution authority.
        tool = tool_dict_for_entry(entry)
        names = session.get("credential_names") or []
        credentials = self.sdk._credential_values_from_vault(session_id, names)
        return self.sdk._bind_api_first_arguments(
            tool,
            goal,
            credential_values=credentials,
        )

    def _surface(self, session_id: str, base: dict[str, Any]) -> dict[str, Any]:
        session = self.sdk.kernel.sessions.get(session_id)
        if session is None:
            return dict(base)
        catalog = self._catalog(session)
        return {
            **base,
            "catalog": catalog,
            "catalog_id": catalog["catalog_id"],
            "capabilities": catalog["capabilities"],
            "route_plan": self._public_plan(session),
        }

    async def _persist_session(
        self,
        session_id: str,
        trace: Any = None,
    ) -> None:
        session = self.sdk.kernel.sessions.get(session_id)
        if session is None:
            return
        target = str(session.get("target") or "")
        domain = urllib.parse.urlparse(target).netloc or target
        if not domain:
            return
        sniffer = session.get("sniffer")
        try:
            endpoints = sniffer.get_endpoints() if sniffer is not None else []
        except Exception:
            endpoints = []
        try:
            self.sdk._persist_capability_drift_fingerprints(
                domain,
                session.get("capabilities", []),
            )
            self.sdk.archive.save_profile(
                domain=domain,
                fingerprint_hash=str(session.get("fingerprint_hash") or ""),
                axtree=session.get("axtree") or {},
                jit_tools=session.get("jit_tools") or [],
                discovered_apis=endpoints,
                capabilities=(
                    session.get("capabilities")
                    if isinstance(session.get("capabilities"), list)
                    else None
                ),
                route_plan=(
                    session.get("route_plan")
                    if isinstance(session.get("route_plan"), dict)
                    else None
                ),
                probe_memory=(
                    session.get("probe_memory")
                    if isinstance(session.get("probe_memory"), dict)
                    else None
                ),
            )
        except Exception as exc:
            session.setdefault("events", []).append(
                {
                    "source": "H8",
                    "event": "profile_persist_failed",
                    "reason": exc.__class__.__name__,
                }
            )
        if isinstance(trace, list) and trace:
            context = session.get("execution_context")
            await self.sdk._log_replay_trace(
                domain,
                str(session.get("goal") or ""),
                trace,
                context=context,
                fingerprint_hash=str(session.get("fingerprint_hash") or ""),
            )

    @staticmethod
    def _catalog(session: dict[str, Any]) -> dict[str, Any]:
        registry = session.get("capability_registry")
        payload = (
            registry.public_payload()
            if isinstance(registry, CapabilityRegistry)
            else {"schema_version": "1", "capabilities": []}
        )
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return {
            "catalog_id": "catalog_" + hashlib.sha256(encoded).hexdigest()[:24],
            **payload,
        }

    @staticmethod
    def _public_plan(session: dict[str, Any]) -> dict[str, Any]:
        plan = session.get("execution_plan")
        if isinstance(plan, ExecutionPlan):
            result = plan.to_dict()
        else:
            legacy = session.get("route_plan")
            nested = legacy.get("execution_plan") if isinstance(legacy, dict) else None
            result = dict(nested) if isinstance(nested, dict) else {}
        legacy = session.get("route_plan")
        if isinstance(legacy, dict):
            for key in ("route", "ordered_capabilities", "fallback_reasons"):
                if key in legacy:
                    result[key] = legacy[key]
        return result


RuntimeOrchestrator = HydraOrchestrator
