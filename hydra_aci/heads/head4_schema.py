"""Head 4 -- the schema engine: the aggregation boundary that mints the catalog.

Responsible for
---------------
* Walking Head 2's simplified AXTree (``_find_tools_recursive``) and minting the
  page-derived tools the driver actually calls: names, descriptions, JSON
  Schemas, CSS selectors (``_input_selector`` / ``_control_selector``), and
  ``meta`` identity (``_stamp_descriptor_identity`` / ``_stamp_structured_*``).
* Merging Head 1 (OpenAPI), Head 3 (observed XHR) and Head 2 (DOM) candidates
  and collapsing rediscoveries of the SAME remote endpoint into one canonical
  capability, recording the demoted alternates as ordered ``fallback_ids`` on
  the survivor rather than dropping them without trace.
* Ranking (``_ranking_tuple``: goal relevance, then safety, then confidence,
  then actionability) and enforcing the catalog's bounds.
* Appending the page-independent helper tools, and -- opt in only, via
  ``include_control_primitives=True`` -- the Playwright-MCP-parity control
  primitives.
* Stamping ``schema_version`` (``SCHEMA_VERSION``) onto every emitted tool.

Deliberately NOT
----------------
* It never touches a page or a network: it is a pure transform over already
  compiled structures. Every ``page`` interaction belongs to Head 2 or Head 5,
  every execution to the action executor.
* It does not bound the PROMPT. ``planner.filter_tools_by_relevance`` narrows
  the catalog to ~20 tools before any model sees it; Head 4's bounds exist to
  bound the CATALOG, which is also the executor's allowlist.
* It does not decide safety policy; ``_CAPABILITY_SAFETY_SCORE`` and
  ``_SENSITIVE_FIELD_MARKERS`` only ORDER candidates -- they never veto one.
* Withholding a compiled tool from the catalog is not a display choice: a tool
  absent here has stopped existing for the run.

The invariant a maintainer would otherwise break
------------------------------------------------
``_MIN_INPUT_TOOLS`` is a CAPABILITY FLOOR, not a ranking preference, and it
must survive EVERY cut -- there are two. The token sweep reserves the floor
before it starts, and the ``MAX_TOOLS_HARD`` ceiling slice reinstates any
reserved input the head-of-list slice dropped. Ranking is purely lexical, so a
page carrying 100 goal-matching links outranks a field labelled "To"; a plain
``selected_tools[:dynamic_ceiling]`` therefore starves exactly what the floor
exists to protect. Both cuts change WHICH tools survive, never their relative
order -- the reinstatement re-reads ``raw_tools``/``selected_tools`` order on
purpose. A third cut added later must do the same.

Secondary invariant: ``_CONTROL_PRIMITIVE_TOOLS`` is a module constant that
OUTLIVES the call, and step 6 stamps ``schema_version`` in place. The
primitives are therefore copied -- dict AND nested ``meta`` -- before being
appended. Sharing them made a constant stop being constant for the life of the
process, which is why one test passed alone and failed in a whole-suite run.

MASTERGUIDE drift
-----------------
MASTERGUIDE section 11 presents ``MAX_TOKENS_DEFAULT = 4000`` as "the central
tension" and this module's ``compile_schema`` docstring still says the budget
"Defaults to ``MAX_TOKENS_DEFAULT``". Neither is true of the code:
``compile_schema`` sets ``token_budget = max_tokens``, so the token sweep is
INERT unless a caller passes an explicit ``max_tokens`` -- and no production
caller does. ``MAX_TOOLS_HARD`` is the bound that actually binds. The constant
survives only as a reference value for tests.
"""

import copy
import hashlib
import json
import logging
import re
import unicodedata
import urllib.parse
from typing import Dict, Any, List, Optional, Set, Tuple

from ..capabilities import tool_to_capability, tools_to_capabilities
from ..structured_logging import redact_secrets

logger = logging.getLogger("hydra_aci.heads.head4")

SCHEMA_VERSION = "2.0.0"

# Token budget constants — tune these to balance context vs. coverage
MAX_TOKENS_DEFAULT = 4000   # soft token budget for dynamic (page-derived) tools
#: A SAFETY STOP AGAINST A PATHOLOGICAL PAGE, not a capability bound.
#:
#: This was 100, and it was cutting real pages to pieces. MEASURED LIVE on four
#: off-board task pages in one run:
#:
#:     Head 4: Hard ceiling hit -- truncating dynamic tools from 301 to 92
#:                                                             364 to 92
#:                                                             176 to 92
#:                                                             117 to 92
#:
#: 209, 272, 84 and 25 controls removed. The catalog is also the orchestrator's
#: ALLOWLIST, so each one stopped existing and naming it costs a full driver
#: round-trip (~85% of wall).
#:
#: AND THE OLD BOUND BOUGHT NOTHING. Measured, ceiling 100 vs raised, same page:
#:
#:     controls  ceiling  catalog  compile_s  peak_MB  prompt
#:          800      100      100      0.180      1.6       28
#:          800   raised      808      0.171      1.6       28
#:
#: Compile time and peak memory IDENTICAL -- truncation happens AFTER schema
#: generation, so the work is already paid for and the ceiling only discards it.
#: The prompt is unchanged either way, because `filter_tools_by_relevance` is
#: what bounds the prompt. The same layering error `74d1893` fixed one level up.
#:
#: 600 is a large improvement, NOT a ceiling above every real page -- and that
#: correction is recorded rather than left standing. When this was raised, the
#: heaviest page measured compiled 364 controls and the comment claimed headroom
#: above "every real page". The very next off-board run found one compiling
#: **1,644**, truncated to 592. So the bound still binds on the heaviest pages;
#: it now admits 6.4x what it did (592 vs 92) instead of 25%.
#:
#: The stop REMAINS deliberately, and the 1,644-control page is why: an unbounded
#: catalog on a page like that is a real risk -- a RAM collapse has voided a board
#: in this project before.
#:
#: THE DOWNSTREAM COST IS NOW MEASURED, so nobody has to re-derive it. Whole chain
#: (compile -> tools_to_capabilities -> ranking), same synthetic page:
#:
#:        N   tools  compile_s  caps_s  rank_s  peak_MB
#:      100     108      0.023   0.029  0.0047      0.5
#:      600     608      0.155   0.231  0.0339      2.8
#:     1644    1652      0.512   0.619  0.0839      7.5
#:     3000    3008      1.141   1.391  0.1748     13.3
#:
#: Roughly linear. At 1,644 the whole chain is ~1.2s and 7.5 MB -- against a
#: driver round-trip of ~10s, which is what ONE avoided `recompile_page` costs.
#: So COST is not what bounds this ceiling.
#:
#: WHAT BOUNDS IT IS EVIDENCE OF NEED, and that is deliberately not assumed: the
#: 1,644 reading came from a page state reached mid-scenario, and the same site
#: (periodic-table.rsc.org) compiles 159 site tools on a cold mount. A raise past
#: 600 therefore has a measured COST and an unreproducible BENEFIT, so it is not
#: taken. Reproduce a >600-control page on demand first, then raise it.
MAX_TOOLS_HARD = 600        # absolute ceiling regardless of token count

# Weight multiplier applied to name matches vs description matches when scoring
# tool relevance against a goal.  Name matches are more signal-dense.
_GOAL_NAME_WEIGHT = 3.0
_GOAL_DESC_WEIGHT = 1.0

# Interactive action types — prioritised when no goal is provided.
_INTERACTIVE_ACTIONS: Set[str] = {"type", "select_option", "click"}

# Form-input tools guaranteed a place in the compiled catalog, whatever the token
# budget. A page that HAS inputs must expose some, or the driver cannot fill a form
# at all -- and ranking alone can never guarantee it: with a goal supplied, ranking
# is purely lexical, so a page carrying 100 links that match the goal better than a
# field labelled "To" starves every input out. Observed live on BOTH 28-class boards:
# for C17d and C10 every executed tool was click_* and not one type/input call
# appears in any trace (kayak logged "budget (4000) reached after 54 ... Dropping 78"
# on every compile). This is a capability invariant, not a ranking preference.
_MIN_INPUT_TOOLS: int = 12

# The action emitted for a form field (see _helper_tools / _find_tools_recursive).
_INPUT_ACTIONS: Set[str] = {"type", "select_option"}

_READ_HTTP_METHODS: Set[str] = {"GET", "HEAD", "OPTIONS"}

_STRUCTURED_ACTIONS: Set[str] = {"api_call", "mcp_call", "static_data_query"}

_CAPABILITY_SAFETY_SCORE = {
    "extraction": 4.0,
    "navigation": 3.0,
    "mutation": 2.0,
    "auth": 1.0,
    "challenge": 0.5,
    "elevated": -1.0,
    "unsafe": -2.0,
}

_SENSITIVE_FIELD_MARKERS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "api-key",
    "otp",
    "mfa",
    "verification_code",
    "auth_code",
    "pin",
)

# ---------------------------------------------------------------------------
# Cross-head endpoint deduplication (Task 7 §7-F "dedup + fallbacks").
#
# H1 (OpenAPI), H3 (observed XHR) and H2 (DOM forms/links) frequently
# rediscover the *same* remote endpoint through different mechanisms. H4 is
# the aggregation boundary (``compile_capabilities`` is fed the merged tool
# list), so it owns collapsing those candidates into one canonical
# capability and recording the demoted alternates as ordered
# ``fallback_ids`` on the survivor -- highest-signal alternate first. The
# alternates are never silently dropped with no trace (as the pre-existing
# ``sdk.py`` dedup did); their would-be capability ids are computed the same
# way a standalone conversion of that tool would (via
# :func:`tool_to_capability`), so a registry generation that also registers
# them independently resolves the references cleanly.
# ---------------------------------------------------------------------------

# Coarse "how much can we trust this route" ranking used only to pick the
# dedup survivor and to order fallback_ids. Higher wins. Unknown/unlisted
# source types rank lowest (0) rather than raising, so unrecognized shapes
# degrade gracefully instead of breaking dedup.
_ENDPOINT_SOURCE_SIGNAL_RANK: Dict[str, int] = {
    "openapi": 4,
    "swagger": 4,
    "graphql": 4,
    "mcp": 4,
    "ai_plugin_manifest": 4,
    "embedded_app_data": 3,
    "observed_xhr": 2,
    "html_form": 1,
    "route_transition": 1,
    "download": 1,
    "axtree": 1,
}

# Methods inferred for legacy actions that don't carry an explicit HTTP
# method (e.g. a DOM form submission or a plain navigation/download link).
_ACTION_DEFAULT_METHOD: Dict[str, str] = {
    "submit_form": "POST",
    "download_file": "GET",
    "navigate": "GET",
    "route_transition": "GET",
}


def _endpoint_identity(tool: Dict[str, Any]) -> Optional[Tuple[str, str, str]]:
    """Return a normalized ``(origin, method, path)`` identity for *tool*.

    Candidates without a resolvable absolute URL (query strings and
    fragments intentionally ignored) return ``None`` and are therefore never
    grouped with anything else -- absence of a URL means we have no basis to
    claim two candidates target the same endpoint.
    """
    meta = tool.get("meta")
    if not isinstance(meta, dict):
        return None
    url = meta.get("url")
    if not isinstance(url, str) or not url.strip():
        return None
    parsed = urllib.parse.urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return None

    action = str(meta.get("action") or "").strip().lower()
    method = str(meta.get("method") or meta.get("http_method") or "").strip().upper()
    if not method:
        method = _ACTION_DEFAULT_METHOD.get(action, "GET")

    origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    path = (parsed.path or "/").rstrip("/") or "/"
    return (origin, method, path)


def _dedup_signal_score(tool: Dict[str, Any]) -> Tuple[int, int, float]:
    """Return a comparable "how trustworthy is this route" score.

    Ranked (in order): structured-source tier, presence of a known response
    shape, then declared confidence. Used only to break ties between
    candidates that share an :func:`_endpoint_identity`.
    """
    meta = tool.get("meta")
    meta = meta if isinstance(meta, dict) else {}
    source_type = str(meta.get("source_type") or "").strip().lower()
    source_rank = _ENDPOINT_SOURCE_SIGNAL_RANK.get(source_type, 0)
    has_output_schema = bool(
        (isinstance(tool.get("output_schema"), dict) and tool.get("output_schema"))
        or meta.get("response_schema")
    )
    return (source_rank, 1 if has_output_schema else 0, _tool_confidence(tool))


def _tokenise_goal(goal: str) -> List[str]:
    """Lowercase, split on non-alphanumeric characters, drop stop words.

    Returns a deduplicated ordered list of meaningful tokens.
    """
    # "to" is deliberately NOT stopped: it is one of the most common form-field
    # labels there is, and "from" was never in this list, so stopping it made a
    # from/to ASYMMETRY. Measured on the live C10 goal
    # "one-way flight from New York (JFK) to Los Angeles (LAX)": the DESTINATION
    # field scored 0.00 while the origin field scored 4.00, and a promo LINK named
    # "Los Angeles Flights" scored 12.00 -- so a real field was indistinguishable
    # from an irrelevant one. Removing just "to" lifts To 0.00 -> 4.00 (equal to
    # From) and leaves every link score unchanged.
    #
    # "in"/"on"/"at"/"for"/"by" STAY stopped. I removed them too on the theory that
    # forms also label fields "On"/"At"/"In", but never measured any of them -- and
    # unlike "to" they appear in ordinary goal prose constantly ("find X in the
    # store", "in stock", "search for"), so stopping them is right and dropping them
    # only added noise. Only the measured case earns the exception.
    _STOP = {
        "a", "an", "the", "and", "or", "but", "in", "on", "at",
        "of", "for", "is", "it", "be", "as", "do", "by",
    }
    tokens = re.findall(r"[a-z0-9]+", goal.lower())
    seen: Set[str] = set()
    result: List[str] = []
    for t in tokens:
        if t not in _STOP and t not in seen:
            seen.add(t)
            result.append(t)
    return result


def _relevance_score(tool: Dict[str, Any], goal_tokens: List[str]) -> float:
    """Return a relevance score >= 0 for *tool* given pre-tokenised *goal_tokens*.

    Scoring:
    * Each goal token that appears as a substring of the tool *name* contributes
      _GOAL_NAME_WEIGHT.
    * Each goal token that appears as a substring of the tool *description*
      contributes _GOAL_DESC_WEIGHT.
    * Tokens counted in both name and description are not double-subtracted —
      scores are additive so exact name matches naturally dominate.
    """
    if not goal_tokens:
        return 0.0

    name = tool.get("name", "").lower()
    description = tool.get("description", "").lower()

    score = 0.0
    for token in goal_tokens:
        if token in name:
            score += _GOAL_NAME_WEIGHT
        if token in description:
            score += _GOAL_DESC_WEIGHT
    return score


def _tool_confidence(tool: Dict[str, Any]) -> float:
    meta = tool.get("meta")
    if not isinstance(meta, dict):
        return 0.0
    value = meta.get("confidence", 0.0)
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def _tool_safety_score(tool: Dict[str, Any]) -> float:
    meta = tool.get("meta")
    if not isinstance(meta, dict):
        return 0.0
    capability = meta.get("capability")
    if not isinstance(capability, dict):
        return 0.0
    category = str(capability.get("category") or "").lower()
    score = _CAPABILITY_SAFETY_SCORE.get(category, 0.0)
    if capability.get("mutates_remote"):
        score -= 0.5
    if capability.get("requires_browser"):
        score -= 0.1
    return score


def _tool_actionability_score(tool: Dict[str, Any]) -> float:
    meta = tool.get("meta")
    if not isinstance(meta, dict):
        return 0.0
    score = 0.0
    action = str(meta.get("action") or "").lower()
    if action in _STRUCTURED_ACTIONS:
        score += 0.6
    if action in _INTERACTIVE_ACTIONS:
        score += 0.4
    if meta.get("verifier") or meta.get("postcondition") or meta.get("postconditions"):
        score += 0.4
    if meta.get("url") or meta.get("app_data") is not None:
        score += 0.2
    if meta.get("selector") or meta.get("selector_candidates"):
        score += 0.2
    return score


def _ranking_tuple(tool: Dict[str, Any], goal_tokens: List[str]) -> Tuple[float, float, float, float]:
    return (
        _relevance_score(tool, goal_tokens),
        _tool_safety_score(tool),
        _tool_confidence(tool),
        _tool_actionability_score(tool),
    )


def _estimate_tool_tokens(tool: Dict[str, Any]) -> int:
    """Return a rough token estimate for a single tool dict.

    Heuristic: 1 token ≈ 4 bytes of JSON-serialised text (GPT-style thumb-rule).
    We add +8 tokens of overhead for the surrounding structure that every tool
    incurs when embedded in a model request.

    Runtime-only metadata such as verifier payloads, identity hashes, and source
    confidence is intentionally excluded. Those fields are useful for Hydra and
    metadata-preserving harnesses, but they should not cause the context-budget
    selector to drop every visible action on a tight budget.
    """
    visible_tool: Dict[str, Any] = {
        "name": tool.get("name", ""),
        "description": tool.get("description", ""),
        "parameters": tool.get("parameters", {}),
    }
    meta = tool.get("meta")
    if isinstance(meta, dict):
        visible_meta = {
            key: meta[key]
            for key in ("action", "role", "target_name", "target_placeholder")
            if key in meta
        }
        capability = meta.get("capability")
        if isinstance(capability, dict) and capability.get("category"):
            visible_meta["capability"] = {"category": capability["category"]}
        if visible_meta:
            visible_tool["meta"] = visible_meta
    raw = json.dumps(visible_tool, separators=(",", ":"))
    return max(1, len(raw) // 4) + 8


def _deduplicate_dom_controls(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse duplicate AX labels that resolve to one concrete DOM control."""
    kept: List[Dict[str, Any]] = []
    positions: Dict[Tuple[str, str], int] = {}

    def identity(tool: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        meta = tool.get("meta")
        if not isinstance(meta, dict) or meta.get("action") not in _INPUT_ACTIONS:
            return None
        dom_identity = meta.get("dom_identity")
        if not isinstance(dom_identity, dict):
            return None
        dom_id = str(dom_identity.get("id") or "").strip().lower()
        if dom_id:
            return ("id", dom_id)
        selector_hint = str(dom_identity.get("selector_hint") or "").strip()
        return ("selector", selector_hint) if selector_hint else None

    def quality(tool: Dict[str, Any]) -> Tuple[int, int, int]:
        meta = tool.get("meta") or {}
        target = str(meta.get("target_name") or "").strip()
        generic = target.lower() in {"", "field", "input", "text"}
        selector = str(meta.get("selector") or "")
        return (0 if generic else 1, 1 if selector else 0, -len(target))

    for tool in tools:
        key = identity(tool)
        if key is None or key not in positions:
            if key is not None:
                positions[key] = len(kept)
            kept.append(tool)
            continue
        index = positions[key]
        if quality(tool) > quality(kept[index]):
            kept[index] = tool
    return kept


# ---------------------------------------------------------------------------
# The 5 static "helper" tools that are always appended at the end of the list.
# Defined as a function so callers can introspect them easily in tests.
# ---------------------------------------------------------------------------

def _helper_tools() -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = [
        {
            # `navigate` is a valid executor action (it is in _BROWSER_ACTIONS and is
            # dispatched), and BOTH the operator doctrine ("Use browser actions
            # (`navigate`, `click`, ...)") and the read-failure message ("this session
            # has a live browser: use navigate to render this URL in the browser
            # instead") tell the driver to use it -- but no descriptor existed, so it
            # could never be selected. Live C13 followed that guidance on its 9th
            # decision and was refused: "policy returned tool 'navigate' which was not
            # present in the tools list offered this turn", wasting a decision AND
            # leaving the capability stranded.
            #
            # Unlike click/type/select_option, navigate is PAGE-INDEPENDENT -- no
            # element can produce it -- so a helper descriptor is the only way it can
            # ever reach the driver.
            "name": "navigate",
            "description": (
                "Navigates the browser to a URL and recompiles the page's tools. Use "
                "when the next step lives on a different page (a link you know the URL "
                "of, or a URL a read returned). Browser sessions only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Absolute URL to open"}
                },
                "required": ["url"],
            },
            "meta": {"action": "navigate"},
        },
        {
            "name": "evaluate_javascript",
            "description": "Evaluates a custom JavaScript expression in the page context and returns the result",
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "description": "The JS expression to execute"}
                },
                "required": ["expression"]
            },
            "meta": {"action": "evaluate_js"}
        },
        {
            "name": "scroll_page",
            "description": (
                "Scrolls the page viewport by specified horizontal (x) and vertical (y) pixel "
                "offsets. For an infinite-scroll or 'Load more' list, pass until='stable' to "
                "harvest the list in ONE call instead of one call per screenful: it scrolls to "
                "the bottom AND clicks the page's load-more control each round, bounded at "
                "45s / 40 rounds. Read `complete` before you state a total -- it is True only "
                "when the list stopped growing AND no load-more control was left on the page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer", "description": "Horizontal scroll offset in pixels", "default": 0},
                    "y": {"type": "integer", "description": "Vertical scroll offset in pixels", "default": 250},
                    "until": {
                        "type": "string",
                        "enum": ["stable"],
                        "description": (
                            "'stable' harvests in a bounded loop -- scrolling to the bottom and "
                            "clicking any load-more control -- until neither the page height nor "
                            "the item count grows for two rounds; the result names the stop reason "
                            "and says so when items may remain unloaded"
                        ),
                    },
                    "item_selector": {
                        "type": "string",
                        "description": (
                            "Optional CSS selector counted each round when until='stable'; "
                            "defaults to every element on the page"
                        ),
                    }
                }
            },
            "meta": {"action": "scroll"}
        },
        {
            "name": "extract_page_content",
            "description": (
                "Extracts the main readable text content from the page, heuristically removing "
                "boilerplate (navbars, footers, ads) to provide clean LLM-ready context."
            ),
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "extract_content"}
        },
        {
            "name": "query_semantic_data",
            "description": "Extracts structured data from the page using natural language queries (AgentQL style).",
            "parameters": {
                "type": "object",
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of data points to extract, e.g., ['product price', 'author name']"
                    }
                },
                "required": ["queries"]
            },
            "meta": {"action": "semantic_extract"}
        },
        {
            "name": "mark_visual_elements",
            "description": (
                "Draws numbered bounding boxes around all interactive elements on the page "
                "for visual VLM processing (Skyvern/Set-of-Mark style)."
            ),
            "parameters": {"type": "object", "properties": {}},
            "meta": {"action": "visual_mark"}
        },
        {
            "name": "read_web_page",
            "description": (
                "Read the text content of ANY other web page as markdown, without "
                "leaving the current session. Use this to gather a SECOND source (e.g. "
                "cross-reference another site) or to open a link's target. Browserless and "
                "fast: it fetches the URL directly and, if the page is blocked or JS-only, "
                "falls back to a rendering proxy -- so you rarely need to navigate the "
                "browser just to read something. Pass 'query' with what you are looking "
                "for (e.g. 'first-release year') so the fact-relevant lines are surfaced "
                "even on a very long page."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "The absolute URL to read"},
                    "query": {
                        "type": "string",
                        "description": (
                            "Optional: what to look for on the page; surfaces the most "
                            "relevant lines instead of just the page head."
                        ),
                    },
                },
                "required": ["url"],
            },
            "meta": {"action": "web_read"},
        },
        {
            "name": "recompile_page",
            "description": (
                "Re-scan the CURRENT page's live DOM and rebuild the tool list. "
                "Use when the available tools don't match what the page now shows "
                "-- a widget that appeared after the page loaded, or an SPA route "
                "change. ALSO use it when the tool you need seems missing: this "
                "page has more controls than fit the tool list, so pass `query` "
                "describing what you are looking for (e.g. 'email address input') "
                "and the rebuilt list will favour those. Browser sessions only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": (
                            "Optional. What you are looking for on this page. "
                            "Ranks the rebuilt tool list toward it, surfacing "
                            "controls that did not fit the previous list."
                        ),
                    },
                },
            },
            "meta": {"action": "recompile_page"},
        },
    ]
    # These are ALWAYS-AVAILABLE capabilities, not site tools: no page element can
    # produce them, and they stay valid whatever the page shows. Mark them so the
    # downstream relevance ranker and prompt renderer can reserve them instead of
    # making them compete on goal-term overlap -- their descriptions are
    # deliberately generic, so on a tool-rich page they score ~0 against a concrete
    # goal while page-derived tools (named from page text) score high, and all 8
    # get evicted. Live C11: 11 successful steps, every one a click/type, zero
    # reads, because `extract_page_content` -- the only tool that reads the page
    # you are STANDING on -- never reached the menu, so "state the price" was
    # unreachable by construction.
    #
    # Stamped here for the whole set rather than per-entry so a helper added later
    # inherits it and cannot silently become rankable. Identity travels ON the
    # descriptor because head4_schema transitively imports runtime.planner, so a
    # planner->head4 import for a shared name list would be circular.
    for tool in tools:
        tool.setdefault("meta", {})["always_available"] = True
    return tools


# Playwright-MCP-parity deterministic control primitives. Opt-in (NOT added to
# every JIT page-tool list) so default tool counts and token budgets stay lean.
# Enabled via compile_schema(include_control_primitives=True) — e.g. by the MCP
# server. The ActionExecutor always handles these actions regardless of whether
# the tool descriptor is listed, so no capability is lost when the flag is off.
_CONTROL_PRIMITIVE_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "select_option",
        "description": "Select an option in a <select> dropdown by value or visible label.",
        "parameters": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "Optional CSS selector for the <select>"},
                "value": {"type": "string", "description": "Option value or label to select"},
            },
            "required": ["value"],
        },
        "meta": {"action": "select_option"},
    },
    {
        "name": "press_key",
        "description": "Press a keyboard key or chord, e.g. 'Enter', 'Tab', 'Escape', 'Control+A'.",
        "parameters": {
            "type": "object",
            "properties": {"key": {"type": "string", "description": "Key or chord to press"}},
            "required": ["key"],
        },
        "meta": {"action": "press_key"},
    },
    {
        "name": "hover_element",
        "description": "Hover the mouse over an element identified by its visible text/accessible name.",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string", "description": "Visible text of the element to hover"}},
            "required": ["target"],
        },
        "meta": {"action": "hover"},
    },
    {
        "name": "take_screenshot",
        "description": "Capture a PNG screenshot of the current page to a file path.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Optional output file path"},
                "full_page": {"type": "boolean", "description": "Capture the full scrollable page", "default": False},
            },
        },
        "meta": {"action": "screenshot"},
    },
    {
        "name": "save_pdf",
        "description": "Save the current page as a PDF file (Chromium headless only).",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Optional output file path"}},
        },
        "meta": {"action": "pdf"},
    },
    # "Open the third result, then go back and try the second" is one of the
    # most ordinary things anyone does on the web, and there was no action for
    # it at all -- the only way back was re-navigating by URL, which loses POST
    # results and scroll position, and is impossible when the previous page's
    # URL was never seen (a form POST, a redirect chain, a result page reached
    # by clicking). The browser already keeps this history.
    {
        "name": "go_back",
        "description": (
            "Go back one entry in the browser's history, returning to the "
            "previous page. Use this to return to a list or search results "
            "after opening one of its links, rather than re-navigating by URL."
        ),
        "parameters": {"type": "object", "properties": {}},
        "meta": {"action": "go_back"},
    },
    {
        "name": "go_forward",
        "description": "Go forward one entry in the browser's history, undoing a go_back.",
        "parameters": {"type": "object", "properties": {}},
        "meta": {"action": "go_forward"},
    },
    # A slider handle, a drag-and-drop list, a price filter and a map pan share
    # ONE gesture, and there was no action for it. A custom (non-`<input
    # type=range>`) slider offers nothing to click and nothing to type into, so
    # the control was unreachable however many other tools compiled. One
    # PARAMETERISED primitive rather than several narrow ones (drag_slider /
    # drop_on / pan): every entry in this list is stamped always_available, so
    # each one costs schema budget on every page it is enabled for, and the
    # eviction logger has been measured dropping 22 tools in one live run.
    {
        "name": "drag_element",
        "description": (
            "Drag one element: sliders, drag-and-drop lists, price filters, map "
            "panning. Grab 'source', then give 'target' to drop on, or 'dx'/'dy' "
            "pixels to move by."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Element to grab (text, id or CSS selector)"},
                "target": {"type": "string", "description": "Element to drop onto"},
                "dx": {"type": "number", "description": "Horizontal pixels, when there is no target"},
                "dy": {"type": "number", "description": "Vertical pixels, when there is no target"},
            },
            "required": ["source"],
        },
        "meta": {"action": "drag"},
    },
    # "Get me the CSV/PDF this page links to" (DATA-41, NAV-20). H2 already
    # compiles a per-link download tool, but a page whose file link is behind a
    # menu or rendered late offers none -- so there was no general way to ask
    # for a file at all. Succeeds only when a file really arrives on disk.
    {
        "name": "download_file",
        "description": (
            "Download a file the current page links to. Give 'target' (the "
            "download link's visible text) or 'url' (the href of a link on this "
            "page). Fails unless a file actually arrives, so a link that renders "
            "a page instead of serving a file is reported as such."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Visible text of the download link"},
                "url": {"type": "string", "description": "href of a download link on this page"},
            },
        },
        "meta": {"action": "download_file"},
    },
    {
        "name": "switch_page",
        "description": (
            "Work in another open tab or popup. With no argument this takes the "
            "newest tab -- use it right after a link opens one."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Part of the tab's url or title"},
                "index": {"type": "number", "description": "Zero-based tab index"},
            },
        },
        "meta": {"action": "switch_page"},
    },
]

# Same class as the _helper_tools() set: page-independent capabilities that stay
# valid whatever the page shows, so they must be reserved rather than ranked
# against goal-term overlap. Marked here (not at the append site) so the rule
# holds for every consumer of this constant. Latent rather than observed -- these
# are opt-in, so no live class has hit it yet -- but it is the identical defect.
for _primitive in _CONTROL_PRIMITIVE_TOOLS:
    _primitive.setdefault("meta", {})["always_available"] = True
del _primitive


class SchemaEngine:
    #: ARIA roles whose activation IS a click. `option`/`menuitem` are the
    #: choice half of every custom picker (APP-11 / FORM-04 / FORM-31); the
    #: roving-tabindex pattern parks the non-active ones at `tabindex="-1"`,
    #: which is exactly what a tabindex sweep cannot see, so the ROLE is the
    #: only reliable handle on them.
    _CLICK_ROLES = frozenset(
        {
            "button",
            "link",
            "checkbox",
            "radio",
            "switch",
            "option",
            "menuitem",
            "menuitemcheckbox",
            "menuitemradio",
            "tab",
        }
    )

    def compile_schema(
        self,
        simplified_axtree: Dict[str, Any],
        api_tools: Optional[List[Dict[str, Any]]] = None,
        max_tokens: Optional[int] = None,
        max_tools: Optional[int] = None,
        goal: Optional[str] = None,
        include_control_primitives: bool = False,
    ) -> List[Dict[str, Any]]:
        """Parse the simplified accessibility tree and compile it into JIT tools.

        Parameters
        ----------
        simplified_axtree:
            The page accessibility tree (as produced by Head 2).
        api_tools:
            Optional list of pre-built API-level tools to merge in.
        max_tokens:
            Soft token budget for the *dynamic* (page-derived + api) portion.
            Defaults to ``MAX_TOKENS_DEFAULT`` (4 000).  Helper tools are always
            appended *after* budgeting and do not count against this limit.
        max_tools:
            Hard ceiling on total tool count (including helpers).
            Defaults to ``MAX_TOOLS_HARD`` (100).
        goal:
            Optional natural-language description of the current agent goal.
            When supplied, tools are scored by relevance (token overlap between
            goal words and each tool's name + description, with higher weight for
            name matches), then by safety, confidence, and actionability. The
            highest-scoring tools are selected first to fill the token budget.
            This ensures the most goal-relevant tools survive truncation rather
            than being eliminated by DOM order, while ties prefer safer and more
            trustworthy descriptors.

            When *goal* is ``None`` (the default), the selection order falls
            back to: interactive controls (``type``/``click`` actions) first,
            then other dynamic tools. Within each lane, safer, higher-confidence
            descriptors are preferred under tight budgets.
        """
        logger.info("Head 4: Generating JIT tool schemas...")

        # A PROMPT BUDGET MUST NOT DESTROY CAPABILITY THE PROMPT WAS NEVER GOING TO
        # SHOW. Defaulting to MAX_TOKENS_DEFAULT here made the token sweep below
        # delete real page controls from the CATALOG: the survivors become
        # `_registry_seed_tools` (sdk.py:2207) -> the registry -> `mounted["tools"]`
        # -> `raw_tools_for_policy`, which is the orchestrator's ALLOWLIST
        # (orchestrator.py:6354). A dropped control therefore stopped existing, and
        # naming it cost a full driver round-trip -- ~85% of wall. MEASURED live:
        # "Token budget (4000) reached after 59 dynamic tools. Dropping 28 tool(s)."
        #
        # It was never the prompt bound. `filter_tools_by_relevance` (planner.py:473,
        # `limit=20`) narrows the catalog before the LLM sees anything and is its ONLY
        # caller, with no override -- the prompt holds ~20 site tools whether the
        # catalog holds 59 or 100. So the sweep protected nothing and cost 28
        # capabilities per page: a layering error, not a tuning problem.
        #
        # `tool_ceiling` (MAX_TOOLS_HARD) remains the catalog's bound, and an explicit
        # `max_tokens` is still honoured exactly as before -- no production caller
        # passes one, so this changes the default only.
        token_budget = max_tokens
        tool_ceiling = max_tools if max_tools is not None else MAX_TOOLS_HARD

        # --- 1. Collect page-derived tools (with duplicate-name disambiguation) ---
        raw_tools: List[Dict[str, Any]] = []
        self._find_tools_recursive(simplified_axtree, raw_tools)
        raw_tools = _deduplicate_dom_controls(raw_tools)

        # --- 2. Merge API tools if provided ---
        if api_tools:
            logger.info(f"Head 4: Incorporating {len(api_tools)} API fallback tools.")
            raw_tools.extend(self._structured_tools_with_metadata(api_tools))

        # --- 3. Rank candidates before token-budget selection ---
        if goal is not None:
            # Goal-driven: rank by relevance first, then descriptor quality.
            # Stable sort preserves original order on exact ties.
            goal_tokens = _tokenise_goal(goal)
            logger.info(
                f"Head 4: Goal-driven ranking with tokens {goal_tokens!r} "
                f"across {len(raw_tools)} candidate tool(s)."
            )
            if goal_tokens:
                raw_tools = sorted(
                    raw_tools,
                    key=lambda t: _ranking_tuple(t, goal_tokens),
                    reverse=True,
                )
        else:
            # No goal: prioritise interactive controls (type/click) over generic
            # helpers, then use descriptor quality inside each priority tier.
            def _priority(t: Dict[str, Any]) -> int:
                action = t.get("meta", {}).get("action", "")
                return 0 if action in _INTERACTIVE_ACTIONS else 1

            raw_tools = sorted(
                raw_tools,
                key=lambda t: (
                    _priority(t),
                    -_tool_safety_score(t),
                    -_tool_confidence(t),
                    -_tool_actionability_score(t),
                ),
            )

        # --- 4. Token-aware selection (keep tools within soft budget) ---
        selected_tools: List[Dict[str, Any]] = []
        accumulated_tokens = 0

        # Capability floor (see _MIN_INPUT_TOOLS): admit the best-ranked form
        # inputs BEFORE the budget sweep, so a link-heavy page can never leave the
        # driver with nothing to type into. Everything else still competes on rank.
        floor_tools = [
            tool
            for tool in raw_tools
            if (tool.get("meta") or {}).get("action") in _INPUT_ACTIONS
        ][:_MIN_INPUT_TOOLS]
        floor_ids = {id(tool) for tool in floor_tools}
        for tool in floor_tools:
            accumulated_tokens += _estimate_tool_tokens(tool)
        if floor_tools and token_budget is not None and accumulated_tokens > token_budget:
            logger.info(
                f"Head 4: reserving {len(floor_tools)} form-input tool(s) "
                f"(~{accumulated_tokens} tokens) ahead of the {token_budget}-token "
                "budget so the page stays fillable."
            )

        for tool in raw_tools:
            if id(tool) in floor_ids:
                continue  # already reserved above
            cost = _estimate_tool_tokens(tool)
            if token_budget is not None and accumulated_tokens + cost > token_budget:
                logger.warning(
                    f"Head 4: Token budget ({token_budget}) reached after "
                    f"{len(selected_tools) + len(floor_tools)} dynamic tools "
                    f"(~{accumulated_tokens} tokens estimated). "
                    f"Dropping "
                    f"{len(raw_tools) - len(selected_tools) - len(floor_tools)} tool(s)."
                )
                break
            selected_tools.append(tool)
            accumulated_tokens += cost

        # Restore ranked order across reserved + budget-selected tools, so the
        # reservation changes WHICH tools survive, never their relative priority.
        if floor_tools:
            keep = {id(tool) for tool in selected_tools} | floor_ids
            selected_tools = [tool for tool in raw_tools if id(tool) in keep]

        # --- 5. Hard MAX_TOOLS safety net (applied *before* helpers are added) ---
        helpers = _helper_tools()
        if include_control_primitives:
            # Playwright-MCP-parity deterministic control surface (opt-in).
            # COPIES, because this constant outlives the call. `helpers + list`
            # builds a new LIST but shares the same DICTS, and step 6 below
            # stamps `schema_version` into every tool IN PLACE -- so one compile
            # wrote into the module constant for the life of the process
            # (measured: json.dumps 3,945 -> 4,215 chars). `_helper_tools()`
            # escaped this only because it builds fresh dicts per call.
            #
            # It is idempotent, so the growth is bounded; the damage is not size
            # but that a CONSTANT stopped being constant, and what a reader saw
            # depended on whether anything had compiled first. That is what made
            # `test_the_control_primitive_budget_cannot_silently_evict_page_tools`
            # pass alone and fail in a whole-suite process.
            #
            # `meta` is copied too: it is the sub-dict other layers stamp
            # (registry.py overwrites `meta["side_effect"]`), so sharing it would
            # leave the same hole one level down.
            helpers = helpers + [
                {**primitive, "meta": dict(primitive.get("meta") or {})}
                for primitive in _CONTROL_PRIMITIVE_TOOLS
            ]
        # Reserve room for the helpers so total count never exceeds ceiling.
        # Clamp to >= 0 so a tiny ceiling (smaller than the helper count) cannot
        # produce a negative slice bound.
        dynamic_ceiling = max(0, tool_ceiling - len(helpers))
        if len(selected_tools) > dynamic_ceiling:
            logger.warning(
                f"Head 4: Hard ceiling hit — truncating dynamic tools from "
                f"{len(selected_tools)} to {dynamic_ceiling}."
            )
            # THE FLOOR MUST SURVIVE EVERY TRUNCATION, NOT ONE OF THEM. This slice
            # had no floor protection because the token sweep above almost always
            # cut first, so the ceiling was reached only on pages that had already
            # been thinned. With the token sweep no longer bounding the catalog,
            # THIS is the cut that lands -- and a plain `[:dynamic_ceiling]` starves
            # exactly what `_MIN_INPUT_TOOLS` exists to protect: ranking is purely
            # lexical, so a page of 100 goal-matching links outranks a field
            # labelled "To". Caught by `test_form_inputs_survive_the_token_budget_
            # alongside_many_links`, which failed with "selected 100 tools, all
            # non-input".
            #
            # Same mechanism as the reservation above -- take the head of the ranked
            # list, then reinstate reserved inputs in ranked order -- so the ceiling
            # changes WHICH tools survive, never their relative priority.
            kept = selected_tools[:dynamic_ceiling]
            if floor_tools:
                kept_ids = {id(tool) for tool in kept}
                missing = [tool for tool in floor_tools if id(tool) not in kept_ids]
                if missing:
                    room = max(0, dynamic_ceiling - len(missing))
                    keep_ids = {id(tool) for tool in kept[:room]} | {
                        id(tool) for tool in missing
                    }
                    kept = [tool for tool in selected_tools if id(tool) in keep_ids]
            # ...AND THE DRIVER IS TOLD THEY EXISTED.
            #
            # This slice removes controls from the CATALOG, which is also the
            # orchestrator's allowlist -- so a truncated control stops existing
            # and naming it costs a full driver round-trip. Until now the only
            # trace was the `logger.warning` above, and boards run at WARNING.
            #
            # The planner already OWNS the withheld announcement
            # (`planner._announce_withheld`) and `llm_policy` is its only reader.
            # A tool cut here never reaches the planner, so the count is handed
            # to that owner rather than stamped as a competing notice: two
            # producers writing one key is the defect still open as item 73,
            # where `registry.py:330` silently wins over `capabilities._side_effect`.
            kept_ids = {id(tool) for tool in kept}
            dropped = [tool for tool in selected_tools if id(tool) not in kept_ids]
            dropped_names = [
                str(tool.get("name") or "")[:48]
                for tool in dropped[:12]
                if str(tool.get("name") or "").strip()
            ]
            if dropped_names:
                carrier = next(
                    (h for h in helpers if h.get("name") == "recompile_page"),
                    next(
                        (h for h in helpers if (h.get("meta") or {}).get("always_available")),
                        None,
                    ),
                )
                if carrier is not None:
                    # COPIED, NEVER MUTATED. The helpers come from module-level
                    # constants, and an in-place stamp is exactly the
                    # "a CONSTANT stopped being constant" bug documented a few
                    # lines above -- it made one test pass alone and fail in a
                    # whole-suite process.
                    stamped_helper = {
                        **carrier,
                        "meta": {
                            **(carrier.get("meta") or {}),
                            "ceiling_withheld": dropped_names,
                            "ceiling_withheld_total": len(dropped),
                        },
                    }
                    helpers = [
                        stamped_helper if helper is carrier else helper
                        for helper in helpers
                    ]
            selected_tools = kept

        tools = selected_tools + helpers

        # --- 6. Stamp schema version on every tool ---
        for tool in tools:
            tool["schema_version"] = SCHEMA_VERSION

        return tools

    def compile_capabilities(
        self,
        jit_tools: List[Dict[str, Any]],
        *,
        namespace: str,
        fallback_chain: Optional[List[str]] = None,
        archive: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """Compile Head 4 tool descriptors into Hydra's canonical capability IR.

        H4 owns the exported descriptor contract.  This method makes the
        canonical catalog a compile-stage artifact instead of an SDK-only
        compatibility wrapper, while reusing the shared IR normalizer.

        Before conversion, candidates that resolve to the same normalized
        endpoint identity (origin + method + path) are collapsed into one
        canonical capability; the demoted alternates are recorded as ordered
        ``fallback_ids`` on the survivor rather than being dropped with no
        trace. See :func:`_endpoint_identity` / :func:`_dedup_signal_score`.
        """
        deduped_tools, fallback_ids_by_position = self._deduplicate_tools(
            jit_tools or [], namespace=namespace
        )
        capabilities = tools_to_capabilities(
            deduped_tools,
            namespace=namespace,
            fallback_chain=fallback_chain,
        )
        for cap, fallback_ids in zip(capabilities, fallback_ids_by_position):
            if fallback_ids:
                cap.setdefault("meta", {})["fallback_ids"] = list(fallback_ids)
        if archive is not None and hasattr(archive, "get_drift_fingerprints"):
            try:
                stored_fingerprints = {
                    str(f.get("capability_id")): f
                    for f in (archive.get_drift_fingerprints(namespace) or [])
                    if isinstance(f, dict) and f.get("capability_id")
                }
                if stored_fingerprints:
                    def _stable_json_hash(val: Any) -> str:
                        safe_val = redact_secrets(val)
                        encoded = json.dumps(safe_val, sort_keys=True, default=str)
                        return hashlib.sha256(encoded.encode("utf-8", errors="replace")).hexdigest()

                    for cap in capabilities:
                        cap_id = cap.get("id")
                        if not cap_id or cap_id not in stored_fingerprints:
                            continue
                        raw_meta = cap.get("meta")
                        meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                        identity = cap.get("identity")
                        if not isinstance(identity, dict):
                            identity = meta.get("identity") if isinstance(meta.get("identity"), dict) else {}

                        curr_fp = {
                            "schema_hash": _stable_json_hash(cap.get("input_schema") or {}),
                            "output_schema_hash": _stable_json_hash(cap.get("output_schema") or {}),
                            "source_type": str(cap.get("source_type") or ""),
                            "side_effect": str(cap.get("side_effect") or ""),
                            "verifier_hash": _stable_json_hash(cap.get("verifier") or {}),
                            "identity_hash": _stable_json_hash(identity),
                        }

                        stored_record = stored_fingerprints[cap_id]
                        stored_fp = stored_record.get("fingerprint") or {}

                        drifted = stored_fp != curr_fp
                        if drifted:
                            if hasattr(archive, "detect_capability_drift"):
                                archive.detect_capability_drift(namespace, cap_id, curr_fp)
                            cap.setdefault("meta", {})["drifted"] = True
            except Exception:
                pass

        return capabilities

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _deduplicate_tools(
        tools: List[Dict[str, Any]],
        *,
        namespace: str,
    ) -> Tuple[List[Dict[str, Any]], List[Optional[List[str]]]]:
        """Collapse candidates sharing an :func:`_endpoint_identity`.

        Returns ``(kept_tools, fallback_ids_by_position)`` where
        ``kept_tools`` is the subset of *tools* to actually convert (one per
        endpoint group, plus every tool with no derivable identity, in
        original relative order) and ``fallback_ids_by_position[i]`` is
        either ``None`` or the ordered (highest-signal-first) list of
        capability ids the alternates demoted from ``kept_tools[i]``'s group
        would resolve to if converted independently.

        Deterministic: grouping key and ranking are pure functions of each
        tool dict's content, and ties within a group break on first-seen
        (original) position -- independent of overall input ordering.
        """
        dict_tools = [tool for tool in (tools or []) if isinstance(tool, dict)]

        groups: Dict[Tuple[str, str, str], List[int]] = {}
        for index, tool in enumerate(dict_tools):
            identity = _endpoint_identity(tool)
            if identity is not None:
                groups.setdefault(identity, []).append(index)

        drop_indices: Set[int] = set()
        fallback_ids_by_index: Dict[int, List[str]] = {}
        for indices in groups.values():
            if len(indices) < 2:
                continue
            ranked = sorted(
                indices,
                key=lambda i: (_dedup_signal_score(dict_tools[i]), -i),
                reverse=True,
            )
            survivor_index, alternate_indices = ranked[0], ranked[1:]
            fallback_ids_by_index[survivor_index] = [
                tool_to_capability(dict_tools[i], namespace=namespace).id
                for i in alternate_indices
            ]
            drop_indices.update(alternate_indices)

        kept_tools: List[Dict[str, Any]] = []
        fallback_ids_by_position: List[Optional[List[str]]] = []
        for index, tool in enumerate(dict_tools):
            if index in drop_indices:
                continue
            kept_tools.append(tool)
            fallback_ids_by_position.append(fallback_ids_by_index.get(index))
        return kept_tools, fallback_ids_by_position

    def _find_tools_recursive(
        self,
        node: Dict[str, Any],
        tools: List[Dict[str, Any]],
        _seen_names: Optional[Dict[str, int]] = None,
        _inside_native_select: bool = False,
    ):
        """Depth-first traversal; appends one tool per interactive element.

        Duplicate tool names are disambiguated by appending ``_2``, ``_3``, …
        so every emitted tool has a globally unique ``name``.

        *_inside_native_select* suppresses the ``option`` click branch beneath a
        real ``<select>``: its choices are already reachable through the ONE
        ``select_*`` tool the combobox branch emitted, and emitting one click
        tool per ``<option>`` would spend a 40-country dropdown's worth of the
        4000-token budget evicting the page's real controls.
        """
        # _seen_names is initialised once per public call (top of tree)
        if _seen_names is None:
            _seen_names = {}

        role = node.get("role", "").lower()
        name = node.get("name", "").strip()
        placeholder = node.get("placeholder", "").strip()
        # Real DOM attributes, when the AXTree source was able to supply
        # them (see ``_input_selector`` docstring). head2_compiler's CDP read
        # path now populates these via a best-effort DOM-identity enrichment
        # (``_read_dom_identity_map``); the legacy snapshot / aria_snapshot
        # paths cannot and leave them absent, in which case the fallback
        # probes below still apply.
        dom_name = str(node.get("dom_name") or "").strip()
        dom_id = str(node.get("dom_id") or "").strip()
        dom_tag = str(node.get("dom_tag") or "").strip().lower()

        # --- File upload controls ---
        if role == "fileupload":
            field_label = name or placeholder or dom_name or "file"
            tool_name = self._unique_name(
                self._sanitize_name(f"upload_{field_label}"), _seen_names
            )
            selector_hint = str(node.get("selector_hint") or "")
            selector = selector_hint or self._input_selector(
                role, name, placeholder, dom_name=dom_name, dom_id=dom_id
            )
            meta = {
                "role": role,
                "target_name": name,
                "target_placeholder": placeholder,
                "action": "set_input_files",
                "accept": str(node.get("accept") or ""),
                "multiple": bool(node.get("multiple")),
            }
            if dom_id or selector_hint:
                meta["dom_identity"] = {
                    "id": dom_id,
                    "selector_hint": selector_hint,
                }
            if selector:
                meta["selector"] = selector
                meta["selector_candidates"] = [selector]
                meta["selector_is_exact"] = True
                meta["verifier"] = {
                    "type": "runtime_evidence",
                    "checks": ["allowlisted_attachment_accepted"],
                }
            self._stamp_descriptor_identity(meta, node, capability_category="mutation")
            tools.append({
                "name": tool_name,
                "description": f"Uploads a local file to '{field_label}'",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to a caller-authorized local file",
                        }
                    },
                    "required": ["path"],
                },
                "meta": meta,
            })

        # --- Text and selection controls ---
        # (see _value_schema for why a dropdown's parameter differs from a text box's)
        elif role in ["textbox", "searchbox", "combobox", "input"]:
            native_select = role == "combobox" and dom_tag == "select"
            prefix = "select" if native_select else "input"
            field_label = (
                name
                or placeholder
                or dom_name
                or ("field" if native_select else "text")
            )
            base_name = self._sanitize_name(
                f"{prefix}_{field_label}"
            )
            tool_name = self._unique_name(base_name, _seen_names)
            meta = {
                "role": role,
                "target_name": name,
                "target_placeholder": placeholder,
                "action": "select_option" if native_select else "type",
            }
            # A synthetic contenteditable node (H2 _enrich_contenteditable)
            # carries a precomputed stable selector -- the AXTree exposes no
            # id/name for a bare contenteditable, so _input_selector cannot build
            # one. Prefer the hint; fall back to the derived selector otherwise.
            selector_hint = str(node.get("selector_hint") or "")
            if dom_id or selector_hint:
                meta["dom_identity"] = {
                    "id": dom_id,
                    "selector_hint": str(selector_hint or ""),
                }
            # A SELECTOR THAT SURVIVES A PAGE LOAD BEATS ONE STAMPED ON THIS
            # DOCUMENT. `data-hydra-in`/`-ce` are attributes H2's enrichment
            # WRITES onto the live page to give a control a handle when it has no
            # id, and they do not exist in the next document. MEASURED on mojeek:
            # `select_t`'s stamped selector resolved before a reload and NOT
            # after, while `select[name="t"]` works across both.
            #
            # ⚠ Only a selector built from a REAL DOM identity outranks the hint.
            # With no dom_name/dom_id, `_input_selector` falls back to an
            # `[aria-label*=...]` probe derived from the ACCESSIBLE name -- the
            # guess its own docstring warns "can never match the real DOM
            # attribute". A stamped handle that definitely resolves beats a
            # derived one that probably does not, so a bare contenteditable (no
            # name, no id) keeps its stamp, which is the case the stamp is for.
            derived = self._input_selector(
                role, name, placeholder, dom_name=dom_name, dom_id=dom_id
            )
            selector = derived if (dom_name or dom_id) and derived else (
                str(selector_hint) or derived
            )
            if selector:
                meta["selector"] = selector
                meta["selector_candidates"] = [selector]
                if not self._looks_sensitive(name, placeholder):
                    # Verify the field CONTAINS the typed value, not that it
                    # EQUALS it: typing into a field that already holds content
                    # (e.g. Wikipedia's pre-filled #wpTextbox1 sandbox boilerplate,
                    # or any "add to the existing text" edit) legitimately leaves
                    # the value as a SUPERSET of what was typed, so an exact
                    # value_equals check false-fails a type that actually worked.
                    meta["postcondition"] = {
                        "text_contains": {
                            "selector": selector,
                            "expected_arg": "value",
                        }
                    }
                    meta["verifier"] = {
                        "type": "postcondition",
                        "checks": ["text_contains"],
                    }
            self._stamp_descriptor_identity(meta, node, capability_category="mutation")
            _select_opts = self._select_options(node) if native_select else []
            tools.append({
                "name": tool_name,
                # THE OPTIONS GO IN THE TOOL-LEVEL DESCRIPTION, and that is the
                # whole point. `llm_policy._render_tool_summary_line` renders
                # "name: <this string> (params: <property NAMES>)" -- it renders
                # neither the value property's `enum` nor its description, so
                # 9c4abed put the option list somewhere the driver never reads.
                # Measured on the shipped code:
                #   - select_theme: Selects an option in the dropdown 'theme' (params: value)
                # The enum stays (it is right for function-calling drivers and
                # for validation); this is the half the prompt actually carries.
                "description": (
                    (
                        f"Selects an option in the dropdown '{name or placeholder or dom_name}'"
                        + (f" (field {dom_name!r})" if dom_name else "")
                        + (
                            f". Options: {self._options_summary(_select_opts)}"
                            if _select_opts
                            else ""
                        )
                    )
                    if native_select
                    else f"Fills the input field '{name or placeholder}' with text"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"value": self._value_schema(node, native_select)},
                    "required": ["value"]
                },
                "meta": meta
            })

        # --- Click controls ---
        # APP-11 / FORM-04 / FORM-31: `option` and `menuitem` are how EVERY
        # custom picker on the web renders the thing you are supposed to pick
        # -- a React-Select suggestion, a search dropdown, a sort menu. They
        # were absent here, so typing into an autocomplete compiled a tool and
        # choosing from it compiled nothing. `_CLICK_ROLES` is the one place
        # that list lives; see `_inside_native_select` for why a real
        # `<select>`'s options are deliberately excluded.
        elif role in self._CLICK_ROLES and not (role == "option" and _inside_native_select):
            if name:  # Skip nameless structural controls
                # Disambiguate identically-named controls (a product grid's six
                # "Add to cart" buttons) using the nearby product context H2
                # recovered, so the planner can pick the right item and the click
                # targets the right element (a unique #id selector below).
                dom_context = str(node.get("dom_context") or "").strip()
                dom_price = str(node.get("dom_price") or "").strip()
                dom_id = str(node.get("dom_id") or "").strip()
                field_context = (
                    dom_context
                    or (dom_name if role in {"checkbox", "radio", "switch"} else "")
                )
                label = f"{name} {field_context}".strip() if field_context else name
                base_name = self._sanitize_name(f"click_{label}")
                tool_name = self._unique_name(base_name, _seen_names)
                meta = {
                    "role": role,
                    "target_name": name,
                    "action": "click"
                }
                if field_context:
                    meta["target_context"] = field_context
                # A synthetic icon-only clickable (H2 _enrich_icon_clickables)
                # carries a precomputed stable selector -- the element has NO
                # accessible name, so neither a text locator nor the name-based
                # probes can ever match it. Use the hint verbatim and flag it
                # exact so the executor resolves it via wait_for_selector.
                # Otherwise: a unique attribute selector from the real DOM id
                # makes an identically-named control individually clickable.
                selector_hint = str(node.get("selector_hint") or "")
                if selector_hint:
                    selector = str(selector_hint)
                    meta["selector_is_exact"] = True
                elif dom_id:
                    selector = f'[id="{self._css_attr_value(dom_id)}"]'
                else:
                    selector = self._control_selector(role, name)
                if selector:
                    meta["selector"] = selector
                    meta["selector_candidates"] = [selector]
                    # A `selector_hint` or a real DOM id addresses exactly the
                    # element this click targets; `_control_selector`'s probe
                    # list does not. See `_expected_checked_after_click`.
                    expected_checked = self._expected_checked_after_click(
                        role,
                        node.get("checked"),
                        selector_is_exact=bool(selector_hint or dom_id),
                    )
                    if expected_checked is not None:
                        meta["postcondition"] = {
                            "checked_equals": {
                                "selector": selector,
                                "expected": expected_checked,
                            }
                        }
                        meta["verifier"] = {
                            "type": "postcondition",
                            "checks": ["checked_equals"],
                        }
                    expected_expanded = self._expected_expanded_after_click(node.get("expanded"))
                    if expected_expanded is not None:
                        meta["postcondition"] = {
                            "expanded_equals": {
                                "selector": selector,
                                "expected": expected_expanded,
                            }
                        }
                        meta["verifier"] = {
                            "type": "postcondition",
                            "checks": ["expanded_equals"],
                        }
                if role == "link":
                    url = self._node_url(node)
                    if url:
                        meta["postcondition"] = {
                            "url_hash_equals": {
                                "expected_hash": hashlib.sha256(url.encode("utf-8")).hexdigest(),
                                "expected_length": len(url),
                            }
                        }
                        meta["verifier"] = {
                            "type": "postcondition",
                            "checks": ["url_hash_equals"],
                        }
                capability_category = "navigation" if role == "link" else "mutation"
                self._stamp_descriptor_identity(meta, node, capability_category=capability_category)
                # Surface the recovered product context + price so the planner can
                # pick "the cheapest item" among identically-labelled controls.
                description = f"Clicks the {role} labeled '{name}'"
                if field_context:
                    description += f" for '{field_context}'"
                if dom_price:
                    description += f" (price {dom_price})"
                tools.append({
                    "name": tool_name,
                    "description": description,
                    "parameters": {
                        "type": "object",
                        "properties": {}
                    },
                    "meta": meta
                })

        # --- Recurse into children ---
        # A native <select>'s subtree is already fully served by its select_*
        # tool; everything below it stays silent (see _inside_native_select).
        native_select_subtree = _inside_native_select or (
            role == "combobox" and dom_tag == "select"
        )
        for child in node.get("children", []):
            self._find_tools_recursive(
                child,
                tools,
                _seen_names=_seen_names,
                _inside_native_select=native_select_subtree,
            )

    @classmethod
    def _structured_tools_with_metadata(cls, api_tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Return structured/API tools stamped with Hydra routing metadata.

        H1 and H3 own discovery. H4 owns the exported descriptor contract, so
        structured tools get the same source/capability/confidence/identity
        vocabulary as DOM-derived tools before ranking and adapter export.
        """
        enriched_tools: List[Dict[str, Any]] = []
        # H4 guarantees "every emitted tool has a globally unique name" (see
        # _assign_tool_identities) and enforces it for DOM-derived tools via
        # _unique_name -- two identically-labelled buttons become `click_submit` and
        # `click_submit_2`. Structured tools bypassed that pass and kept whatever
        # name they arrived with, so two could be emitted under ONE name. That is
        # the shared root cause beneath both duplicate-tool defects found live this
        # session (eb4d631: the enrichment re-fetched its own target; 40e3efa: the
        # netloc-keyed profile served another page's full text), each of which had
        # to be fixed at its own producer. Duplicate function names are rejected
        # outright by native tool-calling APIs, so this is a correctness boundary,
        # not tidiness -- restoring the invariant here makes the class impossible
        # instead of chasing producers one at a time.
        #
        # The FIRST tool keeps its exact name, so the single-structured-tool case
        # (every structured mount today) is byte-identical to before. Renaming, not
        # dropping, so a second page's payload stays addressable.
        seen_names: Dict[str, int] = {}
        for tool in api_tools:
            if not isinstance(tool, dict):
                continue
            enriched = copy.deepcopy(tool)
            cls._stamp_structured_tool_metadata(enriched)
            base = str(enriched.get("name") or "")
            if base:
                enriched["name"] = cls._unique_name(base, seen_names)
            enriched_tools.append(enriched)
        return enriched_tools

    @classmethod
    def _stamp_structured_tool_metadata(cls, tool: Dict[str, Any]) -> None:
        meta = tool.get("meta")
        if not isinstance(meta, dict):
            meta = {}
            tool["meta"] = meta

        action = str(meta.get("action") or "").strip().lower()
        source_head, source_type = cls._infer_structured_source(meta, action)
        meta.setdefault("source_head", source_head)
        meta.setdefault("source_type", source_type)
        meta.setdefault("capability", cls._structured_capability(meta, action))
        if "confidence" not in meta:
            meta["confidence"] = cls._structured_confidence(tool, meta, action)
        cls._stamp_structured_identity(tool, meta, action)

    @staticmethod
    def _infer_structured_source(meta: Dict[str, Any], action: str) -> Tuple[str, str]:
        if meta.get("mcp_manifest"):
            return "H1", "mcp_manifest"
        if action == "static_data_query":
            return "H1", "embedded_app_data"
        if action == "mcp_call":
            return "H1", "mcp"
        if action == "api_call":
            return "H1/H3", "api"
        return "H4", "structured"

    @staticmethod
    def _structured_capability(meta: Dict[str, Any], action: str) -> Dict[str, Any]:
        method = str(meta.get("method") or meta.get("http_method") or "GET").upper()
        is_read = action == "static_data_query" or method in _READ_HTTP_METHODS
        return {
            "category": "extraction" if is_read else "mutation",
            "requires_browser": bool(meta.get("requires_browser", False)),
            "mutates_dom": False,
            "mutates_remote": not is_read,
        }

    @classmethod
    def _structured_confidence(
        cls,
        tool: Dict[str, Any],
        meta: Dict[str, Any],
        action: str,
    ) -> float:
        confidence = 0.55
        if action in {"api_call", "mcp_call", "static_data_query"}:
            confidence += 0.15
        if meta.get("mcp_manifest"):
            confidence += 0.10
        if meta.get("url") or meta.get("app_data") is not None:
            confidence += 0.10

        parameters = tool.get("parameters")
        if isinstance(parameters, dict) and isinstance(parameters.get("properties"), dict):
            if parameters["properties"]:
                confidence += 0.05
        for key in ("query_params", "path_params", "body_params", "header_params", "cookie_params"):
            if meta.get(key):
                confidence += 0.03
                break
        return round(min(confidence, 0.95), 2)

    @classmethod
    def _stamp_structured_identity(
        cls,
        tool: Dict[str, Any],
        meta: Dict[str, Any],
        action: str,
    ) -> None:
        existing = meta.get("identity")
        identity: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        if action:
            identity.setdefault("action", action)
        source_type = meta.get("source_type")
        if isinstance(source_type, str) and source_type:
            identity.setdefault("source_type", source_type)

        name = tool.get("name")
        if isinstance(name, str) and name:
            identity.setdefault("tool_name_hash", cls._hash_text(name))

        method = meta.get("method") or meta.get("http_method")
        if method:
            identity.setdefault("method", str(method).upper())

        endpoint = meta.get("url") or meta.get("endpoint") or meta.get("app_data_url")
        if isinstance(endpoint, str) and endpoint:
            identity.setdefault("endpoint_hash", cls._hash_text(endpoint))
            identity.setdefault("endpoint_length", len(endpoint))

        mcp_tool = meta.get("mcp_tool")
        if isinstance(mcp_tool, str) and mcp_tool:
            identity.setdefault("mcp_tool_hash", cls._hash_text(mcp_tool))

        app_data_type = meta.get("app_data_type")
        if isinstance(app_data_type, str) and app_data_type:
            identity.setdefault("app_data_type", app_data_type)

        app_data_name = meta.get("app_data_name")
        if isinstance(app_data_name, str) and app_data_name:
            identity.setdefault("app_data_name_hash", cls._hash_text(app_data_name))

        meta["identity"] = identity

    @staticmethod
    def _select_options(node: Dict[str, Any]) -> List[str]:
        """The option labels a native `<select>` declares, in document order."""
        return [
            str(child.get("name") or "").strip()
            for child in (node.get("children") or [])
            if isinstance(child, dict)
            and str(child.get("role") or "").lower() == "option"
            and str(child.get("name") or "").strip()
        ]

    #: How many option labels to spell out before summarising. A `lang` or
    #: country select carries 200+; rendering every one into every prompt would
    #: evict the page's real tools from the driver's 20-slot menu, which is the
    #: budget defect this project has already paid for once.
    _MAX_SHOWN_OPTIONS = 12

    @classmethod
    def _options_summary(cls, options: List[str]) -> str:
        """A bounded, human-readable rendering of *options* for a prompt."""
        shown = ", ".join(repr(option) for option in options[: cls._MAX_SHOWN_OPTIONS])
        if len(options) > cls._MAX_SHOWN_OPTIONS:
            shown += f", … ({len(options)} options in total)"
        return shown

    @staticmethod
    def _value_schema(node: Dict[str, Any], native_select: bool) -> Dict[str, Any]:
        """The ``value`` parameter for a text box or a dropdown.

        A DROPDOWN DECLARES ITS OWN CLOSED DOMAIN AND WE WERE THROWING IT AWAY.
        H2 carries every option as a child of the combobox -- MEASURED on
        https://www.mojeek.com/preferences:

            COMBOBOX theme  children: [option 'Light', option 'Dark',
                                       option 'Default (detect automatically)']

        ...while the compiled tool said only ``{"type": "string", "description":
        "The text value to enter"}``. Two faults in one line: the option list was
        discarded, and the TEXT-INPUT description was copied verbatim onto a
        control that accepts nothing but its own options. A driver was told to
        "enter text" into a dropdown and left to guess the exact string --
        "20", "20 results", "Default (10 results)"?

        Same rule as `visual_mark` and the download outcome: no action may
        compute evidence and hide it.

        ⚠ A TEXT INPUT KEEPS ITS OPEN DOMAIN. It has no option list, so it gains
        no ``enum`` -- inventing one would refuse values the page accepts, which
        is worse than saying nothing. A select whose options are absent (empty,
        or JS-populated after load) is treated the same way for the same reason:
        an empty ``enum`` would refuse EVERY value.
        """
        if not native_select:
            return {"type": "string", "description": "The text value to enter"}
        options = SchemaEngine._select_options(node)
        if not options:
            return {"type": "string", "description": "The text value to enter"}
        return {
            "type": "string",
            "enum": options,
            "description": (
                "Choose exactly one of the dropdown's options: "
                f"{SchemaEngine._options_summary(options)}."
            ),
        }

    @staticmethod
    def _unique_name(base: str, seen: Dict[str, int]) -> str:
        """Return *base* if unseen, otherwise *base_2*, *base_3*, … and update *seen*."""
        if base not in seen:
            seen[base] = 1
            return base
        # Collision: bump counter and return disambiguated name
        seen[base] += 1
        candidate = f"{base}_{seen[base]}"
        # Trim to the same 64-char limit used by _sanitize_name
        return candidate[:64]

    @staticmethod
    def _sanitize_name(text: str) -> str:
        """Sanitise element labels into safe ASCII snake_case tool names.

        MEASURED on board 13's C21, which compiled
        ``input_wolframalphaの入力フィールド``: WolframAlpha served a Japanese
        DOM and the label went into the tool name verbatim. The cause was
        ``char.isalnum()``, which is True for EVERY Unicode letter --
        ``'入'.isalnum()`` is ``True`` -- so a filter that reads like ``[a-z0-9]``
        actually kept every alphabet and removed only punctuation.

        A tool name is an identifier a model must repeat back exactly to call the
        tool. Asking a driver to reproduce ``の入力フィールド`` character for
        character is a needless failure mode, it is unreadable in a trace, and
        the same element yields a different name depending on which locale the
        site served -- so the name was not even stable across runs of one task.

        NORMALISES RATHER THAN DELETES. NFKD first, so accented Latin degrades to
        its base letters (``Preisprüfung`` -> ``preisprufung``) instead of being
        gouged into ``preispr_fung``. Only when NOTHING ascii survives -- a
        wholly non-Latin label -- does it fall back to a short digest of the
        original, which keeps the name stable for the same label and distinct
        between different ones. ``_unique_name`` already handles collisions.
        """
        normalised = unicodedata.normalize("NFKD", text or "")
        clean = ""
        for char in normalised.lower():
            if unicodedata.combining(char):
                continue  # a stripped accent, already folded onto its base letter
            if char.isascii() and char.isalnum():
                clean += char
            elif char in (" ", "_", "-"):
                clean += "_"
        # Collapse consecutive underscores and enforce length limit
        parts = [p for p in clean.split("_") if p]
        name = "_".join(parts)[:64]
        if name or not (text or "").strip():
            return name
        # Nothing ascii survived a non-empty label. An empty name would be
        # unusable and would collide with every other empty one.
        digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:8]
        return f"field_{digest}"

    @staticmethod
    def _css_attr_value(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    @classmethod
    def _input_selector(
        cls,
        role: str,
        name: str,
        placeholder: str,
        *,
        dom_name: str = "",
        dom_id: str = "",
    ) -> Optional[str]:
        """Build a CSS probe list (comma-joined) for an input-like control.

        ``name`` here is the AXTree's *computed accessible name* -- typically
        the text of an associated ``<label>`` (e.g. ``"Full Name:"``) -- NOT
        the literal HTML ``name``/``id`` attribute value (e.g.
        ``name="full_name"``). Probing ``input[name*="Full Name:"]`` from the
        accessible name can therefore never match the real DOM attribute; it
        used to be masked only by the ``adaptive_locate`` text-similarity
        fallback (head5_camouflage.py) rescuing every form-fill afterwards.

        CDP's ``AXProperty`` enum only carries ARIA/accessibility properties
        such as ``placeholder``/``disabled``/``checked`` -- the real DOM
        ``name``/``id`` attributes live on the DOM node. head2_compiler's CDP
        read path recovers them via a best-effort DOM-identity enrichment
        (``_read_dom_identity_map`` keyed on ``backendDOMNodeId``) and threads
        them in as ``dom_name``/``dom_id``; the legacy
        ``page.accessibility.snapshot()`` and ``aria_snapshot()`` paths cannot
        supply ``backendDOMNodeId`` and leave them absent. When ``dom_name``/
        ``dom_id`` are present they are preferred and exact-matched below; when
        absent we no longer synthesize a same-shaped-but-wrong probe from the
        accessible name -- we only keep probes that can genuinely match:
        ``placeholder`` (the AXTree property mirrors the literal HTML
        attribute) and ``aria-label`` (when an author sets it directly, its
        value literally *is* the accessible name).
        """
        probes: List[str] = []
        if placeholder:
            value = cls._css_attr_value(placeholder)
            probes.extend([
                f'input[placeholder*="{value}"]',
                f'textarea[placeholder*="{value}"]',
            ])

        if dom_name or dom_id:
            # Real DOM attributes -- an exact match is safe and precise.
            if dom_name:
                value = cls._css_attr_value(dom_name)
                probes.append(f'input[name="{value}"]')
                probes.append(f'textarea[name="{value}"]')
                if role == "combobox":
                    probes.append(f'select[name="{value}"]')
            if dom_id:
                value = cls._css_attr_value(dom_id)
                probes.append(f'[id="{value}"]')
        elif name:
            value = cls._css_attr_value(name)
            probes.append(f'[aria-label*="{value}"]')
            if role == "combobox":
                probes.append(f'[role="combobox"][aria-label*="{value}"]')

        return ", ".join(probes) if probes else None

    @classmethod
    def _control_selector(cls, role: str, name: str) -> Optional[str]:
        if not name or role not in {
            "button",
            "checkbox",
            "radio",
            "switch",
            "option",
            "menuitem",
        }:
            return None
        value = cls._css_attr_value(name)
        if role in {"option", "menuitem"}:
            # A picker's choices usually carry no id and no name attribute --
            # they are a `<li role="option">` with text. The role plus the
            # accessible name is the only stable handle; the executor's text
            # locator covers the rest.
            probes = [
                f'[role="{role}"][aria-label*="{value}"]',
                f'[role="{role}"][id*="{value}"]',
                f'[role="{role}"][data-value*="{value}"]',
            ]
        elif role == "button":
            probes = [
                f'button[aria-label*="{value}"]',
                f'button[name*="{value}"]',
                f'button[id*="{value}"]',
                f'[role="button"][aria-label*="{value}"]',
                f'[aria-expanded][aria-label*="{value}"]',
            ]
        elif role in {"checkbox", "radio"}:
            probes = [
                f'input[type="{role}"][name*="{value}"]',
                f'input[type="{role}"][id*="{value}"]',
                f'input[type="{role}"][aria-label*="{value}"]',
                f'[role="{role}"][aria-label*="{value}"]',
            ]
        else:
            probes = [
                f'input[type="checkbox"][role="switch"][name*="{value}"]',
                f'input[type="checkbox"][role="switch"][id*="{value}"]',
                f'[role="switch"][aria-label*="{value}"]',
            ]
        return ", ".join(probes)

    @staticmethod
    def _node_url(node: Dict[str, Any]) -> Optional[str]:
        for key in ("url", "href"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _hash_text(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @classmethod
    def _stamp_descriptor_identity(
        cls,
        meta: Dict[str, Any],
        node: Dict[str, Any],
        *,
        capability_category: str,
    ) -> None:
        role = str(meta.get("role") or node.get("role") or "").lower()
        ref = node.get("ref")
        name = node.get("name")
        placeholder = node.get("placeholder")
        selector_candidates = [
            candidate
            for candidate in meta.get("selector_candidates", [])
            if isinstance(candidate, str) and candidate
        ]

        meta["source_head"] = "H2"
        meta["source_type"] = "axtree"
        if ref not in (None, ""):
            meta["source_ref"] = str(ref)
        meta["capability"] = {
            "category": capability_category,
            "requires_browser": True,
            "mutates_dom": capability_category == "mutation",
        }

        identity: Dict[str, Any] = {"role": role}
        if ref not in (None, ""):
            identity["ref"] = str(ref)
        if isinstance(name, str) and name:
            identity["name_hash"] = cls._hash_text(name)
        if isinstance(placeholder, str) and placeholder:
            identity["placeholder_hash"] = cls._hash_text(placeholder)
        if selector_candidates:
            identity["selector_hashes"] = [
                cls._hash_text(candidate) for candidate in selector_candidates
            ]
        url = cls._node_url(node)
        if url:
            identity["url_hash"] = cls._hash_text(url)
            identity["url_length"] = len(url)
        meta["identity"] = identity

        confidence = 0.45
        if isinstance(name, str) and name:
            confidence += 0.18
        if isinstance(placeholder, str) and placeholder:
            confidence += 0.12
        if ref not in (None, ""):
            confidence += 0.12
        if selector_candidates:
            confidence += 0.10
        if meta.get("verifier"):
            confidence += 0.10
        if url:
            confidence += 0.08
        meta["confidence"] = round(min(confidence, 0.99), 2)

    @staticmethod
    def _looks_sensitive(*values: str) -> bool:
        normalized = " ".join(value or "" for value in values).lower().replace("-", "_")
        return any(marker.replace("-", "_") in normalized for marker in _SENSITIVE_FIELD_MARKERS)

    @staticmethod
    def _checked_state(value: Any) -> Optional[bool]:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "checked", "on", "1", "yes"}:
                return True
            if normalized in {"false", "unchecked", "off", "0", "no"}:
                return False
        return None

    @classmethod
    def _expected_checked_after_click(
        cls, role: str, current: Any, *, selector_is_exact: bool = False
    ) -> Optional[bool]:
        """The checked state this click must leave behind, or None if unknowable.

        None means NO postcondition is stamped, which means the click is graded
        on nothing and returns a bare ``{"success": True}`` however little the
        page changed. So every None here is a place Hydra stops self-verifying.

        MEASURED on C17a (kff.org ACA subsidy calculator). Its employer-coverage
        radios reach us with no ``checked`` property at all, so this returned
        None, no postcondition was stamped, and the run that died at its 16-step
        ceiling looked like this::

            step  4  click_no_employer_coverage -> success  "Clicked 'No'"
            step  9  evaluate_js readback       -> employer-coverage unset
            step 11  click_no_employer_coverage -> success  "Clicked 'No'"
            step 12  evaluate_js readback       -> employer-coverage unset
            step 14  click_no_employer_coverage -> success  "Clicked 'No'"

        Three identical clicks, three success claims, the page disagreeing with
        all three, and the budget gone. The driver was following the doctrine to
        the letter ("read back every requested value ... and repair any value
        that changed"); it repaired what Hydra kept telling it was already fine.

        THE GATE ASKED A QUESTION THE RADIO BRANCH DOES NOT USE. Read it: a
        radio's expectation is the constant True -- ``current`` appears nowhere
        in it. A missing prior reading was disabling a check whose expectation
        that reading could not have changed. Clicking a radio that is ALREADY
        checked also leaves it checked, so True holds on both sides and the
        expectation needs no prior state to be correct.

        The gate stays exactly as it was for ``checkbox``/``switch``: their
        expectation is ``not current_checked``, genuinely unknowable without a
        prior reading, and guessing True there would fail every click that
        correctly UNCHECKED a ticked box -- a false failure, the mirror image of
        the silent success this removes. An ARIA tristate (``checked="mixed"``)
        stays unverified for the same reason: a click on it lands somewhere this
        code cannot predict.

        Nothing downstream is loosened. ``_evaluate_postconditions`` already
        treats a verification selector that will not resolve as INDETERMINATE
        and preserves the action's success, so arming this check can only turn a
        click into a failure when the element was FOUND and its state was wrong.

        VERIFY ONLY WHAT YOU CAN ADDRESS -- ``selector_is_exact``. The newly
        armed population is graded through the meta's own selector, and with no
        ``dom_id``/``selector_hint`` that selector is a FUZZY probe list
        (``input[type="radio"][name*="No"], ...``) whose ``querySelector`` returns
        the first match in document order across the union. On a group whose
        radios share a name containing the word, that can resolve to a DIFFERENT
        radio than the one clicked and fail a click that landed perfectly. A
        false failure is worse than the silence it replaces: it would fire on
        classes that were never broken. So an UNDECLARED radio is graded only
        when the selector addresses exactly the element the click was aimed at.
        A radio that declares its state is unaffected -- that population's
        grading is exactly what it was before this change.
        """
        if role == "radio":
            # Deliberately BEFORE the prior-state gate -- see above. A tristate
            # is still refused: `_checked_state` cannot read "mixed", and a
            # control that reports mixed is not one whose post-click state we
            # can name.
            if cls._checked_state(current) is None:
                if current is not None:
                    return None
                return True if selector_is_exact else None
            return True
        current_checked = cls._checked_state(current)
        if current_checked is None:
            return None
        if role in {"checkbox", "switch"}:
            return not current_checked
        return None

    @classmethod
    def _expanded_state(cls, value: Any) -> Optional[bool]:
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "expanded", "open", "on", "1", "yes"}:
                return True
            if normalized in {"false", "collapsed", "closed", "off", "0", "no"}:
                return False
        return None

    @classmethod
    def _expected_expanded_after_click(cls, current: Any) -> Optional[bool]:
        current_expanded = cls._expanded_state(current)
        if current_expanded is None:
            return None
        return not current_expanded

# --- PUBLIC SURFACE ---------------------------------------------------------
#
# THE 100, item 80. Four modules were importing this head's PRIVATE symbols:
#
#     mcp_engine.py            _relevance_score, _tokenise_goal
#     runtime/orchestrator.py  _helper_tools
#     sdk.py                   _ranking_tuple, _tokenise_goal
#
# An underscore is a promise that the name may change. That promise was false
# while four modules depended on it, so the head could not rename its own
# internals without breaking them.
#
# ALIASES, NOT RENAMES, and that is a blast-radius decision: renaming touches all
# 42 references including 19 in tests, while publishing a name and switching the
# external importers touches six sites. Internal callers keep the private name,
# tests that exercise internals keep working, and what is genuinely private is
# free to change again -- provided these aliases move with it, which
# `test_a_head_is_not_reached_into_privately` pins.
relevance_score = _relevance_score
tokenise_goal = _tokenise_goal
ranking_tuple = _ranking_tuple
helper_tools = _helper_tools

__all__ = [
    "MAX_TOKENS_DEFAULT",
    "MAX_TOOLS_HARD",
    "SCHEMA_VERSION",
    "SchemaEngine",
    "helper_tools",
    "ranking_tuple",
    "relevance_score",
    "tokenise_goal",
]
